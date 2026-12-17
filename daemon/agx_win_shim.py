#!/usr/bin/env python3
"""Minimal Windows compatibility shim to run unmodified upstream `agx` zipapp natively."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import runpy
import selectors
import subprocess
import sys
import time
import types


def _configure_stdio() -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    for stream_name in ("stdin", "stdout", "stderr"):
        st = getattr(sys, stream_name, None)
        if st is not None and hasattr(st, "reconfigure"):
            try:
                st.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


if sys.platform == "win32":
    _K32 = ctypes.windll.kernel32
    _K32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _K32.OpenProcess.restype = ctypes.c_void_p
    _K32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    _K32.GetExitCodeProcess.restype = ctypes.c_int
    _K32.CloseHandle.argtypes = [ctypes.c_void_p]
    _K32.CloseHandle.restype = ctypes.c_int
    _K32.GetFileType.argtypes = [ctypes.c_void_p]
    _K32.GetFileType.restype = ctypes.c_uint32
    _K32.PeekNamedPipe.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    _K32.PeekNamedPipe.restype = ctypes.c_int


def _win_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    handle = _K32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_uint32(0)
        if _K32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        _K32.CloseHandle(handle)


def _install_win_shims() -> None:
    import msvcrt

    # 1. fcntl.flock shim via msvcrt.locking on byte 0
    fcntl_mod = types.ModuleType("fcntl")
    fcntl_mod.LOCK_SH = 1
    fcntl_mod.LOCK_EX = 2
    fcntl_mod.LOCK_NB = 4
    fcntl_mod.LOCK_UN = 8

    def _flock(fd: int, op: int) -> None:
        nonblock = bool(op & fcntl_mod.LOCK_NB)
        base = op & ~fcntl_mod.LOCK_NB
        if base == fcntl_mod.LOCK_UN:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return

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

    fcntl_mod.flock = _flock
    sys.modules["fcntl"] = fcntl_mod

    # 2. POSIX PID / process group helpers
    orig_kill = os.kill
    os.getpgid = lambda pid: int(pid)
    os.getpgrp = lambda: os.getpid()

    def _safe_kill(pid: int, sig: int) -> None:
        if sig == 0:
            if not _win_pid_alive(int(pid)):
                raise ProcessLookupError(f"No such process: {pid}")
            return
        orig_kill(int(pid), sig)

    os.kill = _safe_kill
    os.killpg = lambda pgid, sig: _safe_kill(int(pgid), sig)

    # 3. Ensure child curl.exe / _mcp-worker never flash console windows
    orig_popen = subprocess.Popen
    CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)

    class _NoWindowPopen(orig_popen):
        def __init__(self, *args, **kwargs):
            flags = int(kwargs.get("creationflags") or 0) | CREATE_NO_WINDOW
            if kwargs.pop("start_new_session", False):
                flags |= DETACHED_PROCESS
            kwargs["creationflags"] = flags
            super().__init__(*args, **kwargs)

    subprocess.Popen = _NoWindowPopen  # type: ignore[misc]

    # 4. Retry os.replace briefly on transient Windows Defender locks
    orig_replace = os.replace

    def _retry_replace(src, dst):
        for i in range(5):
            try:
                orig_replace(src, dst)
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.03)

    os.replace = _retry_replace

    # 5. Pipe-aware selectors.DefaultSelector using Win32 PeekNamedPipe
    FILE_TYPE_PIPE = 3

    def _fd_from_fileobj(fileobj) -> int:
        if isinstance(fileobj, int):
            return fileobj
        if hasattr(fileobj, "fileno"):
            return int(fileobj.fileno())
        raise ValueError(f"Invalid file object: {fileobj!r}")

    def _is_pipe_fd(fd: int) -> bool:
        try:
            h = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
            return _K32.GetFileType(h) == FILE_TYPE_PIPE
        except Exception:
            return False

    class _WinPipeAwareSelector(selectors.BaseSelector):
        def __init__(self) -> None:
            super().__init__()
            self._sock_sel = selectors.SelectSelector()
            self._pipe_keys: dict[int, selectors.SelectorKey] = {}
            self._all_keys: dict[int, selectors.SelectorKey] = {}

        def register(self, fileobj, events, data=None):
            fd = _fd_from_fileobj(fileobj)
            if fd in self._all_keys:
                raise KeyError(f"{fileobj!r} (FD {fd}) is already registered")
            if _is_pipe_fd(fd):
                key = selectors.SelectorKey(fileobj, fd, events, data)
                self._pipe_keys[fd] = key
                self._all_keys[fd] = key
                return key
            key = self._sock_sel.register(fileobj, events, data)
            self._all_keys[fd] = key
            return key

        def unregister(self, fileobj):
            fd = _fd_from_fileobj(fileobj)
            key = self._all_keys.pop(fd, None)
            if key is None:
                raise KeyError(f"{fileobj!r} is not registered")
            if fd in self._pipe_keys:
                self._pipe_keys.pop(fd, None)
            else:
                try:
                    self._sock_sel.unregister(fileobj)
                except KeyError:
                    pass
            return key

        def modify(self, fileobj, events, data=None):
            fd = _fd_from_fileobj(fileobj)
            if fd in self._pipe_keys:
                old = self._pipe_keys[fd]
                key = selectors.SelectorKey(old.fileobj, fd, events, data)
                self._pipe_keys[fd] = key
                self._all_keys[fd] = key
                return key
            key = self._sock_sel.modify(fileobj, events, data)
            self._all_keys[fd] = key
            return key

        def select(self, timeout=None):
            if not self._pipe_keys:
                return self._sock_sel.select(timeout)

            deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
            has_socks = bool(self._sock_sel.get_map())
            avail = ctypes.c_uint32(0)

            while True:
                ready: list[tuple[selectors.SelectorKey, int]] = []
                for fd, key in list(self._pipe_keys.items()):
                    if not (key.events & selectors.EVENT_READ):
                        continue
                    try:
                        h = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
                        ok = _K32.PeekNamedPipe(h, None, 0, None, ctypes.byref(avail), None)
                    except OSError:
                        ok = 0
                    if ok == 0 or avail.value > 0:
                        ready.append((key, selectors.EVENT_READ))
                if has_socks:
                    ready.extend(self._sock_sel.select(0))
                if ready:
                    return ready
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return []
                    time.sleep(min(0.01, rem))
                else:
                    time.sleep(0.01)

        def get_map(self):
            return dict(self._all_keys)

        def close(self):
            self._pipe_keys.clear()
            self._all_keys.clear()
            self._sock_sel.close()

    selectors.DefaultSelector = _WinPipeAwareSelector  # type: ignore[misc]


def prepare_upstream_agx() -> Path:
    _configure_stdio()
    if sys.platform == "win32":
        _install_win_shims()

    pyz_path = Path(__file__).resolve().with_name("agx.pyz")
    if not pyz_path.exists():
        raise FileNotFoundError(f"Missing upstream agx archive at {pyz_path}")

    if str(pyz_path) not in sys.path:
        sys.path.insert(0, str(pyz_path))

    import agx_cli  # type: ignore
    import mcp_server  # type: ignore

    shim_path = Path(__file__).resolve()
    agx_cli.get_self_entrypoint_path = lambda: shim_path
    if sys.platform == "win32":
        mcp_server._is_expected_worker_alive = (
            lambda pid, task_id: isinstance(pid, int) and pid > 1 and _win_pid_alive(pid)
        )
    return pyz_path


def main() -> int:
    pyz_path = prepare_upstream_agx()
    runpy.run_path(str(pyz_path), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
