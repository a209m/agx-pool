<div align="center">
  <img src="extension/icon128.png" width="80" alt="agx-pool icon" />
  <h1>agx-pool</h1>
  <p><strong>Smart multi-account quota failover, native zero-WSL Windows shim, and 1-click browser cookie auto-sync for <a href="https://github.com/xsser/agx">xsser/agx</a>.</strong></p>
</div>

> **Built for `xsser/agx` — modular so you can use it however you want.**
> `agx-pool` is an unofficial companion layer around [xsser/agx](https://github.com/xsser/agx) (MIT). Use the full stack for seamless multi-account Gemini Web MCP tooling across Antigravity, OpenCode, Codex, and Claude, or pick individual components (native Windows shim, browser sync extension, CLI, or loopback daemon) for your own workflow.

---

## Why `agx-pool`?

- **Smart quota-aware failover:** Reads live Gemini Web 5-hour & weekly `/usage` quotas (`getUsageInfo`), rotates automatically on quota/429 hits (`RESOURCE_EXHAUSTED`, `1030`, `1037`, `1087`), and picks the healthiest account.
- **Zero-WSL native Windows support:** Runs unmodified upstream `xsser/agx` (`agx.pyz`) directly on Windows 10/11 via `daemon/agx_win_shim.py` (`msvcrt.flock`, Win32 `OpenProcess`/`PeekNamedPipe`, `curl.exe`) — **no WSL2 VM needed**.
- **Shared low-RAM daemon:** Single loopback daemon (`~43 MB` idle daemon / `~33 MB` active warm worker) serves every open IDE/CLI window simultaneously, caches `tools/list`, and evicts idle workers after 3 minutes.
- **Zero-terminal account sync:** Chromium MV3 extension (`extension/`) discovers signed-in Google `/u/N` accounts in Chrome/Brave/Edge without opening Gemini and silently refreshes cookies over Chromium Native Messaging (`com.agx.cookie_sync`).

---

## Use It However You Want

Every piece is self-contained and standard-library only (zero third-party Go, Python, or JS dependencies):

| Component | Path | Standalone Use Case |
| :--- | :--- | :--- |
| **Loopback Pool Daemon** | [`daemon/agx_pool_daemon.py`](daemon/agx_pool_daemon.py) | Run `--stdio` directly as a pure-Python MCP server (no Go required), or daemonize behind loopback HTTP. |
| **Native Windows Shim** | [`daemon/agx_win_shim.py`](daemon/agx_win_shim.py) | Run unmodified upstream `xsser/agx` zipapp on Windows natively via `python agx_win_shim.py <args>` without WSL2. |
| **Go Bridge** | [`bridge/`](bridge/) | Zero-dependency Go binary (`agx-bridge`) exposing `mcp`, `cli`, and `native-host` (Chrome Native Messaging framing). |
| **Browser Auto-Sync Extension** | [`extension/`](extension/) | MV3 popup + background worker (`cookies` + `nativeMessaging`) syncing Google `/u/N` sessions in Brave/Chrome/Edge. |
| **Windows Fallback GUI** | [`desktop/agx-accounts-ui.ps1`](desktop/agx-accounts-ui.ps1) | Optional WPF popup (`Get-Clipboard` / paste-cURL / account switcher) with zero LLM tokens spent. |

---

## Quick Start

### 1. Install

**Windows (PowerShell — 1-line install):**

```powershell
irm https://raw.githubusercontent.com/a209m/agx-pool/main/install.ps1 | iex
```

Requires Python 3.10+, Windows `curl.exe` (built into Windows 10/11), and Go 1.22+ (to compile `agx-bridge.exe`).

**macOS / Linux (1-line install):**

```bash
curl -fsSL https://raw.githubusercontent.com/a209m/agx-pool/main/install.sh | bash
```

Requires Python 3.10+, `curl` or `wget`, and optionally Go 1.22+ (needed for Chromium native messaging and `agx-bridge`; Python `--stdio` works without Go).

<details>
<summary>Or install from a local git clone</summary>

Windows (PowerShell):
```powershell
git clone https://github.com/a209m/agx-pool.git
cd agx-pool
.\install.ps1
```

macOS / Linux:
```bash
git clone https://github.com/a209m/agx-pool.git
cd agx-pool
./install.sh
```

</details>

### 2. Load the Browser Extension (Optional, 1-Click Sync)

1. Open `chrome://extensions`, `brave://extensions`, or `edge://extensions`.
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `~/.config/agx/chrome-extension` (on Windows: `%USERPROFILE%\.config\agx\chrome-extension`).
4. Click the extension icon -> **Find Accounts** -> click **Add** (or **Add All**) on any signed-in Google account.

*(Because [`extension/manifest.json`](extension/manifest.json) pins an explicit public `"key"`, the extension ID stays fixed as `hgaodgbplicohehgndmnhcophgdemkbj` to match `com.agx.cookie_sync`.)*

### 3. Wire Into Your MCP Client

**Antigravity / Claude Desktop / generic `mcpServers` (`mcp_config.json`):**

Windows:
```json
{
  "mcpServers": {
    "agx": {
      "command": "C:\\Users\\<YOU>\\.config\\agx\\agx-bridge.exe",
      "args": ["mcp"]
    }
  }
}
```

macOS / Linux:
```json
{
  "mcpServers": {
    "agx": {
      "command": "/home/<YOU>/.config/agx/agx-bridge",
      "args": ["mcp"]
    }
  }
}
```

**Codex (`~/.codex/config.toml`):**

```toml
[mcp_servers.agx]
command = "C:\\Users\\<YOU>\\.config\\agx\\agx-bridge.exe"
args = ["mcp"]
```

**Go-optional pure-Python fallback (`--stdio`):**

```json
{
  "mcpServers": {
    "agx": {
      "command": "python3",
      "args": ["/path/to/.config/agx/agx_pool_daemon.py", "--stdio"]
    }
  }
}
```

---

## MCP Tools & CLI

### Added Pool Management Tools
- `agx_accounts_status` — list accounts, email, `/u/N` slot, plan tier, live 5h/weekly quotas, cooldowns, and request counters.
- `agx_accounts_add_from_clipboard` — import account cookies straight from OS clipboard (cookies stay local; never echoed to LLM context).
- `agx_accounts_switch` — switch active account (`account_id`, optional `reset_cooldown`).
- `agx_accounts_remove` — remove an enrolled account from the pool.

*(All upstream `xsser/agx` MCP tools — `agx_auth_status`, `agx_conversations_list`, `agx_conversation_read`, `agx_task_start`, `agx_task_status`, `agx_task_reply`, `agx_task_cancel`, `agx_mcp_model`, `agx_relay_chat` — pass straight through the active pool worker.)*

### Bridge CLI Subcommands

```text
agx-bridge cli status [--verify]
agx-bridge cli add-stdin [--label <name>]
agx-bridge cli switch <account_id> [--reset]
agx-bridge cli remove <account_id>
```

---

## Architecture & Security

```text
MCP Client (Antigravity / Codex / OpenCode) ──stdio──▶ ┐
Chromium Extension ──Native Messaging (4B framed)─────▶ ├─▶ agx-bridge ──HTTP+Bearer──▶ agx_pool_daemon.py (127.0.0.1:0)
Terminal / WPF GUI ──CLI────────────────────────────────▶ ┘                                 └─▶ xsser/agx worker (+ agx_win_shim on Win)
```

- **Ephemeral loopback binding:** Daemon binds strictly to `127.0.0.1:0` and writes port + 256-bit random Bearer token to `~/.config/agx-pool/daemon.json`.
- **Browser CSRF protection:** All HTTP endpoints reject any request carrying an `Origin` header (`403 Forbidden Origin`) and check constant-time Bearer equality (`hmac.compare_digest`).
- **Locked-down state dir:** `~/.config/agx-pool` uses `chmod 700` on POSIX and current-user-only ACL protection on Windows; cookies and tokens are redacted from diagnostic logs and never sent to MCP callers.
- **Pinned Native Messaging:** Only extension ID `hgaodgbplicohehgndmnhcophgdemkbj` is permitted in `com.agx.cookie_sync.json`.

---

## Credits & License

- Built as an unofficial companion/pool layer for **[xsser/agx](https://github.com/xsser/agx)** (MIT License). `install.ps1` and `install.sh` fetch the unmodified `agx` zipapp directly from `xsser/agx`.
- Licensed under the **[MIT License](LICENSE)**.
