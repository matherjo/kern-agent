#!/bin/bash
# KERN Local Agent — macOS installer
# Installs Ollama, pulls nomic-embed-text, and sets up kern-agent via LaunchAgent.
# Run with: bash macos.sh <kern-agent-binary-path>

set -euo pipefail

BINARY="${1:-kern-agent}"
BINARY_DEST="/usr/local/bin/kern-agent"

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║   KERN Local Agent — macOS Installer     ║"
echo "╚══════════════════════════════════════════╝"
echo ""

# ── Ollama ─────────────────────────────────────────────────────────────────────
if ! command -v ollama &>/dev/null; then
    echo "Installing Ollama..."
    curl -fsSL https://ollama.ai/install.sh | sh
else
    echo "Ollama already installed: $(ollama --version)"
fi

# Ensure Ollama is running
if ! pgrep -x ollama &>/dev/null; then
    echo "Starting Ollama..."
    ollama serve &>/dev/null &
    sleep 3
fi

# Pull embedding model
if ! ollama list 2>/dev/null | grep -q "nomic-embed-text"; then
    echo "Pulling nomic-embed-text..."
    ollama pull nomic-embed-text
else
    echo "nomic-embed-text already present."
fi

# ── kern-agent binary ─────────────────────────────────────────────────────────
echo ""
echo "Installing kern-agent to $BINARY_DEST..."
cp "$BINARY" "$BINARY_DEST"
chmod +x "$BINARY_DEST"

# ── First-run setup ───────────────────────────────────────────────────────────
echo ""
echo "Running first-run setup..."
"$BINARY_DEST" setup

echo ""
echo "Installation complete."
echo "Run 'kern-agent status' to verify."
