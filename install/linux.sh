#!/bin/bash
# KERN Local Agent - Linux thin bootstrap (decision cv/397).
#
# Downloads the self-contained kern-agent binary, verifies it, installs it as a
# per-user systemd service, self-tests, and reports the outcome. No Python/pip/
# Ollama on the client. Fails fast. No root required. Linux binaries need no
# code-signing.
#
# Usage:  KERN_TENANT_TOKEN=kern_xxxx bash linux.sh
set -euo pipefail

TOKEN="${KERN_TENANT_TOKEN:-${1:-}}"
API_URL="${KERN_API_URL:-https://app.kernai.org}"
INGEST_URL="${KERN_INGEST_URL:-https://ingest.kernai.org/v1/ingest}"
BASE_URL="${KERN_BASE_URL:-https://app.kernai.org/local-agent}"

[ -n "$TOKEN" ] || { echo "ERROR: set KERN_TENANT_TOKEN (or pass as arg 1)"; exit 1; }

case "$(uname -m)" in
  x86_64)         ARCH="linux-x64"   ;;
  aarch64|arm64)  ARCH="linux-arm64" ;;
  *) echo "ERROR: unsupported arch $(uname -m)"; exit 1 ;;
esac
echo "[install] architecture: $ARCH"

INSTALL_DIR="$HOME/.local/share/kern"
BIN="$INSTALL_DIR/kern-agent"
mkdir -p "$INSTALL_DIR"

report() {  # best-effort telemetry; never fails the install
  curl -fsS -m 10 -X POST "$API_URL/api/v1/local-agent/install-report" \
    -H "x-kern-key: $TOKEN" -H "Content-Type: application/json" \
    -d "{\"status\":\"$1\",\"detail\":\"$2\",\"arch\":\"$ARCH\"}" >/dev/null 2>&1 || true
}

# 1. Download + verify
echo "[install] downloading $BASE_URL/kern-agent-$ARCH"
curl -fSL -o "$BIN" "$BASE_URL/kern-agent-$ARCH"
EXPECTED=$(curl -fsSL "$BASE_URL/kern-agent-$ARCH.sha256" | awk '{print $1}')
ACTUAL=$(sha256sum "$BIN" | awk '{print $1}')
if [ -n "$EXPECTED" ] && [ "$EXPECTED" != "$ACTUAL" ]; then
  report failed "sha256 mismatch"; echo "ERROR: sha256 mismatch"; exit 1
fi
chmod +x "$BIN"
echo "[install] hash verified"

VERSION=$("$BIN" version 2>&1 || true)
echo "[install] installed kern-agent $VERSION"

# 2. Configure token (non-interactive)
"$BIN" set-token --token "$TOKEN" --api-url "$API_URL" --ingest-url "$INGEST_URL" \
  || { report failed "set-token failed"; exit 1; }

# 3. Register per-user systemd service
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/kern-agent.service" <<UNITEOF
[Unit]
Description=KERN Local Agent
After=network-online.target

[Service]
ExecStart=$BIN run
Restart=on-failure
RestartSec=60

[Install]
WantedBy=default.target
UNITEOF
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now kern-agent.service
  echo "[install] systemd user service enabled + started"
else
  echo "[install] WARNING: systemctl not available; start manually with: $BIN run"
fi

# 4. Self-test
"$BIN" status || { report failed "self-test (status) nonzero"; exit 1; }

report ok "installed $ARCH $VERSION"
echo "[install] done. kern-agent $ARCH installed, configured, and running."
