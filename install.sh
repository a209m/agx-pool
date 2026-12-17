#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="${BASH_SOURCE[0]:-}"
REPO_ROOT=""
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
  REPO_ROOT="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
fi

TEMP_STAGE=""
cleanup() {
  if [[ -n "$TEMP_STAGE" && -d "$TEMP_STAGE" ]]; then
    rm -rf "$TEMP_STAGE"
  fi
}
trap cleanup EXIT

TAR_URL="https://github.com/a209m/agx-pool/archive/refs/heads/main.tar.gz"
if [[ -z "$REPO_ROOT" || ! -f "$REPO_ROOT/daemon/agx_pool_daemon.py" ]]; then
  TEMP_STAGE="$(mktemp -d)"
  echo "Downloading agx-pool bundle..."
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$TAR_URL" | tar -xz -C "$TEMP_STAGE"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- "$TAR_URL" | tar -xz -C "$TEMP_STAGE"
  else
    echo "Error: need curl or wget to download agx-pool." >&2
    exit 1
  fi
  REPO_ROOT="$(find "$TEMP_STAGE" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [[ -z "$REPO_ROOT" || ! -f "$REPO_ROOT/daemon/agx_pool_daemon.py" ]]; then
    echo "Error: downloaded archive missing daemon/agx_pool_daemon.py" >&2
    exit 1
  fi
fi

INSTALL_DIR="${AGX_INSTALL_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/agx}"
EXT_DIR="$INSTALL_DIR/chrome-extension"
POOL_DIR="$HOME/.config/agx-pool"
EXT_ID="hgaodgbplicohehgndmnhcophgdemkbj"
HOST_NAME="com.agx.cookie_sync"
AGX_URL="https://raw.githubusercontent.com/xsser/agx/main/bin/agx"
BRIDGE_BIN="$INSTALL_DIR/agx-bridge"

echo "Installing agx-pool to $INSTALL_DIR ..."
mkdir -p "$INSTALL_DIR" "$EXT_DIR" "$POOL_DIR"
chmod 700 "$POOL_DIR"

cp -f "$REPO_ROOT/daemon/"*.py "$INSTALL_DIR/"
cp -f "$REPO_ROOT/extension/"* "$EXT_DIR/"

# Download unmodified upstream xsser/agx zipapp
if [[ "${SKIP_AGX_DOWNLOAD:-0}" != "1" ]]; then
  echo "Downloading upstream xsser/agx zipapp -> $INSTALL_DIR/agx.pyz ..."
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$AGX_URL" -o "$INSTALL_DIR/agx.pyz"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$INSTALL_DIR/agx.pyz" "$AGX_URL"
  else
    echo "Error: need curl or wget to download upstream agx." >&2
    exit 1
  fi
  chmod 755 "$INSTALL_DIR/agx.pyz"
fi

# Build Go bridge & register Chromium Native Messaging Hosts
HAS_BRIDGE=0
if command -v go >/dev/null 2>&1; then
  echo "Building agx-bridge ..."
  (cd "$REPO_ROOT/bridge" && go build -ldflags="-s -w" -o "$BRIDGE_BIN" .)
  chmod 755 "$BRIDGE_BIN"
  HAS_BRIDGE=1

  MANIFEST_JSON="$(cat <<EOF
{
  "name": "$HOST_NAME",
  "description": "AGX Pool Cookie Sync Native Messaging Host",
  "path": "$BRIDGE_BIN",
  "type": "stdio",
  "allowed_origins": [
    "chrome-extension://$EXT_ID/"
  ]
}
EOF
)"

  HOST_DIRS=()
  if [[ "$(uname -s)" == "Darwin" ]]; then
    CANDIDATES=(
      "$HOME/Library/Application Support/Google/Chrome"
      "$HOME/Library/Application Support/BraveSoftware/Brave-Browser"
      "$HOME/Library/Application Support/Chromium"
      "$HOME/Library/Application Support/Microsoft Edge"
    )
    for base in "${CANDIDATES[@]}"; do
      [[ -d "$base" ]] && HOST_DIRS+=("$base/NativeMessagingHosts")
    done
    if [[ ${#HOST_DIRS[@]} -eq 0 ]]; then
      HOST_DIRS+=("$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts")
    fi
  else
    CFG_BASE="${XDG_CONFIG_HOME:-$HOME/.config}"
    CANDIDATES=(
      "$CFG_BASE/google-chrome"
      "$CFG_BASE/BraveSoftware/Brave-Browser"
      "$CFG_BASE/chromium"
      "$CFG_BASE/microsoft-edge"
    )
    for base in "${CANDIDATES[@]}"; do
      [[ -d "$base" ]] && HOST_DIRS+=("$base/NativeMessagingHosts")
    done
    if [[ ${#HOST_DIRS[@]} -eq 0 ]]; then
      HOST_DIRS+=("$CFG_BASE/google-chrome/NativeMessagingHosts")
    fi
  fi

  for dir in "${HOST_DIRS[@]}"; do
    mkdir -p "$dir"
    printf '%s\n' "$MANIFEST_JSON" > "$dir/$HOST_NAME.json"
    echo "Registered native messaging host: $dir/$HOST_NAME.json"
  done
else
  echo "Note: 'go' not found on PATH — skipping agx-bridge build & native messaging host."
  echo "      Install Go 1.22+ for browser auto-sync + CLI/HTTP pooling, or use --stdio fallback below."
fi

echo ""
echo "Installed successfully!"
echo "1. Load unpacked Chromium extension from:"
echo "   $EXT_DIR"
if [[ "$HAS_BRIDGE" -eq 1 ]]; then
  echo "2. MCP server command (shared loopback daemon):"
  echo "   command: \"$BRIDGE_BIN\", args: [\"mcp\"]"
else
  echo "2. Go-optional MCP server fallback (direct stdio):"
  echo "   command: \"python3\", args: [\"$INSTALL_DIR/agx_pool_daemon.py\", \"--stdio\"]"
fi
