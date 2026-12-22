"""Finding repository folders for the dashboard's folder picker, and reading
a repository's remote URL.

A browser cannot hand a page the absolute path of a folder picked in a native
dialog, so the picker lives on the server. It only ever returns directory
names and paths, never file names or contents, and never leaves the user's
home directory (`paths.user_home()`).
"""

import os
import re
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from vibetrack import paths

SCAN_DEPTH = 4
SCAN_BUDGET_SEC = 1.5
SCAN_CAP = 300
CACHE_SEC = 60
# Folders the scan never descends into. The macOS-protected ones make the
# system ask the user for permission when a background process touches them;
# they can still be opened explicitly in the folder browser.
PROTECTED = frozenset({"Documents", "Desktop", "Downloads", "Pictures", "Music", "Movies"})
SKIP_AT_HOME = PROTECTED | {"Library"}
SKIP_ANYWHERE = frozenset({"node_modules"})
URL_MAX = 500


class Refused(ValueError):
    """A path the picker will not show; the message is shown as is."""


def home() -> Path:
    return paths.user_home().resolve()


def inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def is_repo(path: Path) -> bool:
    try:
        return (path / ".git").exists()
    except OSError:
        return False


# ------------------------------------------------------------------ scan


_cache: dict = {}


def clear_cache() -> None:
    _cache.clear()


def scan(
    root: Path | None = None,
    depth: int = SCAN_DEPTH,
    budget_sec: float = SCAN_BUDGET_SEC,
    cap: int = SCAN_CAP,
) -> dict:
    """Git repositories under the home directory, shallowest first.

    Returns {"repos": [paths], "cut": None | "time" | "cap"}. Symlinks are
    never followed, hidden folders and the skip lists are not entered, and a
    repository is not searched for nested ones.
    """
    root = (root or home()).resolve()
    deadline = time.monotonic() + budget_sec
    found: list[str] = []
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue:
        if time.monotonic() > deadline:
            return {"repos": found, "cut": "time"}
        folder, level = queue.popleft()
        try:
            with os.scandir(folder) as it:
                entries = list(it)
        except OSError:
            continue
        names = {entry.name for entry in entries}
        if ".git" in names and folder != root:
            found.append(str(folder))
            if len(found) >= cap:
                return {"repos": found, "cut": "cap"}
            continue
        if level >= depth:
            continue
        for entry in sorted(entries, key=lambda e: e.name.lower()):
            name = entry.name
            if name.startswith(".") or name in SKIP_ANYWHERE:
                continue
            if level == 0 and name in SKIP_AT_HOME:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            queue.append((Path(entry.path), level + 1))
    return {"repos": found, "cut": None}


def cached_scan() -> dict:
    """The scan takes up to a second and a half; filtering as you type reuses
    the last result for a minute."""
    root = home()
    hit = _cache.get(root)
    if hit and time.monotonic() - hit[0] < CACHE_SEC:
        return hit[1]
    result = scan(root)
    _cache[root] = (time.monotonic(), result)
    return result


def own_folder() -> str | None:
    """The folder VibeTrack itself was installed in, when it is a repository
    in the home folder: listed last, because a new user's project is never it."""
    top = Path(__file__).resolve().parents[2]
    return str(top) if (top / ".git").exists() else None


# ---------------------------------------------------------------- the Mac's own dialog


class NoDialog(Exception):
    """There is no folder dialog to open here (not a Mac, or it cannot be shown)."""


CHOOSE_TIMEOUT_SEC = 300
CHOOSE_SCRIPT = (
    "activate",
    'POSIX path of (choose folder with prompt "Choose a repository folder for VibeTrack" '
    "default location (path to home folder))",
)


def choose() -> str | None:
    """Ask for a folder in the Mac's own dialog (the daemon runs in the
    user's session, so it may show one). The path chosen, or None when the
    dialog was cancelled or nobody answered in time."""
    if sys.platform != "darwin":
        raise NoDialog
    command = ["/usr/bin/osascript"]
    for line in CHOOSE_SCRIPT:
        command += ["-e", line]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=CHOOSE_TIMEOUT_SEC, check=False)
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        raise NoDialog from None
    if done.returncode != 0:
        if "-128" in done.stderr:  # the user pressed Cancel
            return None
        raise NoDialog
    path = done.stdout.strip()
    if not path:
        return None
    return path.rstrip("/") or "/"


# ---------------------------------------------------------------- browse


def resolve_inside_home(raw: str | None) -> Path:
    """The requested folder, resolved; refuses anything outside home."""
    root = home()
    text = (raw or "").strip()
    if not text:
        return root
    if text == "~" or text.startswith("~/"):
        text = text[2:]  # `~` is the picker's home, which tests replace
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):  # ValueError: a NUL in the path
        raise Refused("this folder does not exist") from None
    if not inside(resolved, root):
        raise Refused("only folders inside your home directory can be browsed")
    if not resolved.is_dir():
        raise Refused("not a folder")
    return resolved


def browse(raw: str | None) -> dict:
    """Sub-folders of one folder inside home.

    Returns {"path", "crumbs": [(name, path)], "dirs": [{"name", "path",
    "repo"}], "is_repo", "error"}. Files are never listed. A symlinked folder is
    listed only when it points somewhere inside home.
    """
    root = home()
    folder = resolve_inside_home(raw)
    crumbs = [("~", str(root))]
    for part in folder.relative_to(root).parts:
        crumbs.append((part, str(Path(crumbs[-1][1]) / part)))
    result = {"path": str(folder), "crumbs": crumbs, "dirs": [], "is_repo": is_repo(folder), "error": None}
    try:
        with os.scandir(folder) as it:
            entries = list(it)
    except PermissionError:
        result["error"] = (
            "macOS did not allow reading this folder. Grant access in System Settings, "
            "Privacy & Security, or type the path by hand."
        )
        return result
    except OSError as exc:
        result["error"] = f"cannot read this folder ({exc.strerror or 'error'})"
        return result
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_symlink():
                target = Path(entry.path).resolve()
                if not (inside(target, root) and target.is_dir()):
                    continue
            elif not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        path = Path(entry.path)
        result["dirs"].append({"name": entry.name, "path": str(path), "repo": is_repo(path)})
    result["dirs"].sort(key=lambda d: d["name"].lower())
    return result


# ------------------------------------------------------------ remote URL


def git_dir(repo: Path) -> Path | None:
    dot_git = repo / ".git"
    try:
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            # A worktree or submodule: ".git" is a file "gitdir: <path>".
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                target = Path(text[len("gitdir:"):].strip())
                target = target if target.is_absolute() else repo / target
                common = target / "commondir"
                if common.is_file():
                    shared = Path(common.read_text(encoding="utf-8", errors="replace").strip())
                    target = shared if shared.is_absolute() else target / shared
                return target
    except OSError:
        return None
    return None


SECTION_RE = re.compile(r'^\s*\[\s*remote\s+"origin"\s*\]\s*$')
ANY_SECTION_RE = re.compile(r"^\s*\[")
URL_RE = re.compile(r"^\s*url\s*=\s*(.*?)\s*$", re.IGNORECASE)


def origin_url(repo_path: str | Path) -> str | None:
    """`origin`'s URL from the repository's config file, credentials removed.
    The file is parsed; git is never executed."""
    gdir = git_dir(Path(repo_path))
    if gdir is None:
        return None
    try:
        text = (gdir / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    for line in text.splitlines():
        if ANY_SECTION_RE.match(line):
            in_origin = bool(SECTION_RE.match(line))
            continue
        if in_origin:
            match = URL_RE.match(line)
            if match:
                value = match.group(1)
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                return clean_url(value)
    return None


def clean_url(url: str | None) -> str | None:
    """Drops anything that can carry a secret: the user and password part of
    `scheme://user:token@host/...`, the query and the fragment. scp-like
    `git@host:owner/repo.git` is kept: `git` is a user name, not a secret."""
    url = (url or "").strip()
    if not url or len(url) > URL_MAX or not url.isprintable() or " " in url:
        return None
    if "://" in url:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            return None
        if not host:
            return None
        netloc = host if port is None else f"{host}:{port}"
        if ":" in host:  # IPv6 literal
            netloc = f"[{host}]" + ("" if port is None else f":{port}")
        return urlunsplit((parts.scheme.lower(), netloc, parts.path, "", ""))
    match = SCP_RE.match(url)
    if match:
        user = match.group("user")
        if user and user != "git":
            # Anything but the conventional `git` user may be a token.
            return f"{match.group('host')}:{match.group('path')}"
        return url
    return None


SCP_RE = re.compile(r"^(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>[^/].*)$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
WEB_PATH_RE = re.compile(r"^[A-Za-z0-9._~/-]+$")


def web_url(url: str | None) -> str | None:
    """An https:// link for a remote URL, or None when it cannot be made one
    (local paths, unusual schemes). `git@github.com:u/r.git` becomes
    `https://github.com/u/r`."""
    url = clean_url(url)
    if not url:
        return None
    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme not in ("https", "ssh", "git", "git+ssh"):
            return None
        host, path = parts.hostname or "", parts.path
    else:
        match = SCP_RE.match(url)
        if not match:
            return None
        host, path = match.group("host"), "/" + match.group("path")
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not HOST_RE.match(host) or "." not in host or not path.strip("/") or not WEB_PATH_RE.match(path):
        return None
    if ".." in path.split("/"):
        return None
    return f"https://{host.lower()}{path}"
