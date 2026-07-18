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


def _setup_infisical(set_secret, update_config) -> list[dict]:
    """Bootstrap sources from Infisical. Returns configured source list."""
    import json as _json
    from .infisical import InfisicalClient, bootstrap_sources

    print("\n── Infisical credential bootstrap ───────────────────────────────")
    print("  Credentials will be pulled automatically. You only enter this once.\n")

    url        = _prompt("Infisical URL", "")
    client_id  = _prompt("Machine identity Client ID")
    client_sec = _prompt("Machine identity Client Secret", secret=True)
    project_id = _prompt("Project ID")

    client = InfisicalClient(url, client_id, client_sec, project_id)
    print("  Testing connection...", end=" ", flush=True)
    if not client.test():
        print("FAILED")
        print("  Could not connect to Infisical. Check URL and credentials.")
        return []
    print("OK")

    # Store identity in keychain — single entry, everything else derives from it
    set_secret("infisical_identity", _json.dumps({
        "url": url, "client_id": client_id,
        "client_secret": client_sec, "project_id": project_id,
    }))
    print("  Identity stored in OS keychain.")

    sources, found = bootstrap_sources(client)
    print(f"  {found} source(s) configured from Infisical.")
    if sources:
        update_config(sources=sources)
    return sources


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

    # Sources — Infisical bootstrap (preferred) or manual
    print("\n── Data sources ─────────────────────────────────────────────────")
    use_infisical = _prompt("Pull credentials from Infisical? (Y/n)", "Y").lower()
    sources = []

    if use_infisical != "n":
        sources = _setup_infisical(set_secret, update_config)
        if not sources:
            print("  Falling back to manual source entry.")
            use_infisical = "n"

    if use_infisical == "n":
        print("  Available: imap_email, local_files, gcal")
        print("  (Press Enter with no input to finish)\n")
        while True:
            stype = _prompt("Source type (or Enter to finish)").strip().lower()
            if not stype:
                break
            if stype not in ("imap_email", "gcal", "local_files"):
                print(f"  Unknown source type '{stype}'")
                continue
            label = _prompt("Label", stype)
            if stype == "imap_email":
                host       = _prompt("IMAP host", "imap.gmail.com")
                port       = _prompt("IMAP port", "993")
                username   = _prompt("Email address")
                secret_key = f"imap_{username.replace('@','_').replace('.','_')}"
                password   = _prompt("App password", secret=True)
                set_secret(secret_key, password)
                sources.append({
                    "type": "imap_email", "label": label,
                    "host": host, "port": int(port),
                    "username": username, "secret_key": secret_key,
                    "folders": ["INBOX"], "max_age_days": 90,
                })
            elif stype == "local_files":
                path = _prompt("Directory path (e.g. ~/Documents/Vault)")
                exts = _prompt("Extensions (comma-separated)", ".md,.txt")
                ext_list = [e.strip() for e in exts.split(",") if e.strip()]
                sources.append({
                    "type": "local_files", "label": label,
                    "path": path,
                    "extensions": ext_list,
                    "follow_symlinks": False,
                    "max_file_kb": 500,
                })
            elif stype == "gcal":
                print()
                print("  Google Calendar uses OAuth2 — you need a client_id, client_secret,")
                print("  and refresh_token from a Google Cloud OAuth app.")
                print("  See: https://developers.google.com/calendar/api/quickstart/python")
                print("  Once you have these, enter them below.")
                print()
                username      = _prompt("Google account email")
                client_id     = _prompt("OAuth client_id")
                client_secret = _prompt("OAuth client_secret", secret=True)
                refresh_token = _prompt("OAuth refresh_token", secret=True)
                secret_key    = f"gcal_oauth_{username.replace('@','_').replace('.','_')}"
                import json as _json_gcal
                creds = _json_gcal.dumps({
                    "client_id":     client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "token_uri":     "https://oauth2.googleapis.com/token",
                })
                set_secret(secret_key, creds)
                sources.append({
                    "type": "gcal", "label": label,
                    "secret_key": secret_key,
                    "look_ahead_days": 30,
                    "max_age_days": 90,
                })
        if sources:
            update_config(sources=sources)

    if not sources:
        print("\n  WARNING: No sources configured. Run 'kern-agent setup' again to add them.")

    # Embedding provider
    print("\n── Embedding provider ───────────────────────────────────────────")
    print("  kern     — KERN managed, no extra account needed (Recommended)")
    print("  ollama   — local, free, private (slow on CPU)")
    print("  together — direct Together AI account (~$0.008/1M tokens)")
    print("  openai   — direct OpenAI account (~$0.02/1M tokens)")
    embed_provider = _prompt("Provider", cfg.get("embed_provider", "kern")).lower()
    if embed_provider not in ("kern", "together", "ollama", "openai", "voyage"):
        embed_provider = "kern"
    update_config(embed_provider=embed_provider)

    if embed_provider == "kern":
        print("  KERN proxy selected — embedding handled server-side, no extra setup needed.")
    elif embed_provider == "together":
        existing_key = get_secret("together_api_key")
        if existing_key:
            print(f"  Together key already set (ends ...{existing_key[-6:]})")
            if _prompt("Replace? (y/N)", "N").lower() == "y":
                existing_key = None
        if not existing_key:
            key = _prompt("Together AI API key (tgp_...)", secret=True)
            if key:
                set_secret("together_api_key", key)
                print("  Together key stored in OS keychain.")
    elif embed_provider == "openai":
        existing_key = get_secret("openai_api_key")
        if existing_key:
            print(f"  OpenAI key already set (ends ...{existing_key[-6:]})")
            if _prompt("Replace? (y/N)", "N").lower() == "y":
                existing_key = None
        if not existing_key:
            key = _prompt("OpenAI API key (sk-...)", secret=True)
            if key:
                set_secret("openai_api_key", key)
                print("  OpenAI key stored in OS keychain.")
    elif embed_provider == "voyage":
        existing_key = get_secret("voyage_api_key")
        if existing_key:
            print(f"  Voyage key already set (ends ...{existing_key[-6:]})")
            if _prompt("Replace? (y/N)", "N").lower() == "y":
                existing_key = None
        if not existing_key:
            key = _prompt("Voyage API key (pa-...)", secret=True)
            if key:
                set_secret("voyage_api_key", key)
                print("  Voyage key stored in OS keychain.")
    else:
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


# ── discover ──────────────────────────────────────────────────────────────────

def cmd_discover(_args):
    from .config import load_config, get_secret
    from .discover import run_discovery, print_discovery

    cfg = load_config()
    result = run_discovery(cfg, get_secret)
    print_discovery(result)

    # Offer to add unconfigured sources (only if running interactively)
    unconfigured = result.get("unconfigured", [])
    if unconfigured and sys.stdin.isatty():
        for src in unconfigured:
            try:
                ans = _prompt(f"Add {src['name']} ({src['items']:,} files)? (Y/n)", "Y").lower()
            except EOFError:
                break
            if ans != "n":
                _add_local_files_source(src["name"], src["path"])


def _add_local_files_source(label: str, path: str):
    from .config import load_config, update_config
    cfg = load_config()
    sources = cfg.get("sources", [])
    # Avoid duplicate paths
    existing_paths = {s.get("path", "") for s in sources if s.get("type") == "local_files"}
    resolved = str(__import__("pathlib").Path(path).expanduser().resolve())
    if resolved in existing_paths:
        print(f"  Already configured: {resolved}")
        return
    sources.append({
        "type":            "local_files",
        "label":           label.lower().replace(" ", "_"),
        "path":            path,
        "extensions":      [".md", ".txt", ".pdf", ".docx", ".csv", ".html"],
        "follow_symlinks": False,
        "max_file_kb":     500,
    })
    update_config(sources=sources)
    print(f"  Added: {label} ({path})")


# ── add-source ────────────────────────────────────────────────────────────────

def cmd_add_source(_args):
    """Interactively add a new source to the agent config."""
    from .config import load_config, update_config, set_secret

    print("\n── Add Data Source ──────────────────────────────────────────────")

    # Auto-detect available cloud drives first
    from .discover import _CLOUD_DRIVES, _count_files
    from .config import load_config as _load
    cfg = _load()
    existing_paths = {
        str(__import__("pathlib").Path(s.get("path", "")).expanduser().resolve())
        for s in cfg.get("sources", []) if s.get("type") == "local_files"
    }

    detected: list[tuple[str, str]] = []
    for _id, name, candidates in _CLOUD_DRIVES:
        for c in candidates:
            if c.exists() and str(c.resolve()) not in existing_paths:
                count = _count_files(c)
                detected.append((name, str(c)))
                print(f"  Detected: {name} ({count:,} files) → {c}")
                break

    print()
    stype = _prompt("Source type (imap_email / local_files / gcal)").strip().lower()
    if not stype:
        return

    label = _prompt("Label", stype)
    if stype == "local_files":
        if detected:
            print("  Detected paths above. Enter one of them or a custom path.")
        path = _prompt("Directory path")
        exts = _prompt("Extensions", ".md,.txt,.pdf,.docx,.csv,.html")
        ext_list = [e.strip() for e in exts.split(",") if e.strip()]
        _add_local_files_source(label, path)

    elif stype == "imap_email":
        host     = _prompt("IMAP host", "imap.gmail.com")
        port     = _prompt("IMAP port", "993")
        username = _prompt("Email address")
        secret_key = f"imap_{username.replace('@','_').replace('.','_')}"
        password = _prompt("App password", secret=True)
        set_secret(secret_key, password)
        sources = cfg.get("sources", [])
        sources.append({
            "type": "imap_email", "label": label,
            "host": host, "port": int(port),
            "username": username, "secret_key": secret_key,
            "folders": ["INBOX"], "max_age_days": 90,
        })
        update_config(sources=sources)
        print(f"  Added: email / {username}")

    elif stype == "gcal":
        username      = _prompt("Google account email")
        client_id     = _prompt("OAuth client_id")
        client_secret = _prompt("OAuth client_secret", secret=True)
        refresh_token = _prompt("OAuth refresh_token", secret=True)
        secret_key    = f"gcal_oauth_{username.replace('@','_').replace('.','_')}"
        import json as _j
        creds = _j.dumps({
            "client_id": client_id, "client_secret": client_secret,
            "refresh_token": refresh_token,
            "token_uri": "https://oauth2.googleapis.com/token",
        })
        set_secret(secret_key, creds)
        sources = cfg.get("sources", [])
        sources.append({
            "type": "gcal", "label": label, "secret_key": secret_key,
            "look_ahead_days": 30, "max_age_days": 90,
        })
        update_config(sources=sources)
        print(f"  Added: Google Calendar for {username}")
    else:
        print(f"  Unknown type: {stype}")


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

def cmd_set_token(args):
    """Non-interactive token + URL config for unattended installs (thin bootstrap)."""
    import os
    from .config import set_secret, update_config
    token = getattr(args, "token", None) or os.environ.get("KERN_TENANT_TOKEN")
    if not token:
        print("ERROR: provide --token or set KERN_TENANT_TOKEN", file=sys.stderr)
        sys.exit(1)
    set_secret("tenant_token", token)
    updates = {}
    if getattr(args, "ingest_url", None):
        updates["ingest_url"] = args.ingest_url
    if getattr(args, "api_url", None):
        updates["api_url"] = args.api_url
    if updates:
        update_config(**updates)
    print(f"Tenant token stored (ends ...{token[-6:]}).")


def main():
    parser = argparse.ArgumentParser(
        prog="kern-agent",
        description="KERN Local Agent",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("setup",      help="First-run interactive setup")
    p_settoken = sub.add_parser("set-token", help="Set tenant token non-interactively (unattended install)")
    p_settoken.add_argument("--token",      default=None, help="Tenant token (or set KERN_TENANT_TOKEN env var)")
    p_settoken.add_argument("--ingest-url", default=None, help="Override ingest URL")
    p_settoken.add_argument("--api-url",    default=None, help="Override API URL")
    sub.add_parser("sync",       help="Run one sync cycle and exit")
    sub.add_parser("run",        help="Run daemon loop (used by OS service)")
    sub.add_parser("status",     help="Show agent status")
    sub.add_parser("sources",    help="List configured data sources")
    sub.add_parser("discover",   help="Scan sources and detect unconfigured cloud drives")
    sub.add_parser("add-source", help="Add a new data source interactively")
    sub.add_parser("version",    help="Print agent version")
    sub.add_parser("update",     help="Check for agent updates")
    sub.add_parser("uninstall",  help="Remove service and credentials")

    args = parser.parse_args()

    commands = {
        "setup":      cmd_setup,
        "set-token":  cmd_set_token,
        "sync":       cmd_sync,
        "run":        cmd_run,
        "status":     cmd_status,
        "sources":    cmd_sources,
        "discover":   cmd_discover,
        "add-source": cmd_add_source,
        "version":    cmd_version,
        "update":     cmd_update,
        "uninstall":  cmd_uninstall,
    }

    if args.command not in commands:
        parser.print_help()
        sys.exit(1)

    commands[args.command](args)


if __name__ == "__main__":
    main()
