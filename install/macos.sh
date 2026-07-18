#!/bin/bash
# KERN Local Agent — macOS Installer (LA-1)
# Downloads kern-agent binary, installs Ollama, pulls nomic-embed-text,
# and runs first-time setup.
#
# Usage:
#   bash macos.sh                     (downloads latest binary from KERN)
#   bash macos.sh /path/to/kern-agent (use local binary, e.g. for testing)
#   KERN_API_URL=https://app.kernai.org bash macos.sh

set -euo pipefail

KERN_API_URL="${KERN_API_URL:-https://app.kernai.org}"
BINARY_DEST="/usr/local/bin/kern-agent"
LOCAL_BINARY="${1:-}"

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║   KERN Local Agent — macOS Installer     ║"
echo "╚══════════════════════════════════════════╝"
echo ""
echo "  KERN API: $KERN_API_URL"
echo ""

# ── Homebrew check (for curl, etc.) ────────────────────────────────────────────
if ! command -v curl &>/dev/null; then
    echo "ERROR: curl not found. Install Xcode Command Line Tools:"
    echo "  xcode-select --install"
    exit 1
fi

# ── Ollama ─────────────────────────────────────────────────────────────────────
if ! command -v ollama &>/dev/null; then
    echo "Installing Ollama..."
    curl -fsSL https://ollama.ai/install.sh | sh
else
    echo "Ollama: $(ollama --version) (already installed)"
fi

# Ensure Ollama daemon is running
if ! pgrep -x ollama &>/dev/null; then
    echo "Starting Ollama..."
    ollama serve &>/dev/null &
    sleep 3
fi

# Pull embedding model
if ollama list 2>/dev/null | grep -q "nomic-embed-text"; then
    echo "nomic-embed-text: already present"
else
    echo "Pulling nomic-embed-text (375MB, one-time download)..."
    ollama pull nomic-embed-text
fi

# ── kern-agent binary ─────────────────────────────────────────────────────────
echo ""
if [[ -n "$LOCAL_BINARY" ]]; then
    echo "Using local binary: $LOCAL_BINARY"
    cp "$LOCAL_BINARY" "$BINARY_DEST"
else
    echo "Downloading kern-agent..."
    TMP_BIN=$(mktemp)
    curl -fsSL "$KERN_API_URL/api/v1/agent/download?platform=macos" -o "$TMP_BIN"
    if [[ ! -s "$TMP_BIN" ]]; then
        echo "ERROR: Download failed or empty response from $KERN_API_URL"
        echo "If you have a local binary, run: bash macos.sh /path/to/kern-agent"
        rm -f "$TMP_BIN"
        exit 1
    fi
    cp "$TMP_BIN" "$BINARY_DEST"
    rm -f "$TMP_BIN"
fi

chmod +x "$BINARY_DEST"
echo "kern-agent installed to $BINARY_DEST"

# ── First-run setup ───────────────────────────────────────────────────────────
echo ""
echo "Running first-run setup..."
echo "  (You will be prompted for your KERN tenant token and data sources)"
echo ""
"$BINARY_DEST" setup

echo ""
echo "Installation complete."
echo "  Run 'kern-agent status' to verify."
echo "  Run 'kern-agent sync'   to trigger a manual sync."
echo ""
