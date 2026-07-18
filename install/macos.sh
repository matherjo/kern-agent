#!/bin/bash
# KERN Local Agent - macOS thin bootstrap (decision cv/397).
#
# Downloads the self-contained kern-agent binary for this Mac's architecture,
# verifies it, strips the Gatekeeper quarantine (our signing workaround until an
# Apple Developer ID + notarization is set up), installs it as a per-user launchd
# agent, self-tests, and reports the outcome. No Python/pip/Ollama on the client.
# Fails fast. Admin NOT required.
#
# Usage:  KERN_TENANT_TOKEN=kern_xxxx bash macos.sh
set -euo pipefail

TOKEN="${KERN_TENANT_TOKEN:-${1:-}}"
API_URL="${KERN_API_URL:-https://app.kernai.org}"
INGEST_URL="${KERN_INGEST_URL:-https://ingest.kernai.org/v1/ingest}"
BASE_URL="${KERN_BASE_URL:-https://app.kernai.org/local-agent}"

[ -n "$TOKEN" ] || { echo "ERROR: set KERN_TENANT_TOKEN (or pass as arg 1)"; exit 1; }

case "$(uname -m)" in
  arm64)  ARCH="macos-arm64" ;;
  x86_64) ARCH="macos-x64"  ;;
  *) echo "ERROR: unsupported arch $(uname -m)"; exit 1 ;;
esac
echo "[install] architecture: $ARCH"

INSTALL_DIR="$HOME/Library/Application Support/KERN"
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
ACTUAL=$(shasum -a 256 "$BIN" | awk '{print $1}')
if [ -n "$EXPECTED" ] && [ "$EXPECTED" != "$ACTUAL" ]; then
  report failed "sha256 mismatch"; echo "ERROR: sha256 mismatch"; exit 1
fi
echo "[install] hash verified"

# 2. Signing workaround: strip Gatekeeper quarantine so the unsigned binary runs.
#    (Real fix later: Apple Developer ID signature + notarization.)
xattr -d com.apple.quarantine "$BIN" 2>/dev/null || true
chmod +x "$BIN"

VERSION=$("$BIN" version 2>&1 || true)
echo "[install] installed kern-agent $VERSION"

# 3. Configure token (non-interactive)
"$BIN" set-token --token "$TOKEN" --api-url "$API_URL" --ingest-url "$INGEST_URL" \
  || { report failed "set-token failed"; exit 1; }

# 4. Register per-user launchd agent
PLIST="$HOME/Library/LaunchAgents/com.kernai.local-agent.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.kernai.local-agent</string>
  <key>ProgramArguments</key><array><string>$BIN</string><string>run</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
PLISTEOF
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "[install] launchd agent loaded"

# 5. Self-test
"$BIN" status || { report failed "self-test (status) nonzero"; exit 1; }

report ok "installed $ARCH $VERSION"
echo "[install] done. kern-agent $ARCH installed, configured, and running."
