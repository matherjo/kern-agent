#!/bin/bash
# KERN Local Agent — Linux installer
# Installs Ollama, pulls nomic-embed-text, installs kern-agent as a systemd user service.
# Run with: bash linux.sh <kern-agent-binary-path>

set -euo pipefail

BINARY="${1:-kern-agent}"
BINARY_DEST="$HOME/.local/bin/kern-agent"

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║   KERN Local Agent — Linux Installer     ║"
echo "╚══════════════════════════════════════════╝"
echo ""

mkdir -p "$HOME/.local/bin"

# ── Ollama ─────────────────────────────────────────────────────────────────────
if ! command -v ollama &>/dev/null; then
    echo "Installing Ollama..."
    curl -fsSL https://ollama.ai/install.sh | sh
else
    echo "Ollama already installed: $(ollama --version)"
fi

# Enable Ollama systemd service if systemd is available
if command -v systemctl &>/dev/null; then
    systemctl --user enable ollama 2>/dev/null || true
    systemctl --user start  ollama 2>/dev/null || true
fi

# Ensure Ollama is running
if ! pgrep -x ollama &>/dev/null; then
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

# Add ~/.local/bin to PATH if not already there
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.bashrc"
    export PATH="$HOME/.local/bin:$PATH"
fi

# Enable lingering so systemd user services survive logout
loginctl enable-linger "$(whoami)" 2>/dev/null || true

# ── First-run setup ───────────────────────────────────────────────────────────
echo ""
echo "Running first-run setup..."
"$BINARY_DEST" setup

echo ""
echo "Installation complete."
echo "Run 'kern-agent status' to verify."
