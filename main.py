"""
kern-agent — KERN Local Agent CLI

Commands:
  setup     Interactive first-run configuration (token, data sources, service install)
  sync      Run one sync cycle and exit
  run       Run the daemon loop (called by the OS service — not for interactive use)
  status    Show agent status and last sync stats
  sources   List configured data sources
  uninstall Remove the OS service and clear credentials
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import time
from datetime import datetime, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("kern.main")


# ── setup ─────────────────────────────────────────────────────────────────────

def _prompt(label: str, default: str = "", secret: bool = False) -> str:
    hint = f" [{default}]" if default else ""
    if secret:
        return getpass.getpass(f"  {label}{hint}: ") or default
    return input(f"  {label}{hint}: ").strip() or default


def cmd_setup(_args):
    from .config import (
        set_secret, get_secret, load_config, save_config,
        update_config, config_dir, is_configured,
    )
    from .daemon import install_service, service_status
    from .embed  import OllamaEmbedder

    print("\n╔══════════════════════════════════════════╗")
    print("║   KERN Local Agent — First-Run Setup     ║")
    print("╚══════════════════════════════════════════╝\n")

    # Tenant token
    existing = get_secret("tenant_token")
    if existing:
        print(f"  Tenant token already set (ends ...{existing[-6:]})")
        replace = _prompt("Replace it? (y/N)", "N").lower()
        if replace == "y":
            existing = None

    if not existing:
        token = _prompt("Tenant token (from your KERN welcome email)", secret=True)
        if not token:
            print("  ERROR: token required")
            sys.exit(1)
        set_secret("tenant_token", token)
        print("  Token stored in OS keychain.")

    # Ingest URL
    cfg = load_config()
    ingest_url = _prompt("Ingest URL", cfg.get("ingest_url", "https://ingest.kernai.org/v1/ingest"))
    update_config(ingest_url=ingest_url)

    # Data sources
    sources = []
    print("\n── Data sources ─────────────────────────────────────────────────")
    print("  Available: imap_email, gcal")
    print("  (Press Enter with no input to finish adding sources)\n")

    while True:
        stype = _prompt("Source type (or Enter to finish)").strip().lower()
        if not stype:
            break
        if stype not in ("imap_email", "gcal"):
            print(f"  Unknown source type '{stype}'")
            continue

        label = _prompt("Label for this source (e.g. 'Gmail work')", stype)

        if stype == "imap_email":
            host       = _prompt("IMAP host", "imap.gmail.com")
            port       = _prompt("IMAP port", "993")
            username   = _prompt("Email address")
            secret_key = f"imap_{username.replace('@','_').replace('.','_')}"
            password   = _prompt("App password (Google: myaccount.google.com/apppasswords)", secret=True)
            set_secret(secret_key, password)
            print(f"  Password stored as keyring key '{secret_key}'")
            sources.append({
                "type": "imap_email", "label": label,
                "host": host, "port": int(port),
                "username": username, "secret_key": secret_key,
                "folders": ["INBOX"], "max_age_days": 90,
            })

        elif stype == "gcal":
            username   = _prompt("Google account email")
            secret_key = f"gcal_{username.replace('@','_').replace('.','_')}"
            password   = _prompt("App password", secret=True)
            set_secret(secret_key, password)
            print(f"  Password stored as keyring key '{secret_key}'")
            sources.append({
                "type": "gcal", "label": label,
                "username": username, "secret_key": secret_key,
                "max_age_days": 90,
            })

    if not sources:
        print("\n  WARNING: No sources configured. Run 'kern-agent sources' to add them later.")
    else:
        update_config(sources=sources)
        print(f"\n  {len(sources)} source(s) configured.")

    # Ollama check
    print("\n── Ollama check ─────────────────────────────────────────────────")
    embedder = OllamaEmbedder(cfg["ollama_url"], cfg["embed_model"])
    if embedder.is_available():
        print(f"  Ollama ready — model '{cfg['embed_model']}' found.")
    else:
        print(f"  WARNING: Ollama not found at {cfg['ollama_url']}.")
        print("  Install from https://ollama.ai and run: ollama pull nomic-embed-text")

    # Service install
    print("\n── Service install ──────────────────────────────────────────────")
    status = service_status()
    if status == "not_installed":
        install_now = _prompt("Install kern-agent as a system service? (Y/n)", "Y").lower()
        if install_now != "n":
            try:
                install_service()
                print("  Service installed and started.")
            except Exception as e:
                print(f"  Service install failed: {e}")
                print("  You can run 'kern-agent run' manually to start the agent.")
    else:
        print(f"  Service status: {status} (already installed)")

    print("\n── Setup complete ───────────────────────────────────────────────")
    print(f"  Config directory: {config_dir()}")
    print("  Run 'kern-agent status' to check sync status.\n")


# ── sync ──────────────────────────────────────────────────────────────────────

def cmd_sync(_args):
    from .config import is_configured
    if not is_configured():
        print("Not configured. Run: kern-agent setup")
        sys.exit(1)
    from .sync import SyncEngine
    engine = SyncEngine()
    stats  = engine.run_once()
    if "error" in stats:
        print(f"Sync failed: {stats['error']}")
        sys.exit(1)
    print(f"Sync complete: {json.dumps(stats, indent=2)}")


# ── run (daemon loop) ─────────────────────────────────────────────────────────

def cmd_run(_args):
    from .daemon import start
    start()


# ── status ────────────────────────────────────────────────────────────────────

def cmd_status(_args):
    from .config import load_state, load_config, config_dir, is_configured
    from .daemon import service_status
    from .embed  import OllamaEmbedder

    cfg    = load_config()
    state  = load_state()
    status = service_status()

    print("\n── KERN Local Agent Status ──────────────────────────────────────")
    print(f"  Config dir  : {config_dir()}")
    print(f"  Configured  : {'yes' if is_configured() else 'NO — run setup'}")
    print(f"  Service     : {status}")

    last_sync = state.get("last_sync")
    if last_sync:
        dt = datetime.fromtimestamp(last_sync, tz=timezone.utc)
        print(f"  Last sync   : {dt.strftime('%Y-%m-%d %H:%M UTC')}")
        st = state.get("last_sync_stats", {})
        print(f"  Last stats  : {st}")
    else:
        print("  Last sync   : never")

    embedder = OllamaEmbedder(cfg["ollama_url"], cfg["embed_model"])
    print(f"  Ollama      : {'ready' if embedder.is_available() else 'unavailable'}")
    print(f"  Sources     : {len(cfg.get('sources', []))} configured")
    print()


# ── sources ───────────────────────────────────────────────────────────────────

def cmd_sources(_args):
    from .config import load_config
    cfg     = load_config()
    sources = cfg.get("sources", [])
    if not sources:
        print("No sources configured. Run: kern-agent setup")
        return
    print(f"\n{len(sources)} source(s):")
    for s in sources:
        print(f"  [{s['type']}] {s.get('label', '')} — {s.get('username', s.get('host', ''))}")
    print()


# ── version ───────────────────────────────────────────────────────────────────

def cmd_version(_args):
    from . import __version__
    print(f"kern-agent {__version__}")


# ── update ────────────────────────────────────────────────────────────────────

def cmd_update(_args):
    import urllib.request
    import urllib.error
    from . import __version__
    from .config import load_config

    cfg = load_config()
    api_url = cfg.get("api_url", "https://app.kernai.org").rstrip("/")
    endpoint = f"{api_url}/api/v1/agent/version"

    print(f"  Local version  : {__version__}")
    print(f"  Checking       : {endpoint}")

    try:
        with urllib.request.urlopen(endpoint, timeout=10) as resp:
            import json as _json
            data = _json.loads(resp.read())
    except urllib.error.URLError as e:
        print(f"  ERROR: Could not reach KERN API — {e}")
        return

    min_required = data.get("min_agent_version", "0.0.0")
    api_version  = data.get("api_version", "unknown")

    print(f"  API version    : {api_version}")
    print(f"  Min required   : {min_required}")

    def _ver(v: str) -> tuple:
        try:
            return tuple(int(x) for x in v.split("."))
        except Exception:
            return (0, 0, 0)

    if _ver(__version__) < _ver(min_required):
        print(f"\n  UPDATE REQUIRED: your agent ({__version__}) is below minimum ({min_required}).")
        print("  Download the latest release from https://kernai.org/agent or re-run the installer.")
    else:
        print(f"\n  Up to date. ({__version__} >= {min_required})")


# ── uninstall ─────────────────────────────────────────────────────────────────

def cmd_uninstall(_args):
    from .daemon import uninstall_service
    from .config import delete_secret

    confirm = input("Remove KERN Local Agent service and credentials? (yes/N): ").strip()
    if confirm.lower() != "yes":
        print("Aborted.")
        return
    uninstall_service()
    delete_secret("tenant_token")
    print("Service removed and credentials cleared.")
    print("Config files retained at your config directory. Delete manually if needed.")


# ── CLI entry point ───────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="kern-agent",
        description="KERN Local Agent",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("setup",     help="First-run interactive setup")
    sub.add_parser("sync",      help="Run one sync cycle and exit")
    sub.add_parser("run",       help="Run daemon loop (used by OS service)")
    sub.add_parser("status",    help="Show agent status")
    sub.add_parser("sources",   help="List configured data sources")
    sub.add_parser("version",   help="Print agent version")
    sub.add_parser("update",    help="Check for agent updates")
    sub.add_parser("uninstall", help="Remove service and credentials")

    args = parser.parse_args()

    commands = {
        "setup":     cmd_setup,
        "sync":      cmd_sync,
        "run":       cmd_run,
        "status":    cmd_status,
        "sources":   cmd_sources,
        "version":   cmd_version,
        "update":    cmd_update,
        "uninstall": cmd_uninstall,
    }

    if args.command not in commands:
        parser.print_help()
        sys.exit(1)

    commands[args.command](args)


if __name__ == "__main__":
    main()
