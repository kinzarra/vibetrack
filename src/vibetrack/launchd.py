"""Keeps the daemon alive with a per-user macOS LaunchAgent.

A LaunchAgent (not a system LaunchDaemon) runs inside the user's login
session, which is what gives `claude` access to its credentials in the
login keychain."""

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from xml.parsers.expat import ExpatError

from vibetrack import paths, runner, settings

DEFAULT_LABEL = "dev.vibetrack.daemon"
BOOTSTRAP_ATTEMPTS = 4


def label() -> str:
    return os.environ.get("VIBETRACK_LABEL") or DEFAULT_LABEL


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label()}.plist"


def domain() -> str:
    return f"gui/{os.getuid()}"


def build_plist() -> dict:
    # launchd gives jobs a bare PATH, so the directory that holds `claude`
    # (and usually `git`, `node`, `gh`) is spelled out.
    path_dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    claude = runner.find_claude()
    if claude:
        path_dirs.insert(0, str(Path(claude).parent))
    env = {"PATH": ":".join(dict.fromkeys(path_dirs))}
    if os.environ.get("VIBETRACK_HOME"):
        env["VIBETRACK_HOME"] = str(paths.home())
    if os.environ.get("VIBETRACK_PORT"):
        env["VIBETRACK_PORT"] = str(paths.web_port())
    if claude:
        env["VIBETRACK_CLAUDE_BIN"] = claude
    # Retention is best set in settings.json (`vibetrack config`), which the
    # daemon reads itself; a value exported in the shell that runs
    # `vibetrack install` is carried over too, or it would be lost.
    for key, setting in settings.SETTINGS.items():
        if settings.parse(key, os.environ.get(setting.env) or "") is not None:
            env[setting.env] = os.environ[setting.env].strip()
    return {
        "Label": label(),
        "ProgramArguments": [sys.executable, "-m", "vibetrack", "daemon"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "EnvironmentVariables": env,
        # The daemon's files (database, logs, daemon.log) are the user's only.
        "Umask": 0o077,
        "WorkingDirectory": str(paths.home()),
        "StandardOutPath": str(paths.home() / "daemon.log"),
        "StandardErrorPath": str(paths.home() / "daemon.log"),
    }


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def is_loaded() -> bool:
    return launchctl("print", f"{domain()}/{label()}").returncode == 0


class InstallError(RuntimeError):
    pass


def wait_unloaded(timeout_sec: float = 30) -> bool:
    """`bootout` returns before the job is gone: the daemon first stops its
    runs. Bootstrapping again too early fails with "5: Input/output error"."""
    deadline = time.monotonic() + timeout_sec
    while is_loaded():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)
    return True


def bootout() -> bool:
    if not is_loaded():
        return False
    launchctl("bootout", f"{domain()}/{label()}")
    if not wait_unloaded():
        raise InstallError("the running daemon did not stop within 30s; try again in a minute")
    return True


def plist_differs() -> bool:
    """The plist on disk is missing, unreadable or not what `install` would write."""
    try:
        current = plistlib.loads(plist_path().read_bytes())
    except (OSError, ValueError, ExpatError):
        return True
    return current != build_plist()


def kickstart() -> None:
    """Restart the loaded job (SIGTERM, then start): the code is reread, the
    plist is not (that takes `install`)."""
    result = launchctl("kickstart", "-k", f"{domain()}/{label()}")
    if result.returncode != 0:
        raise InstallError(f"launchctl kickstart failed: {result.stderr.strip()}")


def install() -> Path:
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    bootout()
    with open(path, "wb") as handle:
        plistlib.dump(build_plist(), handle)
    for attempt in range(BOOTSTRAP_ATTEMPTS):
        result = launchctl("bootstrap", domain(), str(path))
        if result.returncode == 0 or is_loaded():
            return path
        time.sleep(1 + attempt)
    raise InstallError(f"launchctl bootstrap failed: {result.stderr.strip()}")


def uninstall() -> bool:
    was_loaded = bootout()
    plist_path().unlink(missing_ok=True)
    return was_loaded
