"""Where VibeTrack keeps its data. Everything lives outside the repo.

The data folder holds the database, run logs, attachments and the dashboard
secret, so it is private to the user: the folder is 0700, files are 0600.
Every entry point sets `umask(0o077)` (see `cli.main`), and `secure_home()`
tightens what an older version created with looser modes.
"""

import os
from pathlib import Path

PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600


def home() -> Path:
    path = Path(os.environ.get("VIBETRACK_HOME") or Path.home() / ".vibetrack")
    path.mkdir(mode=PRIVATE_DIR, parents=True, exist_ok=True)
    return path


def user_home() -> Path:
    """The user's home directory: the root the dashboard's folder picker may
    scan and browse. A function so tests can point it at a fake home."""
    return Path.home()


def db_path() -> Path:
    return home() / "vibetrack.db"


def logs_dir() -> Path:
    path = home() / "logs"
    path.mkdir(mode=PRIVATE_DIR, exist_ok=True)
    return path


WORKTREES = "worktrees.noindex"


def worktrees_dir() -> Path:
    """Where each run's git worktree lives (`<home>/worktrees.noindex/<run id>`, see
    worktree.py). Not part of `secure_home`: it holds checkouts of the user's
    repositories, whose file modes are theirs."""
    # ".noindex": Spotlight leaves the folder alone. Every worktree is a full
    # checkout (often with its own .venv): indexing them kept mds busy.
    path = home() / WORKTREES
    path.mkdir(mode=PRIVATE_DIR, exist_ok=True)
    return path


def lock_path() -> Path:
    return home() / "daemon.lock"


def secret_path() -> Path:
    return home() / "secret"


def daemon_log_path() -> Path:
    return home() / "daemon.log"


def chmod_quietly(path: Path, mode: int) -> None:
    try:
        if path.exists() and not path.is_symlink():
            os.chmod(path, mode)
    except OSError:
        pass


def private_umask() -> None:
    """Files and folders this process creates are readable by the user only."""
    os.umask(0o077)


def open_private(path: Path, mode: str = "w"):
    """Open a file for writing that only the user can read, whatever the umask."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    fd = os.open(path, flags, PRIVATE_FILE)
    os.fchmod(fd, PRIVATE_FILE)
    if "b" in mode:
        return os.fdopen(fd, mode)
    return os.fdopen(fd, mode, encoding="utf-8")


def write_private(path: Path, data: bytes) -> None:
    with open_private(path, "wb") as handle:
        handle.write(data)


def secure_home() -> Path:
    """Make the data folder private, including what older versions created
    world- or group-readable. Best effort: a file it cannot change is left."""
    root = home()
    chmod_quietly(root, PRIVATE_DIR)
    for name in ("vibetrack.db", "vibetrack.db-wal", "vibetrack.db-shm", "secret", "connections.json", "daemon.log",
                 "daemon.log.1",
                 "daemon.lock"):
        chmod_quietly(root / name, PRIVATE_FILE)
    for folder in ("logs", "attachments"):
        top = root / folder
        if not top.is_dir() or top.is_symlink():
            continue
        chmod_quietly(top, PRIVATE_DIR)
        for dirpath, dirnames, filenames in os.walk(top):
            for name in dirnames:
                chmod_quietly(Path(dirpath) / name, PRIVATE_DIR)
            for name in filenames:
                chmod_quietly(Path(dirpath) / name, PRIVATE_FILE)
    return root


DEFAULT_PORT = 7878


def web_port() -> int:
    """The dashboard always listens on 127.0.0.1; only the port is configurable."""
    return int(os.environ.get("VIBETRACK_PORT") or DEFAULT_PORT)
