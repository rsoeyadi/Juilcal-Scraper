"""Manage the current user's private Juilcal LaunchAgents, without copying credentials."""
import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys


DIRECTORY = Path(__file__).resolve().parent
AGENTS = Path.home() / "Library" / "LaunchAgents"
LOGS = Path.home() / "Library" / "Logs" / "Juilcal"
LABELS = {"scheduled": "com.juilcal.refresh", "check": "com.juilcal.monitor"}


def definition(mode):
    interpreter = DIRECTORY / ".venv-2026" / "bin" / "python"
    args = [str(interpreter), "-B", "-u", str(DIRECTORY / "refresh.py"), "--mode", mode, "--notify"]
    spec = {
        "Label": LABELS[mode],
        "ProgramArguments": args,
        "ProcessType": "Background",
        "StandardOutPath": str(LOGS / f"{mode}.log"),
        "StandardErrorPath": str(LOGS / f"{mode}.error.log"),
        "Umask": 0o077,
    }
    if mode == "scheduled":
        args.append("--publish")
        # Check once per hour to recover missed runs. Python enforces the
        # New York day, minimum retry interval and at most one daily success.
        spec.update(RunAtLoad=True, StartCalendarInterval={"Minute": 15})
    else:
        spec["StartCalendarInterval"] = {"Hour": 18, "Minute": 45}
    return spec


def manage(action):
    if sys.platform != "darwin":
        raise SystemExit("LaunchAgents require macOS")
    domain = f"gui/{os.getuid()}"
    if action == "install":
        if not (DIRECTORY / ".env").is_file() or not Path(definition("scheduled")["ProgramArguments"][0]).is_file():
            raise SystemExit("Set up the private .env and .venv-2026 first")
        AGENTS.mkdir(parents=True, exist_ok=True)
        LOGS.mkdir(parents=True, exist_ok=True, mode=0o700)
    for mode, label in LABELS.items():
        path = AGENTS / f"{label}.plist"
        current = subprocess.run(["/bin/launchctl", "print", f"{domain}/{label}"],
                                 capture_output=True, text=True)
        loaded = current.returncode == 0
        if action == "status":
            print(label, "loaded" if loaded else "not loaded")
            for line in current.stdout.splitlines():
                if line.startswith(("\tstate =", "\truns =", "\tlast exit code =")):
                    print(" ", line.strip())
            continue
        if path.is_symlink() or (path.exists() and plistlib.loads(path.read_bytes()) != definition(mode)):
            raise SystemExit(f"Refusing to overwrite a different configuration at {path}")
        if action == "install":
            if not path.exists():
                with path.open("xb") as stream:
                    plistlib.dump(definition(mode), stream)
            if not loaded:
                subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True)
            print(label, "enabled")
        elif path.exists():
            if loaded:
                subprocess.run(["/bin/launchctl", "bootout", domain, str(path)], check=True)
            path.unlink()
            print(label, "disabled")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "status", "uninstall"])
    manage(parser.parse_args().action)
