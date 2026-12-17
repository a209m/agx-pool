#!/usr/bin/env python3
"""Single-instance local daemon for agx multi-account smart quota pool + native browser sync.

Runs natively on Windows (via agx_win_shim.py + curl.exe, zero WSL2) as well as macOS/Linux:
- Exposes loopback HTTP endpoints (/health, /mcp, /native-sync, /cli) secured by Bearer token
- Shares one _AgxWorker pool across all open IDE/CLI sessions and evicts idle workers after 3 min
- Caches tools/list in memory so idle chat tabs spawn zero agx mcp-serve processes
- Tracks live Gemini Web 5-hour & weekly quotas (/usage getUsageInfo) and switches smartly
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

HERE = Path(__file__).resolve().parent
WIN_SHIM = HERE / "agx_win_shim.py"
POSIX_AGX = Path.home() / ".local" / "bin" / "agx"

POOL_DIR = Path.home() / ".config" / "agx-pool"
ACCOUNTS_DIR = POOL_DIR / "accounts"
LEGACY_AGX_HOME = Path.home() / ".config" / "agx"
POOL_FILE = POOL_DIR / "pool.json"
LOCK_FILE = POOL_DIR / "pool.lock"
DAEMON_LOCK_FILE = POOL_DIR / "daemon.lock"
DAEMON_INFO_FILE = POOL_DIR / "daemon.json"
DIAG_FILE = POOL_DIR / "last_sync_diag.json"
POWERSHELL_EXE = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")

SERVER_NAME = "agx-pool-mcp"
SERVER_VERSION = "2.0.0"
DEFAULT_COOLDOWN_SEC = 30 * 60
IDLE_WORKER_TTL_SEC = 180.0
MAX_MAP_ENTRIES = 200
TIER_RANK = {"ultra": 3, "pro": 2, "free": 1, "unknown": 0}

QUOTA_PATTERNS = re.compile(
    r"(\b429\b|\b1030\b|\b1037\b|\b1087\b|RESOURCE_EXHAUSTED|"
    r"quota|rate[\s_-]?limit|too many requests|usage limit|limit reached|"
    r"额度|频控|限流|达到上限)",
    re.IGNORECASE,
)
AUTH_PATTERNS = re.compile(
    r"(\b1061\b|\b401\b|\b403\b|UNAUTHENTICATED|PERMISSION_DENIED|"
    r"not logged in|cookie.*expired|cookie.*invalid|未登录|Cookie\s*已失效|无权限)",
    re.IGNORECASE,
)
SENSITIVE_RE = re.compile(
    r"((?:__Secure-[A-Za-z0-9_-]+|SAPISID|SID|HSID|SSID|APISID|NID|AEC|SIDCC|GOOGLE_ABUSE_EXEMPTION)=[^;\s\"']+|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"Authorization:\s*Bearer\s+\S+)",
    re.IGNORECASE,
)


def _agx_cmd(*args: str) -> list[str]:
    if sys.platform == "win32":
        py_exe = sys.executable
        if py_exe.lower().endswith("pythonw.exe"):
            cand = Path(py_exe).with_name("python.exe")
            if cand.exists():
                py_exe = str(cand)
        return [py_exe, str(WIN_SHIM), *args]
    if WIN_SHIM.exists() and (HERE / "agx.pyz").exists():
        return [sys.executable, str(WIN_SHIM), *args]
    return [str(POSIX_AGX), *args]


def _win_no_window_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _redact(text: str) -> str:
    return SENSITIVE_RE.sub("[REDACTED]", text or "")


def _ensure_dirs() -> None:
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(POOL_DIR, 0o700)
            os.chmod(ACCOUNTS_DIR, 0o700)
        except OSError:
            pass


def _lock_fd(fd: int, nonblock: bool = False) -> None:
    if sys.platform == "win32":
        import msvcrt

        mode = msvcrt.LK_NBLCK if nonblock else msvcrt.LK_LOCK
        deadline = time.monotonic() + 30.0
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, mode, 1)
                return
            except OSError as exc:
                if nonblock or time.monotonic() >= deadline:
                    if nonblock:
                        raise BlockingIOError(str(exc)) from exc
                    raise
                time.sleep(0.02)
    else:
        import fcntl

        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblock else 0)
        fcntl.flock(fd, flags)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


_PROCESS_POOL_LOCK = threading.RLock()


@contextmanager
def _pool_lock():
    _ensure_dirs()
    with _PROCESS_POOL_LOCK:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _lock_fd(fd, nonblock=False)
            yield
        finally:
            try:
                _unlock_fd(fd)
            finally:
                os.close(fd)


def _mask_email(email: str) -> str:
    email = (email or "").strip()
    if "@" not in email:
        return email
    local, dom = email.split("@", 1)
    head = local[:4] if len(local) > 4 else local[:1]
    return f"{head}...@{dom}"


def _infer_tier(models: list[dict[str, Any]]) -> str:
    cats = {str(m.get("mode_category") or "").upper() for m in models if isinstance(m, dict)}
    titles = " ".join(str(m.get("title") or "").lower() for m in models if isinstance(m, dict))
    if "MODE_CATEGORY_ULTRA" in cats or "carbon" in titles:
        return "ultra"
    if "MODE_CATEGORY_PRO" in cats or "neon" in titles or "hydrogen" in titles:
        return "pro"
    if models:
        return "free"
    return "unknown"


def _model_names(models: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        title = str(m.get("title") or "").strip()
        desc = str(m.get("description") or "").strip()
        cat = str(m.get("mode_category") or "").upper()
        name = title or desc
        if "PRO" in cat and "neon" in desc.lower() and "4 neon" not in name.lower():
            name = desc
        if name and name not in out:
            out.append(name)
    return out


def _read_agx_state(agx_home: Path) -> dict[str, Any]:
    sf = agx_home / "session_state.json"
    if not sf.exists():
        return {}
    try:
        return json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _account_record_from_home(acc_id: str, agx_home: Path, label: str = "") -> dict[str, Any]:
    st = _read_agx_state(agx_home)
    avail = st.get("available_models") if isinstance(st.get("available_models"), list) else []
    email_raw = str(st.get("email") or "").strip()
    email_masked = _mask_email(email_raw) if "@" in email_raw else str(st.get("account_masked") or email_raw)
    return {
        "id": acc_id,
        "label": label or acc_id,
        "agx_home": str(agx_home),
        "email": email_raw,
        "email_masked": email_masked,
        "gaia_id": str(st.get("gaia_id") or ""),
        "authuser": str(st.get("authuser") or "0"),
        "tier": _infer_tier(avail),
        "models": _model_names(avail),
        "logged_in": bool(st.get("logged_in", False)),
        "synced_at": str(st.get("synced_at") or ""),
        "cooldown_until": 0.0,
        "cooldown_reason": "",
        "requests_ts": [],
        "quota_hits": 0,
        "last_used_at": 0.0,
        "last_error": "",
        "added_at": time.time(),
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    for i in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 4:
                raise
            time.sleep(0.03)


def _load_pool_unlocked() -> dict[str, Any]:
    _ensure_dirs()
    data: dict[str, Any] = {
        "active_account": "",
        "accounts": {},
        "task_map": {},
        "conv_map": {},
        "session_map": {},
    }
    if POOL_FILE.exists():
        try:
            loaded = json.loads(POOL_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass
    if not isinstance(data.get("accounts"), dict):
        data["accounts"] = {}
    for k in ("task_map", "conv_map", "session_map"):
        if not isinstance(data.get(k), dict):
            data[k] = {}

    if not data["accounts"] and (LEGACY_AGX_HOME / "cookie.txt").exists() and (LEGACY_AGX_HOME / "session_state.json").exists():
        rec = _account_record_from_home("acc1", LEGACY_AGX_HOME, label="primary")
        data["accounts"]["acc1"] = rec
        data["active_account"] = "acc1"
        _save_pool_unlocked(data)
    return data


def _save_pool_unlocked(data: dict[str, Any]) -> None:
    _ensure_dirs()
    for map_key in ("task_map", "conv_map", "session_map"):
        m = data.get(map_key)
        if isinstance(m, dict) and len(m) > MAX_MAP_ENTRIES:
            keys = list(m.keys())[-MAX_MAP_ENTRIES:]
            data[map_key] = {k: m[k] for k in keys}
    _atomic_write_json(POOL_FILE, data)


def _prune_requests(rec: dict[str, Any], now: float) -> list[float]:
    cutoff = now - 86400.0
    ts = [float(x) for x in (rec.get("requests_ts") or []) if isinstance(x, (int, float)) and float(x) >= cutoff]
    rec["requests_ts"] = ts
    return ts


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "0s"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def _parse_iso_ts(val: Any) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc).timestamp()
    except Exception:
        return 0.0


def _find_usage_info_node(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        gui = obj.get("getUsageInfo")
        if isinstance(gui, dict) and isinstance(gui.get("pools"), list):
            if any(isinstance(p, dict) and "percentageUsed" in p for p in gui["pools"]):
                return gui
        for v in obj.values():
            found = _find_usage_info_node(v)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_usage_info_node(item)
            if found is not None:
                return found
    elif isinstance(obj, str) and "getUsageInfo" in obj:
        dec = json.JSONDecoder()
        for m in re.finditer(r'"getUsageInfo"\s*:\s*\{', obj):
            try:
                sub, _ = dec.raw_decode(obj[m.end() - 1 :])
                if isinstance(sub, dict) and isinstance(sub.get("pools"), list):
                    if any(isinstance(x, dict) and "percentageUsed" in x for x in sub["pools"]):
                        return sub
            except Exception:
                continue
    return None


def _parse_usage_html(html: str) -> dict[str, Any] | None:
    if not html or "getUsageInfo" not in html:
        return None
    blocks = re.findall(r"<script[^>]*data-bg3-relay-preload[^>]*>(.*?)</script>", html, re.S | re.I)
    if not blocks:
        blocks = re.findall(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', html, re.S | re.I)
    gui: dict[str, Any] | None = None
    for blk in blocks:
        if "getUsageInfo" not in blk:
            continue
        try:
            parsed = json.loads(blk)
        except Exception:
            continue
        gui = _find_usage_info_node(parsed)
        if gui is not None:
            break
    if gui is None:
        return None

    pool_map = {
        "GXU_FIVE_HOURLY": "five_hour",
        "GXU_WEEKLY": "weekly",
        "BOUNDED_CAP_DAILY": "daily",
    }
    out: dict[str, Any] = {
        "subscription_tier": str(gui.get("subscriptionTier") or ""),
        "fetched_at": time.time(),
    }
    for p in gui.get("pools") or []:
        if not isinstance(p, dict):
            continue
        key = pool_map.get(str(p.get("poolType") or ""))
        if not key:
            continue
        raw_pct = float(p.get("percentageUsed") or 0.0)
        pct_used = round(min(100.0, max(0.0, raw_pct * 100.0 if raw_pct <= 1.0 else raw_pct)), 1)
        pct_left = round(max(0.0, 100.0 - pct_used), 1)
        try:
            rem_credits = int(str(p.get("remainingCredits") or "0"))
        except ValueError:
            rem_credits = 0
        gxu = p.get("gxu") if isinstance(p.get("gxu"), dict) else {}
        resets_at = str(gxu.get("windowRefreshesAt") or "")
        out[key] = {
            "pct_used": pct_used,
            "pct_left": pct_left,
            "remaining_credits": rem_credits,
            "resets_at": resets_at,
            "resets_at_ts": _parse_iso_ts(resets_at),
        }
    if "five_hour" not in out and "weekly" not in out:
        return None
    return out


_AGX_CLI_MOD: Any = None
_AGX_CLI_LOCK = threading.Lock()


def _get_agx_cli():
    global _AGX_CLI_MOD
    with _AGX_CLI_LOCK:
        if _AGX_CLI_MOD is not None:
            return _AGX_CLI_MOD
        if sys.platform == "win32" or (WIN_SHIM.exists() and (HERE / "agx.pyz").exists()):
            import agx_win_shim  # type: ignore

            agx_win_shim.prepare_upstream_agx()
        elif str(POSIX_AGX) not in sys.path:
            sys.path.insert(0, str(POSIX_AGX))
        import agx_cli  # type: ignore

        _AGX_CLI_MOD = agx_cli
        return _AGX_CLI_MOD


def _fetch_account_usage(agx_home: Path, authuser: str) -> dict[str, Any] | None:
    try:
        cf = agx_home / "cookie.txt"
        if not cf.exists():
            return None
        ck = cf.read_text(encoding="utf-8").strip()
        if not ck:
            return None
        agx_cli = _get_agx_cli()
        slot = int(str(authuser or "0"))
        st, eff, body = agx_cli.run_curl_request(
            url=f"https://gemini.google.com/u/{slot}/usage",
            method="GET",
            headers=[f"Cookie: {ck}"],
            follow_redirects=True,
            timeout=20,
            with_meta=True,
        )
        if st != "200" or "gemini.google.com" not in (eff or ""):
            return None
        return _parse_usage_html(body)
    except Exception:
        return None


def _effective_window(win: Any, now: float) -> tuple[float, int, str, int]:
    if not isinstance(win, dict):
        return 100.0, 0, "", 0
    resets_at = str(win.get("resets_at") or "")
    resets_at_ts = float(win.get("resets_at_ts") or 0.0)
    if 0.0 < resets_at_ts <= now:
        return 100.0, int(win.get("remaining_credits") or 0), "", 0
    pct_left = float(win.get("pct_left") if win.get("pct_left") is not None else 100.0)
    rem_sec = max(0, int(resets_at_ts - now)) if resets_at_ts > now else 0
    return pct_left, int(win.get("remaining_credits") or 0), resets_at, rem_sec


def _effective_quota_view(rec: dict[str, Any], now: float) -> dict[str, Any] | None:
    q = rec.get("quota")
    if not isinstance(q, dict):
        return None
    h5_left, h5_cred, h5_at, h5_in = _effective_window(q.get("five_hour"), now)
    wk_left, wk_cred, wk_at, wk_in = _effective_window(q.get("weekly"), now)
    min_left = min(h5_left, wk_left)
    return {
        "five_hour_left_pct": round(h5_left, 1),
        "five_hour_credits": h5_cred,
        "five_hour_resets_at": h5_at,
        "five_hour_resets_in": _format_duration(h5_in) if h5_in else "",
        "five_hour_resets_in_sec": h5_in,
        "weekly_left_pct": round(wk_left, 1),
        "weekly_credits": wk_cred,
        "weekly_resets_at": wk_at,
        "weekly_resets_in": _format_duration(wk_in) if wk_in else "",
        "weekly_resets_in_sec": wk_in,
        "min_left_pct": round(min_left, 1),
        "fetched_at": float(q.get("fetched_at") or 0.0),
    }


def _sync_quota_cooldown(rec: dict[str, Any], quota: dict[str, Any], now: float) -> None:
    rec["quota"] = quota
    for key, label in (("five_hour", "5-hour quota reached"), ("weekly", "Weekly quota reached")):
        win = quota.get(key)
        if not isinstance(win, dict):
            continue
        pct_left = float(win.get("pct_left") if win.get("pct_left") is not None else 100.0)
        resets_at_ts = float(win.get("resets_at_ts") or 0.0)
        if pct_left <= 0.5 and resets_at_ts > now:
            cur_cd = float(rec.get("cooldown_until") or 0.0)
            if resets_at_ts > cur_cd:
                rec["cooldown_until"] = resets_at_ts
                rec["cooldown_reason"] = label


def _refresh_quota_for_accounts(acc_ids: list[str], force: bool = False, max_age_sec: float = 180.0) -> None:
    if not acc_ids:
        return
    now = time.time()
    targets: list[tuple[str, Path, str]] = []
    with _pool_lock():
        pool = _load_pool_unlocked()
        for aid in acc_ids:
            rec = pool["accounts"].get(aid)
            if not rec or not rec.get("logged_in"):
                continue
            q = rec.get("quota")
            fetched_at = float(q.get("fetched_at") or 0.0) if isinstance(q, dict) else 0.0
            if not force and fetched_at > 0 and (now - fetched_at) < max_age_sec:
                continue
            targets.append((aid, Path(rec["agx_home"]), str(rec.get("authuser") or "0")))

    if not targets:
        return

    updates: dict[str, dict[str, Any]] = {}
    for idx, (aid, home, authuser) in enumerate(targets):
        if idx > 0:
            time.sleep(0.3)
        q = _fetch_account_usage(home, authuser)
        if q is not None:
            updates[aid] = q
        elif idx == 0:
            break

    if not updates:
        return

    now2 = time.time()
    with _pool_lock():
        pool = _load_pool_unlocked()
        for aid, q in updates.items():
            rec = pool["accounts"].get(aid)
            if rec:
                _sync_quota_cooldown(rec, q, now2)
        _save_pool_unlocked(pool)


def _account_state(rec: dict[str, Any], now: float) -> tuple[str, int]:
    if not rec.get("logged_in", False):
        return "auth_expired", 0
    cd = float(rec.get("cooldown_until") or 0.0)
    if cd > now:
        return "cooldown", int(cd - now)
    qv = _effective_quota_view(rec, now)
    if qv is not None:
        if qv["five_hour_left_pct"] <= 0.5 and qv["five_hour_resets_in_sec"] > 0:
            return "cooldown", qv["five_hour_resets_in_sec"]
        if qv["weekly_left_pct"] <= 0.5 and qv["weekly_resets_in_sec"] > 0:
            return "cooldown", qv["weekly_resets_in_sec"]
    return "ready", 0


def _parse_cooldown_seconds(err_text: str) -> int:
    m_hr = re.search(r"(\d+)\s*(?:hour|hr|小时)", err_text, re.I)
    if m_hr:
        return max(300, min(24 * 3600, int(m_hr.group(1)) * 3600))
    m_min = re.search(r"(\d+)\s*(?:minute|min|分钟)", err_text, re.I)
    if m_min:
        return max(60, min(12 * 3600, int(m_min.group(1)) * 60))
    return DEFAULT_COOLDOWN_SEC


def _detect_failure_kind(payload_text: str, structured: Any = None) -> tuple[str, str]:
    parts = [payload_text or ""]
    if isinstance(structured, dict):
        if structured.get("status") == "failed":
            parts.append(str(structured.get("error") or ""))
        errs = structured.get("errors")
        if isinstance(errs, list):
            for e in errs:
                parts.append(json.dumps(e, ensure_ascii=False) if isinstance(e, dict) else str(e))
        if structured.get("sync_error"):
            parts.append(str(structured["sync_error"]))
    blob = "\n".join(p for p in parts if p)
    if not blob:
        return "", ""
    if QUOTA_PATTERNS.search(blob):
        return "quota", _redact(blob[:240])
    if AUTH_PATTERNS.search(blob):
        return "auth", _redact(blob[:240])
    return "", ""


class _AgxWorker:
    """Thread-safe child `agx mcp-serve` process bound to one AGX_HOME."""

    def __init__(self, agx_home: str) -> None:
        self.agx_home = agx_home
        self.proc: subprocess.Popen[str] | None = None
        self.lock = threading.Lock()
        self._next_id = 1
        self.last_used_ts = time.monotonic()

    def _start(self) -> None:
        self.close_unlocked()
        env = dict(os.environ)
        env["AGX_HOME"] = self.agx_home
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            _agx_cmd("mcp-serve"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **_win_no_window_kwargs(),
        )
        init_resp = self._rpc_raw(
            {
                "jsonrpc": "2.0",
                "id": self._alloc_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        )
        if "error" in init_resp:
            raise RuntimeError(f"Upstream agx init failed: {init_resp['error']}")
        self._send_raw({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        self.last_used_ts = time.monotonic()

    def _alloc_id(self) -> int:
        i = self._next_id
        self._next_id += 1
        return i

    def _send_raw(self, obj: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _rpc_raw(self, obj: dict[str, Any]) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        self._send_raw(obj)
        req_id = obj.get("id")
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("Upstream agx mcp-serve exited unexpectedly.")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            self.last_used_ts = time.monotonic()
            for attempt in range(2):
                try:
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    req = {"jsonrpc": "2.0", "id": self._alloc_id(), "method": method, "params": params or {}}
                    resp = self._rpc_raw(req)
                    self.last_used_ts = time.monotonic()
                    return resp
                except Exception:
                    self.close_unlocked()
                    if attempt == 1:
                        raise
            raise RuntimeError("Unreachable")

    def close_unlocked(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None

    def close(self) -> None:
        with self.lock:
            self.close_unlocked()


_WORKERS_LOCK = threading.Lock()
_WORKERS: dict[str, _AgxWorker] = {}
_TOOLS_CACHE: list[dict[str, Any]] | None = None


def _get_worker(agx_home: str) -> _AgxWorker:
    with _WORKERS_LOCK:
        w = _WORKERS.get(agx_home)
        if w is None:
            w = _AgxWorker(agx_home)
            _WORKERS[agx_home] = w
        return w


def _evict_worker(agx_home: str) -> None:
    with _WORKERS_LOCK:
        w = _WORKERS.pop(agx_home, None)
    if w is not None:
        w.close()


def _close_all_workers() -> None:
    with _WORKERS_LOCK:
        items = list(_WORKERS.values())
        _WORKERS.clear()
    for w in items:
        w.close()


def _reap_idle_workers_loop(stop_ev: threading.Event) -> None:
    while not stop_ev.wait(30.0):
        now = time.monotonic()
        stale: list[tuple[str, _AgxWorker]] = []
        with _WORKERS_LOCK:
            for k, w in list(_WORKERS.items()):
                if not w.lock.locked() and (now - w.last_used_ts) >= IDLE_WORKER_TTL_SEC:
                    stale.append((k, _WORKERS.pop(k)))
        for _, w in stale:
            w.close()


atexit.register(_close_all_workers)


POOL_TOOLS: list[dict[str, Any]] = [
    {
        "name": "agx_accounts_status",
        "description": (
            "List all agx accounts in the failover pool with live tier/models, ready/cooldown/expired status, "
            "live 5-hour & weekly Gemini quota remaining %, reset timers, 1h & 24h request usage, quota hits, "
            "and active account. Pass verify=true to re-sync all accounts with Google."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "verify": {
                    "type": "boolean",
                    "description": "Re-sync each account live with Google to refresh auth & available models.",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "agx_accounts_add_from_clipboard",
        "description": (
            "Import/update a Google Gemini Web account directly from the Windows clipboard "
            "(user copied 'Copy as cURL (bash)' from gemini.google.com in browser). "
            "Raw cookies never enter LLM context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Optional friendly label e.g. 'work' or 'acc2'."}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "agx_accounts_switch",
        "description": "Switch active agx account by id (e.g. 'acc2') and optionally clear cooldown.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "description": "Target account ID such as 'acc1' or 'acc2'."},
                "reset_cooldown": {"type": "boolean", "default": False, "description": "Clear cooldown state too."},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agx_accounts_remove",
        "description": "Remove an account from the agx failover pool.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "description": "Account ID to remove."}
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
]


def _read_clipboard() -> str:
    if sys.platform == "win32":
        cmds = [[str(POWERSHELL_EXE), "-NoProfile", "-Command", "Get-Clipboard -Raw"]]
    elif sys.platform == "darwin":
        cmds = [["pbpaste"]]
    else:
        cmds = []
        if shutil.which("wl-paste"):
            cmds.append(["wl-paste", "-n"])
        if shutil.which("xclip"):
            cmds.append(["xclip", "-o", "-selection", "clipboard"])
        if shutil.which("xsel"):
            cmds.append(["xsel", "-ob"])
        if shutil.which("powershell.exe"):
            cmds.append(["powershell.exe", "-NoProfile", "-Command", "Get-Clipboard -Raw"])
        if not cmds:
            raise RuntimeError("No clipboard utility found (install wl-paste, xclip, or xsel).")

    last_err = ""
    for cmd in cmds:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 10,
        }
        if sys.platform == "win32":
            kwargs.update(_win_no_window_kwargs())
        proc = subprocess.run(cmd, **kwargs)
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
        last_err = _redact((proc.stderr or proc.stdout or "").strip())
    raise RuntimeError(f"Failed to read clipboard: {last_err}")


def _next_account_id(accounts: dict[str, Any]) -> str:
    n = 1
    while f"acc{n}" in accounts:
        n += 1
    return f"acc{n}"


def _handle_accounts_status(args: dict[str, Any]) -> dict[str, Any]:
    verify = bool(args.get("verify", False))
    include_full_email = bool(args.get("include_full_email", False))
    now = time.time()

    with _pool_lock():
        pool = _load_pool_unlocked()
        accounts_copy = dict(pool["accounts"])
        active = pool.get("active_account", "")

    if verify:
        for acc_id, rec in accounts_copy.items():
            try:
                w = _get_worker(rec["agx_home"])
                resp = w.call("tools/call", {"name": "agx_auth_status", "arguments": {"verify": True}})
                sc = (resp.get("result") or {}).get("structuredContent") or {}
                if isinstance(sc, dict):
                    rec["logged_in"] = bool(sc.get("logged_in", rec.get("logged_in")))
                    if sc.get("account_masked"):
                        rec["email_masked"] = str(sc["account_masked"])
                    if sc.get("authuser") is not None:
                        rec["authuser"] = str(sc["authuser"])
                    if sc.get("synced_at"):
                        rec["synced_at"] = str(sc["synced_at"])
                    if isinstance(sc.get("available_models"), list):
                        rec["models"] = _model_names(sc["available_models"])
                        rec["tier"] = _infer_tier(sc["available_models"])
                    if sc.get("sync_error"):
                        rec["last_error"] = _redact(str(sc["sync_error"]))
                q = _fetch_account_usage(Path(rec["agx_home"]), str(rec.get("authuser") or "0"))
                if q is not None:
                    _sync_quota_cooldown(rec, q, now)
            except Exception as exc:
                rec["last_error"] = _redact(str(exc))

        with _pool_lock():
            pool = _load_pool_unlocked()
            for acc_id, updated in accounts_copy.items():
                if acc_id in pool["accounts"]:
                    pool["accounts"][acc_id].update({
                        "logged_in": updated["logged_in"],
                        "email_masked": updated["email_masked"],
                        "authuser": updated["authuser"],
                        "synced_at": updated["synced_at"],
                        "models": updated["models"],
                        "tier": updated["tier"],
                        "last_error": updated["last_error"],
                    })
                    if isinstance(updated.get("quota"), dict):
                        _sync_quota_cooldown(pool["accounts"][acc_id], updated["quota"], now)
            _save_pool_unlocked(pool)
            accounts_copy = dict(pool["accounts"])
            active = pool.get("active_account", "")

    summary_rows: list[dict[str, Any]] = []
    ready_count = 0
    for acc_id, rec in accounts_copy.items():
        if (not rec.get("models") or (include_full_email and not rec.get("email"))) and Path(rec["agx_home"]).exists():
            fresh = _account_record_from_home(acc_id, Path(rec["agx_home"]), label=rec.get("label", acc_id))
            for k in ("email", "email_masked", "gaia_id", "authuser", "tier", "models", "logged_in", "synced_at"):
                if fresh.get(k):
                    rec[k] = fresh[k]
        ts = _prune_requests(rec, now)
        req_1h = sum(1 for x in ts if x >= now - 3600.0)
        req_24h = len(ts)
        status, cd_rem = _account_state(rec, now)
        if status == "ready":
            ready_count += 1
        qv = _effective_quota_view(rec, now)
        row: dict[str, Any] = {
            "id": acc_id,
            "label": rec.get("label") or acc_id,
            "active": acc_id == active,
            "email_masked": rec.get("email_masked") or "(unknown)",
            "authuser": rec.get("authuser") or "0",
            "tier": rec.get("tier") or "unknown",
            "models": rec.get("models") or [],
            "status": status,
            "cooldown_remaining": _format_duration(cd_rem) if cd_rem else "",
            "requests_1h": req_1h,
            "requests_24h": req_24h,
            "quota_hits": int(rec.get("quota_hits") or 0),
            "synced_at": rec.get("synced_at") or "",
            "last_error": rec.get("last_error") or "",
            "quota": (
                {
                    "five_hour_left_pct": qv["five_hour_left_pct"],
                    "five_hour_credits": qv["five_hour_credits"],
                    "five_hour_resets_at": qv["five_hour_resets_at"],
                    "five_hour_resets_in": qv["five_hour_resets_in"],
                    "weekly_left_pct": qv["weekly_left_pct"],
                    "weekly_credits": qv["weekly_credits"],
                    "weekly_resets_at": qv["weekly_resets_at"],
                    "weekly_resets_in": qv["weekly_resets_in"],
                    "fetched_at": qv["fetched_at"],
                }
                if qv is not None
                else None
            ),
        }
        if include_full_email:
            row["email"] = rec.get("email") or rec.get("email_masked") or "(unknown)"
        summary_rows.append(row)

    return {
        "total_accounts": len(summary_rows),
        "ready_accounts": ready_count,
        "active_account": active,
        "accounts": summary_rows,
        "quota_note": (
            "Live Gemini Web 5-hour & weekly remaining quota percentages, reset timers, and smart quota-aware account switching."
        ),
    }


def _import_cookie_text(raw_text: str, label: str = "") -> dict[str, Any]:
    clip = (raw_text or "").strip()
    if not clip:
        return {
            "ok": False,
            "error": "Clipboard is empty. Copy as cURL from gemini.google.com first.",
        }
    looks_like_cookie = (
        "__Secure-1PSID" in clip
        or "SAPISID" in clip
        or ("curl " in clip.lower() and "gemini.google.com" in clip.lower())
        or "cookie:" in clip.lower()
    )
    if not looks_like_cookie:
        return {
            "ok": False,
            "error": "Clipboard does not contain a Gemini Web cURL or Google cookie.",
        }

    _ensure_dirs()
    tmp_dir = Path(tempfile.mkdtemp(prefix="agx_import_", dir=str(ACCOUNTS_DIR)))
    try:
        if sys.platform != "win32":
            os.chmod(tmp_dir, 0o700)
        env = dict(os.environ)
        env["AGX_HOME"] = str(tmp_dir)
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            _agx_cmd("set-cookie", "--from-stdin", "--sync"),
            input=clip,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            env=env,
            **_win_no_window_kwargs(),
        )
        if proc.returncode != 0:
            msg = _redact((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip())
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "error": f"agx set-cookie failed: {msg[:300]}"}

        st = _read_agx_state(tmp_dir)
        if not st.get("logged_in"):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {
                "ok": False,
                "error": "Imported cookie is not signed into Gemini Web.",
            }

        gaia_id = str(st.get("gaia_id") or "")

        with _pool_lock():
            pool = _load_pool_unlocked()
            accounts = pool["accounts"]
            existing_id = ""
            for aid, rec in accounts.items():
                if gaia_id and rec.get("gaia_id") == gaia_id:
                    existing_id = aid
                    break

            if existing_id:
                _apply_tmp_to_existing(pool, existing_id, tmp_dir, label=label)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                action = "updated"
                acc_id = existing_id
            else:
                acc_id = _next_account_id(accounts)
                final_dir = ACCOUNTS_DIR / acc_id
                if final_dir.exists():
                    shutil.rmtree(final_dir, ignore_errors=True)
                os.replace(tmp_dir, final_dir)
                rec = _account_record_from_home(acc_id, final_dir, label=label or acc_id)
                accounts[acc_id] = rec
                if not pool.get("active_account"):
                    pool["active_account"] = acc_id
                action = "added"

            _save_pool_unlocked(pool)
            saved = accounts[acc_id]
            total = len(accounts)

        return {
            "ok": True,
            "action": action,
            "account_id": acc_id,
            "label": saved["label"],
            "email_masked": saved["email_masked"],
            "authuser": saved["authuser"],
            "tier": saved["tier"],
            "models": saved["models"],
            "total_accounts": total,
        }
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "error": _redact(str(exc))}


def _validate_cookie_header(raw: Any) -> tuple[bool, str]:
    if not isinstance(raw, str):
        return False, "You're not signed into Google in this browser. Sign in to Google, then click Sync."
    cleaned = raw.replace("\r", "").replace("\n", "").strip()
    if not cleaned or ("__Secure-1PSID" not in cleaned and "SAPISID" not in cleaned):
        return False, "You're not signed into Google in this browser. Sign in to Google, then click Sync."
    return True, cleaned


def _build_slot_curl(authuser: int | str, cookie_header: str) -> str:
    safe_ck = cookie_header.replace("\r", "").replace("\n", "").replace("'", "")
    return f"curl 'https://gemini.google.com/u/{int(authuser)}/agent' -H 'cookie: {safe_ck}'"


def _apply_tmp_to_existing(pool: dict[str, Any], acc_id: str, tmp_dir: Path, label: str = "") -> dict[str, Any]:
    prev = pool["accounts"][acc_id]
    target_home = Path(prev["agx_home"])
    target_home.mkdir(parents=True, exist_ok=True)
    for fname in ("cookie.txt", "session_state.json", "session.env"):
        src_f = tmp_dir / fname
        if src_f.exists():
            shutil.copy2(src_f, target_home / fname)
            if sys.platform != "win32":
                try:
                    os.chmod(target_home / fname, 0o600)
                except OSError:
                    pass
    _evict_worker(str(target_home))
    updated = _account_record_from_home(
        acc_id,
        target_home,
        label=label or prev.get("label", acc_id),
    )
    updated["requests_ts"] = prev.get("requests_ts", [])
    updated["quota_hits"] = prev.get("quota_hits", 0)
    updated["added_at"] = prev.get("added_at", time.time())
    updated["last_used_at"] = prev.get("last_used_at", 0.0)
    if isinstance(prev.get("quota"), dict):
        updated["quota"] = prev["quota"]
    cd_until = float(prev.get("cooldown_until") or 0.0)
    cd_reason = str(prev.get("cooldown_reason") or "")
    if cd_until > time.time() and "quota" in cd_reason.lower():
        updated["cooldown_until"] = cd_until
        updated["cooldown_reason"] = cd_reason
    pool["accounts"][acc_id] = updated
    return updated


def _probe_slot(authuser: int, cookie_header: str) -> dict[str, Any]:
    _ensure_dirs()
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agx_probe_u{authuser}_", dir=str(ACCOUNTS_DIR)))
    try:
        if sys.platform != "win32":
            os.chmod(tmp_dir, 0o700)
        env = dict(os.environ)
        env["AGX_HOME"] = str(tmp_dir)
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            _agx_cmd("set-cookie", "--from-stdin", "--sync"),
            input=_build_slot_curl(authuser, cookie_header),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            env=env,
            **_win_no_window_kwargs(),
        )
        if proc.returncode != 0:
            st = _read_agx_state(tmp_dir)
            if st and not st.get("logged_in"):
                return {
                    "ok": True,
                    "authuser": str(authuser),
                    "logged_in": False,
                    "gaia_id": "",
                    "email_masked": "",
                    "tier": "",
                    "models": [],
                    "synced_at": "",
                    "tmp_dir": tmp_dir,
                }
            raw_err = (proc.stderr or "").strip() or (proc.stdout or f"exit {proc.returncode}").strip()
            msg = _redact(raw_err)
            return {"ok": False, "authuser": str(authuser), "tmp_dir": tmp_dir, "error": msg[-240:]}
        st = _read_agx_state(tmp_dir)
        avail = list(st.get("available_models") or [])
        email_masked = _mask_email(str(st.get("email") or "")) or str(st.get("account_masked") or "")
        return {
            "ok": True,
            "authuser": str(st.get("authuser") if st.get("authuser") is not None else authuser),
            "logged_in": bool(st.get("logged_in", False)),
            "gaia_id": str(st.get("gaia_id") or ""),
            "email": str(st.get("email") or "").strip(),
            "email_masked": email_masked,
            "tier": _infer_tier(avail),
            "models": _model_names(avail),
            "synced_at": str(st.get("synced_at") or ""),
            "tmp_dir": tmp_dir,
        }
    except Exception as exc:
        return {"ok": False, "authuser": str(authuser), "tmp_dir": tmp_dir, "error": _redact(str(exc))[:240]}


def _cleanup_probes(probes: list[dict[str, Any]]) -> None:
    for p in probes:
        td = p.get("tmp_dir")
        if isinstance(td, Path):
            shutil.rmtree(td, ignore_errors=True)


def _probe_batch(slots: list[int], cookie_header: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for idx, slot in enumerate(slots):
        if idx > 0:
            time.sleep(0.5)
        res = _probe_slot(slot, cookie_header)
        results.append(res)
        if not res.get("ok"):
            break
    return results


def _format_probe_diagnostic(probe_errors: list[str], fallback: str) -> tuple[str, str]:
    raw_detail = probe_errors[0] if probe_errors else ""
    for err in probe_errors:
        low = err.lower()
        if "www.google.com" in low or "429" in low:
            return (
                "Google paused automatic syncing to verify you're human. Open Gemini in a tab once, complete the check if prompted, then click Sync.",
                raw_detail,
            )
        if "curl: (47)" in low or "redirects" in low:
            return (
                "Your Google session needs a quick refresh. Open Gemini in a tab, reload the page, then click Sync.",
                raw_detail,
            )
        if (
            "accounts.google.com" in low
            or "not logged in" in low
            or "未登录" in err
            or "cookie" in low
            or "401" in low
            or "403" in low
        ):
            return (
                "You're not signed into Gemini in this browser. Open Gemini, sign in, then click Sync.",
                raw_detail,
            )
        if "timed out" in low or "timeout" in low:
            return (
                "Google took too long to respond. Check your internet connection and click Sync again.",
                raw_detail,
            )
    return fallback, raw_detail


def _write_sync_diag(diag: dict[str, Any]) -> None:
    _ensure_dirs()
    _atomic_write_json(DIAG_FILE, diag)


def _probe_diag_rows(probes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    errs: list[str] = []
    for p in probes:
        err = _redact(str(p.get("error") or ""))[:200]
        rows.append({
            "authuser": p.get("authuser"),
            "ok": bool(p.get("ok")),
            "logged_in": bool(p.get("logged_in")),
            "has_gaia": bool(p.get("gaia_id")),
            "error": err,
        })
        if err and err not in errs:
            errs.append(err)
    return rows, errs[:2]


def _handle_native_sync(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "status").strip().lower()
    if action == "status":
        with _pool_lock():
            pool = _load_pool_unlocked()
            need_q = [
                aid
                for aid, r in pool["accounts"].items()
                if r.get("logged_in") and not isinstance(r.get("quota"), dict)
            ]
        if need_q:
            _refresh_quota_for_accounts(need_q, force=False, max_age_sec=600.0)
        return {"ok": True, **_handle_accounts_status({"verify": False, "include_full_email": True})}

    if action == "switch":
        out = _handle_accounts_switch({
            "account_id": payload.get("account_id"),
            "reset_cooldown": bool(payload.get("reset_cooldown", False)),
        })
        if out.get("ok"):
            out["pool"] = _handle_accounts_status({"verify": False, "include_full_email": True})
        return out

    if action == "remove":
        out = _handle_accounts_remove({"account_id": payload.get("account_id")})
        if out.get("ok"):
            out["pool"] = _handle_accounts_status({"verify": False, "include_full_email": True})
        return out

    ok_ck, cookie_or_err = _validate_cookie_header(payload.get("cookies"))
    if not ok_ck:
        return {"ok": False, "error": cookie_or_err}
    cookie_header = cookie_or_err
    cookie_keys = [p.split("=", 1)[0].strip() for p in cookie_header.split(";") if "=" in p]
    raw_warmup = payload.get("warmup")
    warmup = (
        {
            "ok": bool(raw_warmup.get("ok")),
            "status": raw_warmup.get("status"),
            "finalHost": _redact(str(raw_warmup.get("finalHost") or ""))[:120],
            "error": _redact(str(raw_warmup.get("error") or ""))[:160],
        }
        if isinstance(raw_warmup, dict)
        else None
    )

    if action == "enroll":
        try:
            slot = int(payload.get("authuser"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Invalid authuser slot."}
        if not 0 <= slot <= 20:
            return {"ok": False, "error": "authuser slot out of range (0..20)."}
        label = str(payload.get("label") or "").strip()
        out = _import_cookie_text(_build_slot_curl(slot, cookie_header), label=label)
        if out.get("ok"):
            if out.get("account_id"):
                _refresh_quota_for_accounts([str(out["account_id"])], force=True)
            out["pool"] = _handle_accounts_status({"verify": False, "include_full_email": True})
        return out

    if action == "refresh":
        with _pool_lock():
            pool = _load_pool_unlocked()
            enrolled = {
                aid: {"gaia_id": str(rec.get("gaia_id") or ""), "authuser": str(rec.get("authuser") or "0")}
                for aid, rec in pool["accounts"].items()
            }
        if not enrolled:
            return {
                "ok": True,
                "refreshed": [],
                "unmatched": [],
                "total_accounts": 0,
                "ready_accounts": 0,
                "active_account": "",
                "accounts": [],
                "message": "No accounts connected yet. Click Find Accounts below to add one.",
            }

        probes: list[dict[str, Any]] = []
        try:
            initial_slots: list[int] = []
            for info in enrolled.values():
                try:
                    s = int(info["authuser"])
                except ValueError:
                    s = 0
                if s not in initial_slots:
                    initial_slots.append(s)

            probes.extend(_probe_batch(initial_slots, cookie_header))
            by_gaia: dict[str, dict[str, Any]] = {}
            for p in probes:
                gid = p.get("gaia_id") or ""
                if p.get("ok") and p.get("logged_in") and gid and gid not in by_gaia:
                    by_gaia[gid] = p

            no_errors = all(p.get("ok") for p in probes)
            missing_gaia = any((not info["gaia_id"] or info["gaia_id"] not in by_gaia) for info in enrolled.values())
            if no_errors and by_gaia and missing_gaia:
                remaining = [s for s in range(10) if s not in initial_slots]
                consecutive_miss = 0
                for s in remaining:
                    time.sleep(0.5)
                    p = _probe_slot(s, cookie_header)
                    probes.append(p)
                    if not p.get("ok"):
                        break
                    gid = p.get("gaia_id") or ""
                    if p.get("logged_in") and gid and gid not in by_gaia:
                        by_gaia[gid] = p
                        consecutive_miss = 0
                    else:
                        consecutive_miss += 1
                    if all(info["gaia_id"] in by_gaia for info in enrolled.values() if info["gaia_id"]):
                        break
                    if consecutive_miss >= 2:
                        break

            refreshed: list[str] = []
            unmatched: list[str] = []
            with _pool_lock():
                pool = _load_pool_unlocked()
                for aid, rec in pool["accounts"].items():
                    gid = str(rec.get("gaia_id") or "")
                    match = by_gaia.get(gid) if gid else None
                    if match:
                        _apply_tmp_to_existing(pool, aid, match["tmp_dir"])
                        refreshed.append(aid)
                    else:
                        unmatched.append(aid)
                if refreshed:
                    _save_pool_unlocked(pool)
            if refreshed:
                _refresh_quota_for_accounts(refreshed, force=True)
            probe_diag, probe_errors = _probe_diag_rows(probes)
            diagnostic = ""
            raw_error = ""
            if not refreshed and unmatched:
                if probe_errors:
                    diagnostic, raw_error = _format_probe_diagnostic(
                        probe_errors,
                        "Something unexpected prevented syncing with Gemini. Open Gemini in a tab, then click Sync.",
                    )
                elif by_gaia:
                    diagnostic = "Your saved account isn't signed into this browser profile. Sign in with that account here, or install this extension in the profile where it's signed in."
                else:
                    diagnostic = "You're not signed into Google in this browser. Sign in to Google, then click Sync."
            _write_sync_diag({
                "ts": time.time(),
                "action": action,
                "cookie_keys": cookie_keys,
                "warmup": warmup,
                "probes": probe_diag,
                "refreshed": refreshed,
                "unmatched": unmatched,
                "diagnostic": diagnostic,
                "raw_error": raw_error,
            })
            out_refresh: dict[str, Any] = {
                "ok": True,
                "refreshed": refreshed,
                "unmatched": unmatched,
                **_handle_accounts_status({"verify": False, "include_full_email": True}),
            }
            if diagnostic:
                out_refresh["diagnostic"] = diagnostic
                if raw_error:
                    out_refresh["raw_error"] = raw_error
                out_refresh["probe_errors"] = probe_errors
            return out_refresh
        finally:
            _cleanup_probes(probes)

    if action == "discover":
        try:
            max_slots = max(1, min(12, int(payload.get("max_slots", 10))))
        except (TypeError, ValueError):
            max_slots = 10

        probes: list[dict[str, Any]] = []
        try:
            seen_gaia: dict[str, dict[str, Any]] = {}
            consecutive_miss = 0
            for idx in range(max_slots):
                if idx > 0:
                    time.sleep(0.5)
                p = _probe_slot(idx, cookie_header)
                probes.append(p)
                if not p.get("ok"):
                    break
                gid = p.get("gaia_id") or ""
                if p.get("logged_in") and gid and gid not in seen_gaia:
                    seen_gaia[gid] = p
                    consecutive_miss = 0
                else:
                    consecutive_miss += 1
                    if consecutive_miss >= 2:
                        break

            discovered: list[dict[str, Any]] = []
            refreshed: list[str] = []
            with _pool_lock():
                pool = _load_pool_unlocked()
                gaia_to_id = {
                    str(rec.get("gaia_id") or ""): aid
                    for aid, rec in pool["accounts"].items()
                    if rec.get("gaia_id")
                }
                for gid, p in seen_gaia.items():
                    aid = gaia_to_id.get(gid, "")
                    if aid:
                        _apply_tmp_to_existing(pool, aid, p["tmp_dir"])
                        refreshed.append(aid)
                    discovered.append({
                        "authuser": p["authuser"],
                        "gaia_id": gid,
                        "email": p.get("email") or p["email_masked"],
                        "email_masked": p["email_masked"],
                        "tier": p["tier"],
                        "models": p["models"],
                        "in_pool": bool(aid),
                        "account_id": aid,
                    })
                if refreshed:
                    _save_pool_unlocked(pool)
            if refreshed:
                _refresh_quota_for_accounts(refreshed, force=True)
            probe_diag, probe_errors = _probe_diag_rows(probes)
            diagnostic = ""
            raw_error = ""
            if not discovered:
                diagnostic, raw_error = _format_probe_diagnostic(
                    probe_errors,
                    "You're not signed into Google in this browser. Sign in to Google, then click Sync.",
                )
            _write_sync_diag({
                "ts": time.time(),
                "action": action,
                "cookie_keys": cookie_keys,
                "warmup": warmup,
                "probes": probe_diag,
                "discovered_count": len(discovered),
                "refreshed": refreshed,
                "diagnostic": diagnostic,
                "raw_error": raw_error,
            })
            out_disc: dict[str, Any] = {
                "ok": True,
                "discovered": discovered,
                "refreshed": refreshed,
                **_handle_accounts_status({"verify": False, "include_full_email": True}),
            }
            if diagnostic:
                out_disc["diagnostic"] = diagnostic
                if raw_error:
                    out_disc["raw_error"] = raw_error
                out_disc["probe_errors"] = probe_errors
            return out_disc
        finally:
            _cleanup_probes(probes)

    return {"ok": False, "error": f"Unknown native-sync action: {action}"}


def _handle_accounts_add_clipboard(args: dict[str, Any]) -> dict[str, Any]:
    label = str(args.get("label") or "").strip()
    return _import_cookie_text(_read_clipboard(), label=label)


def _handle_accounts_switch(args: dict[str, Any]) -> dict[str, Any]:
    acc_id = str(args.get("account_id") or "").strip()
    reset_cd = bool(args.get("reset_cooldown", False))
    with _pool_lock():
        pool = _load_pool_unlocked()
        rec = pool["accounts"].get(acc_id)
        if not rec:
            return {"ok": False, "error": f"Unknown account_id '{acc_id}'. Available: {list(pool['accounts'].keys())}"}
        pool["active_account"] = acc_id
        if reset_cd:
            rec["cooldown_until"] = 0.0
            rec["cooldown_reason"] = ""
            rec["last_error"] = ""
        _save_pool_unlocked(pool)
    return {
        "ok": True,
        "active_account": acc_id,
        "email_masked": rec.get("email_masked"),
        "cooldown_cleared": reset_cd,
    }


def _handle_accounts_remove(args: dict[str, Any]) -> dict[str, Any]:
    acc_id = str(args.get("account_id") or "").strip()
    with _pool_lock():
        pool = _load_pool_unlocked()
        rec = pool["accounts"].pop(acc_id, None)
        if not rec:
            return {"ok": False, "error": f"Unknown account_id '{acc_id}'."}
        agx_home = Path(rec["agx_home"])
        _evict_worker(str(agx_home))
        try:
            if agx_home.resolve().parent == ACCOUNTS_DIR.resolve():
                shutil.rmtree(agx_home, ignore_errors=True)
        except Exception:
            pass
        if pool.get("active_account") == acc_id:
            pool["active_account"] = next(iter(pool["accounts"].keys()), "")
        _save_pool_unlocked(pool)
    return {"ok": True, "removed": acc_id, "active_account": pool["active_account"]}


def _account_supports_model(rec: dict[str, Any], requested_model: str) -> bool:
    req = (requested_model or "").strip().lower()
    if not req or req in ("auto", "flash-lite", "flash_lite"):
        return True
    tier = str(rec.get("tier") or "unknown").lower()
    models_blob = " ".join(str(m).lower() for m in (rec.get("models") or []))
    if req in ("carbon", "ultra"):
        return tier == "ultra" or "carbon" in models_blob
    if req in ("neon", "pro", "hydrogen", "fast"):
        return tier in ("pro", "ultra") or any(tok in models_blob for tok in ("neon", "hydrogen"))
    return True


def _smart_account_score(rec: dict[str, Any], now: float, requested_model: str = "") -> tuple[Any, ...]:
    model_ok = 1 if _account_supports_model(rec, requested_model) else 0
    tier_rank = TIER_RANK.get(str(rec.get("tier") or "unknown").lower(), 0)
    qv = _effective_quota_view(rec, now)
    min_left = qv["min_left_pct"] if qv is not None else 100.0
    credits_5h = qv["five_hour_credits"] if qv is not None else 0
    healthy_band = 1 if min_left >= 15.0 else 0
    headroom_bucket = int(min_left // 5)
    ts = [float(x) for x in (rec.get("requests_ts") or []) if isinstance(x, (int, float)) and float(x) >= now - 3600.0]
    req_1h = len(ts)
    last_used = float(rec.get("last_used_at") or 0.0)
    return (model_ok, tier_rank, healthy_band, headroom_bucket, credits_5h, -req_1h, -last_used)


def _ordered_ready_accounts(pool: dict[str, Any], preferred: str = "", requested_model: str = "") -> list[str]:
    now = time.time()
    accounts = pool["accounts"]
    ready_ids = [aid for aid, rec in accounts.items() if _account_state(rec, now)[0] == "ready"]
    if not ready_ids:
        return []
    ranked = sorted(
        ready_ids,
        key=lambda aid: _smart_account_score(accounts[aid], now, requested_model=requested_model),
        reverse=True,
    )
    if preferred and preferred in ranked:
        pref_rec = accounts[preferred]
        pref_qv = _effective_quota_view(pref_rec, now)
        pref_min_left = pref_qv["min_left_pct"] if pref_qv is not None else 100.0
        if _account_supports_model(pref_rec, requested_model) and pref_min_left >= 15.0:
            ranked.remove(preferred)
            ranked.insert(0, preferred)
    return ranked


def _mark_account_issue(acc_id: str, kind: str, reason: str, requested_model: str = "") -> str:
    now = time.time()
    live_quota: dict[str, Any] | None = None
    if kind == "quota":
        with _pool_lock():
            pool0 = _load_pool_unlocked()
            rec0 = pool0["accounts"].get(acc_id)
            home0 = Path(rec0["agx_home"]) if rec0 else None
            slot0 = str(rec0.get("authuser") or "0") if rec0 else "0"
        if home0 is not None:
            live_quota = _fetch_account_usage(home0, slot0)

    with _pool_lock():
        pool = _load_pool_unlocked()
        rec = pool["accounts"].get(acc_id)
        if rec:
            rec["last_error"] = _redact(reason[:240])
            if kind == "quota":
                cd = _parse_cooldown_seconds(reason)
                rec["cooldown_until"] = now + cd
                rec["cooldown_reason"] = _redact(reason[:160])
                rec["quota_hits"] = int(rec.get("quota_hits") or 0) + 1
                if live_quota is not None:
                    _sync_quota_cooldown(rec, live_quota, now)
            elif kind == "auth":
                rec["logged_in"] = False
        next_candidates = _ordered_ready_accounts(pool, requested_model=requested_model)
        next_acc = next((a for a in next_candidates if a != acc_id), "")
        if next_acc:
            pool["active_account"] = next_acc
        _save_pool_unlocked(pool)
    return next_acc


def _record_request(acc_id: str, task_id: str = "", conv_id: str = "", session_key: str = "") -> None:
    now = time.time()
    with _pool_lock():
        pool = _load_pool_unlocked()
        rec = pool["accounts"].get(acc_id)
        if rec:
            ts = _prune_requests(rec, now)
            ts.append(now)
            rec["last_used_at"] = now
        if task_id:
            pool["task_map"][task_id] = acc_id
        if conv_id:
            pool["conv_map"][conv_id] = acc_id
        if session_key:
            pool["session_map"][session_key] = acc_id
        _save_pool_unlocked(pool)


def _extract_result_payload(resp: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
    res = resp.get("result")
    if not isinstance(res, dict):
        err = resp.get("error") or {}
        return True, str(err.get("message") or err), None
    is_err = bool(res.get("isError", False))
    texts = [
        str(c.get("text") or "")
        for c in (res.get("content") or [])
        if isinstance(c, dict) and c.get("type") == "text"
    ]
    text_blob = "\n".join(texts)
    sc = res.get("structuredContent") if isinstance(res.get("structuredContent"), dict) else None
    if sc is None and text_blob.startswith("{"):
        try:
            parsed = json.loads(text_blob)
            if isinstance(parsed, dict):
                sc = parsed
        except Exception:
            pass
    return is_err, text_blob, sc


def _wrap_tool_result(obj: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "isError": is_error,
        "content": [{"type": "text", "text": json.dumps(obj, ensure_ascii=False, indent=2)}],
        "structuredContent": obj,
    }


def _annotate_response(resp: dict[str, Any], pool_meta: dict[str, Any]) -> dict[str, Any]:
    res = resp.get("result")
    if not isinstance(res, dict):
        return resp
    _, _, sc = _extract_result_payload(resp)
    if isinstance(sc, dict):
        sc_out = dict(sc)
        sc_out["_pool"] = pool_meta
        res["structuredContent"] = sc_out
        res["content"] = [{"type": "text", "text": json.dumps(sc_out, ensure_ascii=False, indent=2)}]
    return resp


def _route_upstream_tool(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
    with _pool_lock():
        pool = _load_pool_unlocked()

    if not pool["accounts"]:
        return {
            "result": _wrap_tool_result(
                {"error": "No agx accounts configured. Open Gemini Sync extension and add an account."},
                is_error=True,
            )
        }

    if tool_name in ("agx_task_status", "agx_task_reply", "agx_task_cancel"):
        tid = str(tool_args.get("task_id") or "").strip()
        acc_id = pool["task_map"].get(tid) if tid else pool.get("active_account")
        if not acc_id or acc_id not in pool["accounts"]:
            acc_id = pool.get("active_account") or next(iter(pool["accounts"].keys()))
        rec = pool["accounts"][acc_id]
        resp = _get_worker(rec["agx_home"]).call("tools/call", {"name": tool_name, "arguments": tool_args})
        is_err, text_blob, sc = _extract_result_payload(resp)
        kind, reason = _detect_failure_kind(text_blob, sc)
        meta: dict[str, Any] = {"account_id": acc_id, "email_masked": rec.get("email_masked")}
        if kind:
            next_acc = _mark_account_issue(acc_id, kind, reason)
            meta["marked"] = kind
            if next_acc:
                meta["switched_active_to"] = next_acc
        return _annotate_response(resp, meta)

    if tool_name == "agx_conversation_read":
        cid = str(tool_args.get("conversation") or "").strip()
        acc_id = pool["conv_map"].get(cid) or pool.get("active_account") or next(iter(pool["accounts"].keys()))
        rec = pool["accounts"][acc_id]
        resp = _get_worker(rec["agx_home"]).call("tools/call", {"name": tool_name, "arguments": tool_args})
        return _annotate_response(resp, {"account_id": acc_id, "email_masked": rec.get("email_masked")})

    if tool_name in ("agx_task_start", "agx_relay_chat"):
        preferred = ""
        requested_model = str(tool_args.get("model") or "").strip().lower()
        if tool_name == "agx_relay_chat":
            sk = str(tool_args.get("session_key") or "default")
            preferred = pool["session_map"].get(sk, "")
        elif tool_args.get("conversation"):
            preferred = pool["conv_map"].get(str(tool_args["conversation"]), "")

        candidates = _ordered_ready_accounts(pool, preferred=preferred, requested_model=requested_model)
        if not candidates:
            now = time.time()
            details = [
                {
                    "id": aid,
                    "email_masked": r.get("email_masked"),
                    "status": _account_state(r, now)[0],
                    "cooldown_remaining": _format_duration(_account_state(r, now)[1]),
                }
                for aid, r in pool["accounts"].items()
            ]
            return {
                "result": _wrap_tool_result(
                    {
                        "error": "All agx accounts are in cooldown or expired.",
                        "accounts": details,
                    },
                    is_error=True,
                )
            }

        failed_over: list[dict[str, str]] = []
        last_resp: dict[str, Any] | None = None
        for idx, acc_id in enumerate(candidates):
            rec = pool["accounts"][acc_id]
            call_args = dict(tool_args)
            if idx > 0:
                if tool_name == "agx_task_start":
                    call_args.pop("conversation", None)
                elif tool_name == "agx_relay_chat":
                    call_args.pop("bind_conversation", None)
                    call_args["reset_context"] = True

            resp = _get_worker(rec["agx_home"]).call("tools/call", {"name": tool_name, "arguments": call_args})
            last_resp = resp
            is_err, text_blob, sc = _extract_result_payload(resp)
            kind, reason = _detect_failure_kind(text_blob, sc)
            if kind and (is_err or (isinstance(sc, dict) and sc.get("status") == "failed")):
                _mark_account_issue(acc_id, kind, reason, requested_model=requested_model)
                failed_over.append({"account_id": acc_id, "reason": kind})
                continue

            tid = str((sc or {}).get("task_id") or "")
            cid = str((sc or {}).get("conversation_id") or "")
            sk = str(tool_args.get("session_key") or "") if tool_name == "agx_relay_chat" else ""
            _record_request(acc_id, task_id=tid, conv_id=cid, session_key=sk)
            _refresh_quota_for_accounts([acc_id], force=False, max_age_sec=180.0)
            with _pool_lock():
                p2 = _load_pool_unlocked()
                if p2.get("active_account") != acc_id:
                    p2["active_account"] = acc_id
                    _save_pool_unlocked(p2)
            meta: dict[str, Any] = {"account_id": acc_id, "email_masked": rec.get("email_masked")}
            if failed_over:
                meta["failed_over_from"] = failed_over
            return _annotate_response(resp, meta)

        assert last_resp is not None
        return _annotate_response(last_resp, {"failed_over_from": failed_over, "all_candidates_exhausted": True})

    acc_id = pool.get("active_account") or next(iter(pool["accounts"].keys()))
    rec = pool["accounts"][acc_id]
    resp = _get_worker(rec["agx_home"]).call("tools/call", {"name": tool_name, "arguments": tool_args})
    return _annotate_response(resp, {"account_id": acc_id, "email_masked": rec.get("email_masked")})


def _get_upstream_tools() -> list[dict[str, Any]]:
    global _TOOLS_CACHE
    if _TOOLS_CACHE is not None:
        return _TOOLS_CACHE
    try:
        import mcp_server  # type: ignore

        tools = getattr(mcp_server, "TOOL_DEFINITIONS", None)
        if isinstance(tools, list) and tools:
            _TOOLS_CACHE = tools
            return tools
    except Exception:
        pass
    try:
        _get_agx_cli()
        import mcp_server  # type: ignore

        tools = getattr(mcp_server, "TOOL_DEFINITIONS", None)
        if isinstance(tools, list) and tools:
            _TOOLS_CACHE = tools
            return tools
    except Exception:
        pass
    with _pool_lock():
        pool = _load_pool_unlocked()
    if pool["accounts"]:
        acc_id = pool.get("active_account") or next(iter(pool["accounts"].keys()))
        agx_home = pool["accounts"][acc_id]["agx_home"]
    else:
        agx_home = str(LEGACY_AGX_HOME)
    resp = _get_worker(agx_home).call("tools/list", {})
    tools = (resp.get("result") or {}).get("tools")
    if isinstance(tools, list):
        _TOOLS_CACHE = tools
        return tools
    return []


def _handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        req_ver = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": req_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "agx multi-account smart quota failover MCP server (native host daemon). "
                    "Automatically routes across accounts by remaining 5h/weekly quota and tier."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        upstream = _get_upstream_tools()
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [*upstream, *POOL_TOOLS]}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": _wrap_tool_result({"error": "arguments must be a JSON object"}, is_error=True),
            }
        try:
            if name == "agx_accounts_status":
                return {"jsonrpc": "2.0", "id": msg_id, "result": _wrap_tool_result(_handle_accounts_status(args))}
            if name == "agx_accounts_add_from_clipboard":
                out = _handle_accounts_add_clipboard(args)
                return {"jsonrpc": "2.0", "id": msg_id, "result": _wrap_tool_result(out, is_error=not out.get("ok"))}
            if name == "agx_accounts_switch":
                out = _handle_accounts_switch(args)
                return {"jsonrpc": "2.0", "id": msg_id, "result": _wrap_tool_result(out, is_error=not out.get("ok"))}
            if name == "agx_accounts_remove":
                out = _handle_accounts_remove(args)
                return {"jsonrpc": "2.0", "id": msg_id, "result": _wrap_tool_result(out, is_error=not out.get("ok"))}

            routed = _route_upstream_tool(name, args)
            if "error" in routed:
                return {"jsonrpc": "2.0", "id": msg_id, "error": routed["error"]}
            return {"jsonrpc": "2.0", "id": msg_id, "result": routed["result"]}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": _wrap_tool_result({"error": _redact(f"{type(exc).__name__}: {exc}")}, is_error=True),
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _handle_cli_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sub = str(payload.get("sub") or "status").strip().lower()
    if sub == "status":
        return _handle_accounts_status({"verify": bool(payload.get("verify", False)), "include_full_email": True})
    if sub == "add-stdin":
        return _import_cookie_text(str(payload.get("raw") or ""), label=str(payload.get("label") or ""))
    if sub == "switch":
        return _handle_accounts_switch({
            "account_id": payload.get("account_id"),
            "reset_cooldown": bool(payload.get("reset_cooldown", False)),
        })
    if sub == "remove":
        return _handle_accounts_remove({"account_id": payload.get("account_id")})
    return {"ok": False, "error": f"Unknown cli subcommand: {sub}"}


class _DaemonHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_handler(token: str):
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if self.headers.get("Origin"):
                self._send_json(403, {"ok": False, "error": "Forbidden Origin"})
                return False
            auth = self.headers.get("Authorization") or ""
            expected = f"Bearer {token}"
            if not hmac.compare_digest(auth, expected):
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            if n > 8 * 1024 * 1024:
                raise ValueError("Payload too large")
            raw = self.rfile.read(n).decode("utf-8", errors="replace").lstrip("\ufeff")
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("Payload must be a JSON object")
            return obj

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                return
            if self.path == "/health":
                with _WORKERS_LOCK:
                    wc = len(_WORKERS)
                self._send_json(200, {"ok": True, "pid": os.getpid(), "workers": wc})
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                return
            try:
                body = self._read_json()
                if self.path == "/mcp":
                    resp = _handle_message(body)
                    if resp is None:
                        self.send_response(204)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self._send_json(200, resp)
                    return
                if self.path == "/native-sync":
                    self._send_json(200, _handle_native_sync(body))
                    return
                if self.path == "/cli":
                    self._send_json(200, _handle_cli_payload(body))
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})
            except Exception as exc:
                self._send_json(200, {"ok": False, "error": _redact(str(exc))})

    return _Handler


def _run_daemon() -> int:
    _ensure_dirs()
    lock_fd = os.open(str(DAEMON_LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _lock_fd(lock_fd, nonblock=True)
    except OSError:
        os.close(lock_fd)
        return 0

    stop_ev = threading.Event()
    reaper = threading.Thread(target=_reap_idle_workers_loop, args=(stop_ev,), daemon=True)
    reaper.start()

    token = secrets.token_hex(32)
    srv = _DaemonHTTPServer(("127.0.0.1", 0), _make_handler(token))
    port = int(srv.server_address[1])
    _atomic_write_json(
        DAEMON_INFO_FILE,
        {"port": port, "token": token, "pid": os.getpid(), "started_at": time.time()},
    )
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        stop_ev.set()
        _close_all_workers()
        srv.server_close()
        try:
            _unlock_fd(lock_fd)
        finally:
            os.close(lock_fd)
    return 0


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _run_stdio() -> int:
    for raw_line in sys.stdin:
        line = raw_line.lstrip("\ufeff").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
            continue
        if isinstance(msg, dict):
            resp = _handle_message(msg)
            if resp is not None:
                _emit(resp)
    return 0


def main() -> int:
    if sys.platform == "win32":
        os.environ.setdefault("PYTHONUTF8", "1")
    if "--stdio" in sys.argv[1:]:
        return _run_stdio()
    return _run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
