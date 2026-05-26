"""
Build kern-agent standalone binary using PyInstaller.
Run on each target platform to produce a native executable.

Usage:
    python build.py                    # build for current platform
    python build.py --onefile          # single-file executable (larger but simpler to ship)

Output:
    dist/kern-agent          (macOS / Linux)
    dist/kern-agent.exe      (Windows)
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent

def main():
    onefile = "--onefile" in sys.argv

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name",       "kern-agent",
        "--clean",
        "--noconfirm",
        "--hidden-import", "keyring.backends.SecretService",
        "--hidden-import", "keyring.backends.macOS",
        "--hidden-import", "keyring.backends.Windows",
        "--hidden-import", "keyring.backends.fail",
    ]

    if onefile:
        cmd.append("--onefile")
    else:
        cmd.append("--onedir")

    cmd.append(str(ROOT / "main.py"))

    print(f"Building kern-agent ({'onefile' if onefile else 'onedir'}) for {sys.platform}...")
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode == 0:
        out = "dist/kern-agent" + (".exe" if sys.platform == "win32" else "")
        print(f"\nBuild complete: {ROOT / out}")
        print("Run the platform installer script in install/ to deploy.")
    else:
        print("Build failed.")
        sys.exit(1)

if __name__ == "__main__":
    main()
