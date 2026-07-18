"""
Platform-agnostic config and credential storage.

Non-secret config  → ~/.config/kern-agent/config.json  (all platforms)
Secrets            → OS keychain via `keyring` library
                     macOS  : Keychain Access
                     Windows: Windows Credential Manager (DPAPI)
                     Linux  : libsecret / SecretService
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import keyring

_SERVICE = "kern-agent"

# ── Config directory (XDG on Linux/macOS, APPDATA on Windows) ────────────────

def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        d = base / "KERN" / "agent"
    else:
        d = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kern-agent"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return config_dir() / "config.json"


def _state_path() -> Path:
    return config_dir() / "state.json"


# ── Non-secret config ─────────────────────────────────────────────────────────

_DEFAULTS: dict[str, Any] = {
    "ingest_url":     "https://ingest.kernai.org/v1/ingest",
    "api_url":        "https://app.kernai.org",
    "api_key":        "",           # KERN API key for progress reporting
    "embed_provider": "kern",       # kern (proxy) | together | openai | voyage | ollama
    "ollama_url":     "http://localhost:11434",
    "embed_model":    "nomic-embed-text",
    "sync_interval":  3600,         # seconds between sync cycles
    "chunk_size":     150,          # words per chunk (capped by Together AI 512-token limit)
    "chunk_overlap":  20,
    "sources":        [],           # list of source config dicts
}


def load_config() -> dict:
    path = _config_path()
    if not path.exists():
        return dict(_DEFAULTS)
    try:
        data = json.loads(path.read_text())
        return {**_DEFAULTS, **data}
    except Exception:
        return dict(_DEFAULTS)


def save_config(cfg: dict):
    _config_path().write_text(json.dumps(cfg, indent=2))


def update_config(**kwargs):
    cfg = load_config()
    cfg.update(kwargs)
    save_config(cfg)


# ── Sync state (cursors, last-run timestamps) ─────────────────────────────────

def load_state() -> dict:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def save_state(state: dict):
    _state_path().write_text(json.dumps(state, indent=2))


def update_state(**kwargs):
    state = load_state()
    state.update(kwargs)
    save_state(state)


# ── Secrets (keyring) ─────────────────────────────────────────────────────────

def set_secret(key: str, value: str):
    keyring.set_password(_SERVICE, key, value)


def get_secret(key: str) -> str | None:
    return keyring.get_password(_SERVICE, key)


def delete_secret(key: str):
    try:
        keyring.delete_password(_SERVICE, key)
    except keyring.errors.PasswordDeleteError:
        pass


# ── Setup check ───────────────────────────────────────────────────────────────

def is_configured() -> bool:
    token = get_secret("tenant_token")
    cfg   = load_config()
    return bool(token and cfg.get("sources"))
