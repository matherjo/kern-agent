"""
Platform-aware daemon management.

start()            — run the sync loop in the foreground (called by the OS service)
install_service()  — register kern-agent as an OS service (run once at setup)
uninstall_service()— remove the OS service
service_status()   — return "running" | "stopped" | "not_installed"

Platform dispatch:
  macOS   → LaunchAgent  (~//Library/LaunchAgents/org.kernai.agent.plist)
  Linux   → systemd user (//~/.config/systemd/user/kern-agent.service)
  Windows → Scheduled Task (matches the real install path in windows.ps1 --
            NOT an NSSM-managed Service; NSSM was never actually shipped)
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("kern.daemon")

_LABEL   = "org.kernai.agent"       # macOS plist label / Linux unit name
_SVC_WIN = "KERNLocalAgent"         # Windows Scheduled Task name (must match windows.ps1)


def _exe_path() -> str:
    """Return path to the kern-agent executable (frozen or Python script)."""
    if getattr(sys, "frozen", False):
        return sys.executable
    # Running as plain Python — point at main.py
    return f"{sys.executable} {Path(__file__).parent / 'main.py'}"


# ── macOS LaunchAgent ─────────────────────────────────────────────────────────

def _macos_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_LABEL}.plist"


def _macos_plist_content(exe: str, log_path: Path) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
    "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>             <string>{_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        {"".join(f"<string>{p}</string>" for p in exe.split())}
        <string>run</string>
    </array>
    <key>RunAtLoad</key>         <true/>
    <key>KeepAlive</key>         <true/>
    <key>StandardOutPath</key>   <string>{log_path}.out</string>
    <key>StandardErrorPath</key> <string>{log_path}.err</string>
</dict>
</plist>"""


def _install_macos():
    from .config import config_dir
    exe      = _exe_path()
    log_path = config_dir() / "kern-agent"
    plist    = _macos_plist_path()
    plist.write_text(_macos_plist_content(exe, log_path))
    subprocess.run(["launchctl", "load", "-w", str(plist)], check=True)
    log.info("LaunchAgent installed: %s", plist)


def _uninstall_macos():
    plist = _macos_plist_path()
    if plist.exists():
        subprocess.run(["launchctl", "unload", str(plist)], check=False)
        plist.unlink()
        log.info("LaunchAgent removed")


def _status_macos() -> str:
    plist = _macos_plist_path()
    if not plist.exists():
        return "not_installed"
    r = subprocess.run(
        ["launchctl", "list", _LABEL],
        capture_output=True, text=True
    )
    return "running" if r.returncode == 0 else "stopped"


# ── Linux systemd user ────────────────────────────────────────────────────────

def _systemd_unit_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    unit_dir    = config_home / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    return unit_dir / "kern-agent.service"


def _systemd_unit_content(exe: str) -> str:
    return f"""[Unit]
Description=KERN Local Agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={exe} run
Restart=on-failure
RestartSec=60

[Install]
WantedBy=default.target
"""


def _install_linux():
    exe  = _exe_path()
    unit = _systemd_unit_path()
    unit.write_text(_systemd_unit_content(exe))
    subprocess.run(["systemctl", "--user", "daemon-reload"],            check=True)
    subprocess.run(["systemctl", "--user", "enable", "kern-agent"],     check=True)
    subprocess.run(["systemctl", "--user", "start",  "kern-agent"],     check=True)
    log.info("systemd user service installed and started")


def _uninstall_linux():
    subprocess.run(["systemctl", "--user", "stop",    "kern-agent"], check=False)
    subprocess.run(["systemctl", "--user", "disable", "kern-agent"], check=False)
    unit = _systemd_unit_path()
    if unit.exists():
        unit.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    log.info("systemd user service removed")


def _status_linux() -> str:
    unit = _systemd_unit_path()
    if not unit.exists():
        return "not_installed"
    r = subprocess.run(
        ["systemctl", "--user", "is-active", "kern-agent"],
        capture_output=True, text=True
    )
    return "running" if r.stdout.strip() == "active" else "stopped"


# ── Windows NSSM ──────────────────────────────────────────────────────────────

def _install_windows():
    exe = _exe_path().split()[0]
    subprocess.run(["schtasks", "/Delete", "/TN", _SVC_WIN, "/F"], capture_output=True)
    subprocess.run(
        ["schtasks", "/Create", "/TN", _SVC_WIN,
         "/TR", f'"{exe}" run', "/SC", "ONLOGON", "/RL", "LIMITED", "/F"],
        check=True,
    )
    subprocess.run(["schtasks", "/Run", "/TN", _SVC_WIN], check=True)
    log.info("Windows Scheduled Task '%s' installed", _SVC_WIN)


def _uninstall_windows():
    subprocess.run(["schtasks", "/End",    "/TN", _SVC_WIN], capture_output=True)
    subprocess.run(["schtasks", "/Delete", "/TN", _SVC_WIN, "/F"], capture_output=True)
    log.info("Windows Scheduled Task '%s' removed", _SVC_WIN)


def _status_windows() -> str:
    # windows.ps1 registers KERNLocalAgent as a Scheduled Task, not a Windows
    # Service -- this must query the same mechanism it actually installs via,
    # or a real, successful install permanently reads back as "not_installed".
    r = subprocess.run(
        ["schtasks", "/Query", "/TN", _SVC_WIN, "/FO", "LIST", "/V"],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        return "not_installed"
    return "running" if "Running" in r.stdout else "stopped"


# ── Public API ────────────────────────────────────────────────────────────────

def install_service():
    if sys.platform == "darwin":
        _install_macos()
    elif sys.platform == "win32":
        _install_windows()
    else:
        _install_linux()


def uninstall_service():
    if sys.platform == "darwin":
        _uninstall_macos()
    elif sys.platform == "win32":
        _uninstall_windows()
    else:
        _uninstall_linux()


def service_status() -> str:
    if sys.platform == "darwin":
        return _status_macos()
    elif sys.platform == "win32":
        return _status_windows()
    else:
        return _status_linux()


def start(interval: int | None = None):
    """Run the sync loop. Blocks forever; called by the OS service."""
    from .config import load_config
    from .sync   import SyncEngine

    cfg      = load_config()
    interval = interval or cfg.get("sync_interval", 3600)

    log.info("KERN Local Agent starting (interval=%ds)", interval)

    def _shutdown(sig, frame):
        log.info("Shutting down")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT,  _shutdown)

    while True:
        try:
            engine = SyncEngine()
            engine.run_once()
        except Exception as e:
            log.error("Sync cycle failed: %s", e)
        log.info("Next sync in %ds", interval)
        time.sleep(interval)
