"""The About page's data: project and author content, the changelog, versions.

`about.toml` (next to this file) is the owner's editable content and
`CHANGELOG.md` is the release history. Neither may break the page: a missing
or broken file falls back to built-in defaults, an unsafe link is dropped and
logged once, a malformed changelog entry is skipped. Nothing here raises.
"""

import logging
import platform
import re
import subprocess
import threading
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import vibetrack
from vibetrack import db, paths

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
ABOUT_PATH = HERE / "about.toml"
# A wheel carries the changelog inside the package; a git checkout (the
# documented install) has it at the repository root.
CHANGELOG_PATHS = (HERE / "CHANGELOG.md", HERE.parent.parent / "CHANGELOG.md")
SEEN_KEY = "about_seen_version"

# Contact kinds in display order. Each may be one string, a list of strings,
# or a list of `{ url = "...", label = "..." }` tables (several channels).
CONTACTS = ("youtube", "telegram", "github", "x", "linkedin", "website", "blog", "email")
CONTACT_LABELS = {
    "youtube": "YouTube", "telegram": "Telegram", "github": "GitHub", "x": "X",
    "linkedin": "LinkedIn", "website": "Website", "blog": "Newsletter", "email": "Email",
}
PROJECT_DEFAULTS = {
    "name": "VibeTrack",
    "tagline": "A local task board and run engine for Claude Code.",
    "description": (
        "VibeTrack keeps your Claude Code work on one board. Write tasks as prompts, "
        "and Claude Code picks them up in your repositories: when you press Run, on a "
        "schedule, or from the To do queue. Results, logs and sessions come back to the board."
    ),
    "repository": "",
    "issues": "",
    "license": "MIT",
    "producthunt": "",
    "demo_video": "",
}
AUTHOR_DEFAULTS = {"name": "", "bio": "", "support": "", "support_url": "", "sponsor": ""}
URL_FIELDS = {"repository", "issues", "producthunt", "demo_video", "support_url", "sponsor"}
REQUIRED_TEXT = ("name", "tagline", "description", "license")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
TEXT_LIMIT = 2000
LABEL_LIMIT = 60

_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        log.warning(message)


# ------------------------------------------------------------- about.toml


def safe_url(value: str) -> str | None:
    """An `https://` URL with a host and nothing that could break out of it."""
    if not value.startswith("https://") or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return value if parts.scheme == "https" and parts.hostname else None


def youtube_video_id(url: str) -> str | None:
    if not safe_url(url):
        return None
    parts = urlsplit(url)
    path = parts.path.strip("/").split("/")
    host = parts.hostname
    if host == "youtu.be" and len(path) == 1:
        video_id = path[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"} and path == ["watch"]:
        video_id = parse_qs(parts.query).get("v", [""])[0]
    elif (host in {"youtube.com", "www.youtube.com", "m.youtube.com", "www.youtube-nocookie.com"}
          and len(path) == 2 and path[0] in {"embed", "shorts", "live"}):
        video_id = path[1]
    else:
        return None
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None


def safe_mailto(value: str) -> str | None:
    address = value.removeprefix("mailto:")
    return f"mailto:{address}" if EMAIL_RE.fullmatch(address) else None


def _text(section: dict, key: str, where: str) -> str:
    value = section.get(key, "")
    if not isinstance(value, str):
        _warn_once(f"about.toml: [{where}] {key} is not a string; ignored")
        return ""
    return value.strip()[:TEXT_LIMIT]


def _clean(section: object, defaults: dict, where: str) -> dict:
    out = dict(defaults)
    if not isinstance(section, dict):
        if section is not None:
            _warn_once(f"about.toml: [{where}] is not a table; using defaults")
        return out
    for key in defaults:
        if key not in section:
            continue
        value = _text(section, key, where)
        if value and key in URL_FIELDS:
            checked = safe_url(value)
            if checked is None:
                _warn_once(f"about.toml: [{where}] {key} is not an https:// URL; ignored")
            value = checked or ""
        if value or key not in REQUIRED_TEXT:
            out[key] = value
    return out


def _contacts(section: object) -> list[dict]:
    """`[{"key", "url", "text"}]` for every filled, valid contact link."""
    if not isinstance(section, dict):
        return []
    out = []
    for key in CONTACTS:
        raw = section.get(key, "")
        entries = raw if isinstance(raw, list) else [raw]
        for entry in entries:
            label = ""
            if isinstance(entry, dict):
                label = entry.get("label", "") if isinstance(entry.get("label", ""), str) else ""
                entry = entry.get("url", "")
            if not isinstance(entry, str):
                _warn_once(f"about.toml: [author] {key} has a value that is not text; ignored")
                continue
            value = entry.strip()
            if not value:
                continue
            if key == "email":
                url = safe_mailto(value)
                if url is None:
                    _warn_once("about.toml: [author] email is not an email address; ignored")
                    continue
                text = label.strip() or url.removeprefix("mailto:")
            else:
                url = safe_url(value)
                if url is None:
                    _warn_once(f"about.toml: [author] {key} is not an https:// URL; ignored")
                    continue
                text = label.strip() or CONTACT_LABELS[key]
            out.append({"key": key, "url": url, "text": text[:LABEL_LIMIT]})
    return out


def github_avatar(contacts: list[dict]) -> str | None:
    for contact in contacts:
        if contact["key"] != "github":
            continue
        url = urlsplit(contact["url"])
        username = url.path.strip("/")
        if url.hostname == "github.com" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", username):
            return f"https://github.com/{username}.png?size=128"
    return None


def load_about(path: Path | None = None) -> dict:
    """`{"project", "author", "contacts", "links"}` with safe values only."""
    path = path or ABOUT_PATH
    raw: dict = {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _warn_once(f"about.toml not found at {path}; using defaults")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        _warn_once(f"about.toml could not be read ({exc}); using defaults")
    project = _clean(raw.get("project"), PROJECT_DEFAULTS, "project")
    author = _clean(raw.get("author"), AUTHOR_DEFAULTS, "author")
    repo = project["repository"].rstrip("/")
    links = {
        "repository": repo,
        "issues": project["issues"],
        "docs": f"{repo}#readme" if repo else "",
        "license": f"{repo}/blob/main/LICENSE" if repo else "",
        "producthunt": project["producthunt"],
    }
    return {"project": project, "author": author, "contacts": _contacts(raw.get("author")), "links": links}


# -------------------------------------------------------------- versions


def parse_version(value: str | None) -> tuple[int, int, int] | None:
    """`"0.4.0"` as `(0, 4, 0)`; a missing part is 0, a suffix is ignored."""
    match = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", value or "")
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())  # type: ignore[return-value]


def current_version() -> str:
    return vibetrack.__version__


def is_newer(a: str | None, b: str | None) -> bool:
    """True when version `a` is newer than `b`; anything is newer than nothing."""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None:
        return False
    return pb is None or pa > pb


def seen_version(conn) -> str | None:
    return db.get_meta(conn, SEEN_KEY)


def mark_seen(conn, version: str | None = None) -> None:
    db.set_meta(conn, SEEN_KEY, version or current_version())


def has_update(conn) -> bool:
    """The running version is newer than the one whose About page was opened
    (or the page was never opened): the nav shows a dot."""
    return is_newer(current_version(), seen_version(conn))


# ------------------------------------------------------------- changelog

HEAD_RE = re.compile(r"^##\s+\[?v?(\d+\.\d+\.\d+)\]?\s*(?:[-–—]\s*(\d{4}-\d{2}-\d{2}))?\s*$")
TITLE_RE = re.compile(r"^(?:_(.+)_|\*(.+)\*)$")
CODE_RE = re.compile(r"`([^`]+)`")
GROUP_ORDER = {"Added": 0, "Changed": 1, "Fixed": 2}


def segments(text: str) -> list[dict]:
    """`a \\`b\\` c` as text and code pieces, so the template can show inline
    code without marking any text safe."""
    out, pos = [], 0
    for match in CODE_RE.finditer(text):
        if match.start() > pos:
            out.append({"code": False, "text": text[pos:match.start()]})
        out.append({"code": True, "text": match.group(1)})
        pos = match.end()
    if pos < len(text):
        out.append({"code": False, "text": text[pos:]})
    return out


def parse_changelog(text: str) -> list[dict]:
    """Releases newest first: `{"version", "date", "title", "groups": [{"name",
    "items": [[segments]]}]}`. Unknown `###` headings stay as their own group;
    an entry without a valid `## [x.y.z]` heading is skipped with its lines."""
    entries: list[dict] = []
    entry = group = None
    expect_title = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if line.startswith("## "):
            match = HEAD_RE.match(line)
            entry = group = None
            if match:
                entry = {"version": match.group(1), "date": match.group(2) or "", "title": "", "groups": []}
                entries.append(entry)
                expect_title = True
            continue
        if entry is None or not stripped:
            continue
        if expect_title:
            expect_title = False
            title = TITLE_RE.match(stripped)
            if title:
                entry["title"] = (title.group(1) or title.group(2)).strip()
                continue
        if line.startswith("### "):
            name = stripped[4:].strip() or "Notes"
            group = next((g for g in entry["groups"] if g["name"] == name), None)
            if group is None:
                group = {"name": name, "items": []}
                entry["groups"].append(group)
            continue
        if stripped.startswith(("- ", "* ")) and not line.startswith((" ", "\t")):
            if group is None:
                group = {"name": "Notes", "items": []}
                entry["groups"].append(group)
            group["items"].append(stripped[2:].strip())
        elif group is not None and group["items"] and line.startswith((" ", "\t")):
            group["items"][-1] += " " + stripped  # a wrapped item
    seen: set[str] = set()
    result = []
    for e in sorted(entries, key=lambda e: parse_version(e["version"]), reverse=True):
        e["groups"] = [g for g in e["groups"] if g["items"]]
        if e["version"] in seen or not e["groups"]:
            continue
        seen.add(e["version"])
        e["groups"].sort(key=lambda g: GROUP_ORDER.get(g["name"], 99))
        for g in e["groups"]:
            g["items"] = [segments(item) for item in g["items"]]
        result.append(e)
    return result


def load_changelog(path: Path | None = None) -> list[dict]:
    candidates = (path,) if path else CHANGELOG_PATHS
    for candidate in candidates:
        try:
            return parse_changelog(candidate.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except Exception as exc:  # never break the page over a changelog
            _warn_once(f"CHANGELOG.md could not be read ({exc})")
            return []
    _warn_once("CHANGELOG.md not found")
    return []


# ------------------------------------------------------------ system info

_claude_lock = threading.Lock()
_claude_version: str | None = None


def claude_version() -> str:
    """`claude --version`, asked once per process (3 s at most)."""
    global _claude_version
    with _claude_lock:
        if _claude_version is None:
            _claude_version = _ask_claude_version()
        return _claude_version


def _ask_claude_version() -> str:
    try:
        from vibetrack.runner import find_claude

        binary = find_claude()
        if not binary:
            return "unknown"
        done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=3,
                              stdin=subprocess.DEVNULL)
        first = (done.stdout or "").strip().splitlines()
        return first[0][:80] if done.returncode == 0 and first else "unknown"
    except Exception:
        return "unknown"


def short_home(path: Path) -> str:
    text, home = str(path), str(Path.home())
    if text == home:
        return "~"
    return "~" + text[len(home):] if text.startswith(home + "/") else text


def system_info() -> str:
    """A short block for bug reports: versions and the data folder, nothing else."""
    mac = platform.mac_ver()[0] or "unknown"
    return "\n".join((
        f"VibeTrack {current_version()}",
        f"Python {platform.python_version()}",
        f"macOS {mac}",
        f"Claude Code {claude_version()}",
        f"Data folder {short_home(paths.home())}",
    ))
