"""
KERN Source Discovery — fast pre-ingest scan.

Runs before the first full sync to give the user a clear picture of what
will be indexed: email counts, file counts, calendar event counts, and an
estimated ingestion time. Also detects cloud drives not yet configured.

Usage:
    python3 -m local_agent discover
"""
from __future__ import annotations

import imaplib
import json
import logging
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterator

log = logging.getLogger("kern.discover")

# ── Cloud drive auto-detection ────────────────────────────────────────────────

_CLOUD_DRIVES: list[tuple[str, str, list[Path]]] = [
    # (id, display_name, candidate_paths)
    ("icloud_drive", "iCloud Drive", [
        Path.home() / "Library/Mobile Documents/com~apple~CloudDocs",
        Path("C:/Users") / os.environ.get("USERNAME", "") / "iCloudDrive",
    ]),
    ("google_drive", "Google Drive", [
        # Google Drive for Desktop (macOS)
        *sorted(Path.home().glob("Library/CloudStorage/GoogleDrive-*/My Drive")),
        Path.home() / "Google Drive",
        Path.home() / "Google Drive File Stream",
        Path("C:/Users") / os.environ.get("USERNAME", "") / "Google Drive",
    ]),
    ("dropbox", "Dropbox", [
        Path.home() / "Dropbox",
        Path("C:/Users") / os.environ.get("USERNAME", "") / "Dropbox",
    ]),
    ("onedrive", "OneDrive", [
        Path.home() / "OneDrive",
        Path("C:/Users") / os.environ.get("USERNAME", "") / "OneDrive",
        *sorted(Path.home().glob("OneDrive - *")),
        *sorted((Path("C:/Users") / os.environ.get("USERNAME", "")).glob("OneDrive - *")),
    ]),
    ("sharepoint", "SharePoint (local sync)", [
        *sorted(Path.home().glob("Library/CloudStorage/OneDrive-*/Sites")),
    ]),
]

_INDEXABLE_EXTS = {
    ".md", ".txt", ".rst", ".pdf", ".docx", ".doc", ".csv",
    ".html", ".htm", ".json", ".yaml", ".yml",
}


def _count_files(path: Path, exts: set[str] | None = None) -> int:
    if exts is None:
        exts = _INDEXABLE_EXTS
    count = 0
    try:
        for p in path.rglob("*"):
            if p.is_file() and p.suffix.lower() in exts:
                count += 1
    except PermissionError:
        pass
    return count


def _count_imap(host: str, port: int, username: str, password: str,
                folders: list[str] | None = None) -> dict:
    """Return {folder: count} for each folder using IMAP STATUS (fast, no download)."""
    if folders is None:
        folders = ["INBOX"]
    counts: dict[str, int] = {}
    try:
        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(host, port, ssl_context=ctx) as imap:
            imap.login(username, password)
            for folder in folders:
                try:
                    typ, data = imap.status(f'"{folder}"', "(MESSAGES)")
                    if typ == "OK":
                        import re
                        m = re.search(r"MESSAGES (\d+)", data[0].decode())
                        counts[folder] = int(m.group(1)) if m else 0
                except Exception:
                    counts[folder] = 0
    except Exception as e:
        counts["error"] = str(e)
    return counts


def _count_gcal(creds: dict, max_age_days: int = 90, look_ahead_days: int = 30) -> int:
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    time_min = (now - timedelta(days=max_age_days)).isoformat()
    time_max = (now + timedelta(days=look_ahead_days)).isoformat()

    try:
        # Refresh access token
        body = urllib.parse.urlencode({
            "client_id":     creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type":    "refresh_token",
        }).encode()
        req = urllib.request.Request(
            creds.get("token_uri", "https://oauth2.googleapis.com/token"),
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            token_data = json.loads(resp.read())
        access_token = token_data.get("access_token", "")
        if not access_token:
            return 0

        # Fetch first page to get count
        calendar_id = creds.get("calendar_id", "primary")
        params = urllib.parse.urlencode({
            "timeMin":      time_min,
            "timeMax":      time_max,
            "singleEvents": "true",
            "orderBy":      "startTime",
            "maxResults":   "2500",
        })
        url = f"https://www.googleapis.com/calendar/v3/calendars/{urllib.parse.quote(calendar_id, safe='@')}/events?{params}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        return len(data.get("items", []))
    except Exception:
        return 0


# ── Estimate ingestion time ───────────────────────────────────────────────────
# Rough empirical: 50 chunks/4s push batch + embed latency ≈ 0.15s per raw item

def _estimate_minutes(total_items: int) -> int:
    seconds = max(1, total_items) * 0.18
    return max(1, int(seconds / 60))


# ── Main discovery function ───────────────────────────────────────────────────

def run_discovery(cfg: dict, secrets_fn) -> dict:
    """
    Scan all configured sources and detect unconfigured cloud drives.
    Returns a structured discovery result dict.
    """
    from .config import get_secret

    sources      = cfg.get("sources", [])
    result: dict = {
        "configured":    [],
        "unconfigured":  [],
        "total_items":   0,
        "est_minutes":   0,
        "scanned_at":    time.time(),
    }

    configured_paths: set[str] = set()

    for src in sources:
        stype = src.get("type")
        label = src.get("label", stype)
        entry: dict = {"type": stype, "label": label, "items": 0, "detail": {}}

        if stype == "imap_email":
            host       = src.get("host", "")
            port       = int(src.get("port", 993))
            username   = src.get("username", "")
            password   = get_secret(src.get("secret_key", ""))
            folders    = src.get("folders", ["INBOX"])
            if password:
                sys.stdout.write(f"  ◎ scanning {username}…\r")
                sys.stdout.flush()
                counts = _count_imap(host, port, username, password, folders)
                total  = sum(v for k, v in counts.items() if k != "error")
                entry["items"]   = total
                entry["detail"]  = {"email": username, "folders": counts}
            else:
                entry["items"]   = 0
                entry["detail"]  = {"email": username, "error": "no password"}

        elif stype == "local_files":
            path = Path(src.get("path", "")).expanduser().resolve()
            configured_paths.add(str(path))
            exts = set(src.get("extensions", list(_INDEXABLE_EXTS)))
            sys.stdout.write(f"  ◎ scanning {path.name}…\r")
            sys.stdout.flush()
            count = _count_files(path, exts)
            entry["items"]  = count
            entry["detail"] = {"path": str(path)}

        elif stype == "gcal":
            secret_key = src.get("secret_key", "")
            raw = get_secret(secret_key)
            if raw:
                creds = json.loads(raw)
                creds["calendar_id"] = src.get("calendar_id", "primary")
                sys.stdout.write("  ◎ scanning Google Calendar…\r")
                sys.stdout.flush()
                count = _count_gcal(creds, src.get("max_age_days", 90), src.get("look_ahead_days", 30))
                entry["items"]  = count
                entry["detail"] = {"calendar_id": creds["calendar_id"]}
            else:
                entry["items"]  = 0
                entry["detail"] = {"error": "no credentials"}

        result["configured"].append(entry)
        result["total_items"] += entry["items"]

    # Detect unconfigured cloud drives
    for drive_id, drive_name, candidates in _CLOUD_DRIVES:
        for candidate in candidates:
            if not candidate.exists():
                continue
            if str(candidate) in configured_paths:
                break
            sys.stdout.write(f"  ◎ scanning {drive_name}…\r")
            sys.stdout.flush()
            count = _count_files(candidate)
            result["unconfigured"].append({
                "id":    drive_id,
                "name":  drive_name,
                "path":  str(candidate),
                "items": count,
            })
            result["total_items"] += count
            break  # only report first found candidate per drive type

    result["est_minutes"] = _estimate_minutes(result["total_items"])
    return result


def print_discovery(result: dict):
    """Print the iPhone-setup-style discovery summary."""
    print("\n╔══════════════════════════════════════════╗")
    print("║   KERN — Intelligence Discovery          ║")
    print("╚══════════════════════════════════════════╝\n")

    configured = result.get("configured", [])
    if configured:
        print("  CONFIGURED SOURCES")
        print("  ─────────────────────────────────────────")
        for src in configured:
            stype = src["type"]
            label = src["label"].upper()
            items = src["items"]
            detail = src.get("detail", {})

            if stype == "imap_email":
                email_addr = detail.get("email", label)
                folders    = {k: v for k, v in detail.get("folders", {}).items() if k != "error"}
                folder_str = "  ".join(f"{k}: {v:,}" for k, v in folders.items()) if folders else f"{items:,} emails"
                print(f"  ✓  EMAIL / {email_addr:<28}  {items:>6,} emails  ({folder_str})")

            elif stype == "local_files":
                path = detail.get("path", "")
                print(f"  ✓  FILES / {label:<28}  {items:>6,} files   ({path})")

            elif stype == "gcal":
                cal = detail.get("calendar_id", "primary")
                print(f"  ✓  CALENDAR / {label:<25}  {items:>6,} events  ({cal})")

    unconfigured = result.get("unconfigured", [])
    if unconfigured:
        print()
        print("  DETECTED — NOT YET CONFIGURED")
        print("  ─────────────────────────────────────────")
        for src in unconfigured:
            print(f"  ○  {src['name']:<35}  {src['items']:>6,} files   ({src['path']})")

    total    = result.get("total_items", 0)
    est_mins = result.get("est_minutes", 1)
    print()
    print(f"  TOTAL  {total:,} items across all sources")
    print(f"  EST.   ~{est_mins} minute{'s' if est_mins != 1 else ''} to index everything\n")

    if unconfigured:
        print("  → Run 'kern-agent add-source' to connect the detected sources above.")
    print("  → Run 'kern-agent sync' to begin indexing.\n")
