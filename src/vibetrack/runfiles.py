"""The files of a run, read for the dashboard: an agent's report names files
(`docs/brief.md`), and the user opens them in the browser instead of an editor.

A file is read from the run's worktree while it is there (so what the agent
has not committed shows too), then from the user's own working copy (an agent
often leaves renders and other ignored media there), else from the run's
branch, else from the commit the user's repository stands on (the branch is
gone once its changes landed). Nothing is ever written, and nothing outside
the repository is read: a path is checked against the list of files git
itself gives, and a file git ignores is opened only when it is media.
"""

import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from vibetrack import reports, runchanges, store, worktree

# The largest file shown as text, and the largest one sent to the browser.
TEXT_LIMIT = 1_000_000
BLOB_LIMIT = 64_000_000
LIST_LIMIT = 8_000_000  # bytes of file names read from git
LIST_TTL_SEC = 30
READ_TIMEOUT = 30

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
VIDEO_TYPES = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".m4v": "video/mp4"}
AUDIO_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg"}
DOCUMENT_TYPES = {".pdf": "application/pdf"}  # shown by the browser's own viewer
MEDIA_TYPES = {**IMAGE_TYPES, **VIDEO_TYPES, **AUDIO_TYPES, **DOCUMENT_TYPES}
SHOWN_KINDS = ("image", "video", "audio", "pdf")
MARKDOWN = (".md", ".markdown")

_lists: dict[tuple, tuple[float, frozenset]] = {}


class NotThere(Exception):
    """The file cannot be shown; the text says why, for the page."""


@dataclass(frozen=True)
class Source:
    """Where the files of a run are read from: its worktree `root` when it is
    still there, and the git `ref` in the repository `top`."""
    top: Path
    ref: str
    root: Path | None
    label: str  # for the page: which copy the user is looking at
    reports: Path | None = None  # the project's reports folder, shown as `@reports/...` (reports.py)
    # When the run worked (epoch seconds, from and to): an ignored file
    # written then is the run's own output and may be shown (`_written`).
    window: tuple[float, float] | None = None


@dataclass(frozen=True)
class Found:
    path: str
    kind: str  # markdown, text, image, video, audio, pdf, binary, folder
    size: int
    text: str = ""
    cut: bool = False  # the text is longer than TEXT_LIMIT and shown in part
    label: str = ""
    entries: tuple = ()  # of a folder: (name, path, is a folder), folders first

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name if self.path else "Files"


NAME_MAX = 255  # bytes in one name, the file system's limit: asking for a longer one is an error


def clean(path: str) -> str | None:
    """`path` as a relative path inside the repository, or None when it is
    not one (absolute, climbing out, or something git would read as an option)."""
    path = (path or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or "\0" in path or path.startswith(("/", "-", "~")) or len(path) > 1000:
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") or len(part.encode()) > NAME_MAX for part in parts) or parts[0] == ".git":
        return None
    return path


def kind_of(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in MARKDOWN:
        return "markdown"
    for kind, types in (("image", IMAGE_TYPES), ("video", VIDEO_TYPES), ("audio", AUDIO_TYPES),
                        ("pdf", DOCUMENT_TYPES)):
        if suffix in types:
            return kind
    return "text"


def media_type(path: str) -> str | None:
    return MEDIA_TYPES.get(PurePosixPath(path).suffix.lower())


def source(conn, run) -> Source:
    """Raises NotThere when the run has no repository to read from."""
    task = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
    kept = reports.folder(conn, task["project_id"], make=False) if task is not None else None
    started = run["started_at"] if "started_at" in run.keys() else None
    window = (float(started), float(run["finished_at"] or time.time()) + WRITTEN_GRACE) if started else None
    return replace(_source(conn, run), reports=kept if kept is not None and kept.is_dir() else None, window=window)


def _source(conn, run) -> Source:
    try:
        top = runchanges.repo_top(conn, run["task_id"])
    except store.Invalid as exc:
        raise NotThere(str(exc)) from None
    root = Path(run["worktree"]) if run["worktree"] else None
    try:
        if root is not None and root.is_dir() and worktree.is_worktree_of(root, top):
            return Source(top, "HEAD", root, "the run's working folder")
        branch = run["branch"] or ""
        if branch and worktree.branch_exists(top, branch):
            return Source(top, branch, None, f"branch {branch}")
    except worktree.WorktreeError as exc:
        raise NotThere(str(exc)) from None
    return Source(top, "HEAD", None, "your repository")


def _names(folder, *args: str) -> list[str]:
    raw, _ = worktree._capped_git(folder, *args, limit=LIST_LIMIT, timeout=READ_TIMEOUT)
    return [name for name in raw.split("\0") if name]


def listing(src: Source) -> frozenset[str]:
    """Every file the source holds: what git tracks at the ref and, in a
    worktree, new files that are not ignored. Remembered for a few seconds."""
    key = (str(src.top), src.ref, str(src.root))
    seen = _lists.get(key)
    if seen is not None and time.monotonic() - seen[0] < LIST_TTL_SEC:
        return seen[1]
    try:
        if src.root is not None:
            names = _names(src.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        else:
            names = _names(src.top, "ls-tree", "-r", "-z", "--name-only", src.ref)
    except worktree.WorktreeError:
        names = []
    files = frozenset(names)
    if len(_lists) > 64:
        _lists.clear()
    _lists[key] = (time.monotonic(), files)
    return files


def folder_of(files: frozenset[str], path: str) -> str | None:
    """The folder a mention like `studio/briefs/show` names: the path itself
    when files lie under it, or the only folder whose path ends with it."""
    if any(name.startswith(path + "/") for name in files):
        return path
    inside = "/" + path + "/"
    found = {name[:name.index(inside) + len(inside) - 1] for name in files if inside in name}
    return found.pop() if len(found) == 1 else None


def match(files: frozenset[str], text: str) -> str | None:
    """The file a mention like `docs/brief.md`, `brief.md:12` or `./a/b.py`
    names: the path itself, or the only file whose path ends with it. A
    mention with a slash may name a folder (`studio/briefs/show/`)."""
    text = text.strip().strip("\"'")
    if "/" in text.strip("/") or text.endswith("/"):
        folder = clean(text.rstrip("/"))
        if folder and " " not in folder and folder not in files:
            found = folder_of(files, folder)
            if found:
                return found
    head, _, tail = text.rpartition(":")
    if head and tail.replace("-", "").isdecimal():
        text = head  # a line number, or a range of them
    path = clean(text)
    if path is None or " " in path:
        return None
    if path in files:
        return path
    if "." not in PurePosixPath(path).name:
        return None  # a bare word or a folder: too loose to guess from
    ending = "/" + path
    found = [name for name in files if name.endswith(ending)]
    return found[0] if len(found) == 1 else None


def disk_listing(root: Path) -> frozenset[str]:
    """The files of a working copy that git tracks or would add (not the
    ignored ones). Remembered for a few seconds."""
    key = ("disk", str(root))
    seen = _lists.get(key)
    if seen is not None and time.monotonic() - seen[0] < LIST_TTL_SEC:
        return seen[1]
    try:
        files = frozenset(_names(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    except worktree.WorktreeError:
        files = frozenset()
    _lists[key] = (time.monotonic(), files)
    return files


def roots(src: Source) -> list[tuple[Path, str]]:
    """The folders on disk a file may be read from, the run's own first."""
    found = [(src.root, "the run's working folder")] if src.root is not None else []
    return found + [(src.top, "your repository")]


def _inside(root: Path, path: str) -> Path | None:
    """`path` under `root`, or None if a link leads it out of there."""
    base = root.resolve()
    target = (base / path).resolve()
    return target if target.is_relative_to(base) else None


REPORTS_LABEL = "the project's reports"


def is_report(path: str) -> bool:
    return path == reports.VIRTUAL or path.startswith(reports.VIRTUAL + "/")


def _report(src: Source, path: str) -> Path | None:
    """The file or folder of the reports folder that `@reports/...` names.
    Hidden files stay closed, and a link may not lead out of the folder."""
    if src.reports is None or not is_report(path):
        return None
    rest = path[len(reports.VIRTUAL) + 1:]
    if any(part.startswith(".") for part in rest.split("/") if part):
        return None
    return _inside(src.reports, rest) if rest else src.reports.resolve()


def in_reports(src: Source, text: str) -> str | None:
    """A mention that names a file of the reports folder, by its full path
    (the way a run is asked to name it) or by its path inside the folder."""
    text = text.strip().strip("\"'").rstrip("/")
    if src.reports is None or not text:
        return None
    full = False
    home = str(Path.home())
    for base in {str(src.reports), str(src.reports.resolve())}:
        for prefix in (base, "~" + base[len(home):] if base.startswith(home + "/") else base):
            if text == prefix or text.startswith(prefix + "/"):
                text, full = text[len(prefix):].lstrip("/"), True
                break
        if full:
            break
    head, _, tail = text.rpartition(":")
    if head and tail.replace("-", "").isdecimal():
        text = head
    path = clean(text) if text else ""
    if path is None or " " in path:
        return None
    candidate = f"{reports.VIRTUAL}/{path}" if path else reports.VIRTUAL
    place = _report(src, candidate)
    if place is None:
        return None
    return candidate if place.is_file() or (full and place.is_dir()) else None


def is_folder(src: Source, path: str) -> bool:
    if is_report(path):
        return (place := _report(src, path)) is not None and place.is_dir()
    # the cheap look first: most candidates are not there, and `resolve` walks every part of the path
    return any((root / path).is_dir() and (place := _inside(root, path)) is not None and place.is_dir()
               for root, _ in roots(src))


SKIPPED_FOLDERS = ("node_modules", "__pycache__")
CONTEXT_DEPTH = 24


def on_disk(src: Source, text: str, contexts: list[str]) -> str | None:
    """The file or folder on disk a mention names, read the way a person
    reads a report: `full.png` after `characters/grok/art/` is the file in
    that folder, and `sketches/show/stage.png` after `cartoon/` lies under
    `cartoon`. `contexts` are the folders named so far, the latest first."""
    text = text.strip().strip("\"'")
    folder_part, slash, last = text.rpartition("/")
    if slash and any(mark in last for mark in "{*"):
        text = folder_part + "/"  # `voice/lines/take-{2..11}.mp3` names many files: their folder
    wants_folder = "/" in text.strip("/") or text.endswith("/")
    text = text.rstrip("/")
    head, _, tail = text.rpartition(":")
    if head and tail.replace("-", "").isdecimal():
        text = head
    path = clean(text)
    if path is None or " " in path:
        return None
    is_file_name = "." in PurePosixPath(path).name
    if not is_file_name and not wants_folder:
        return None
    bases, seen = [""], {""}
    for context in contexts:
        parts = context.split("/")
        for depth in range(len(parts), 0, -1):
            base = "/".join(parts[:depth])
            if base not in seen and len(bases) < CONTEXT_DEPTH:
                seen.add(base)
                bases.append(base)
    for base in bases:
        candidate = f"{base}/{path}" if base else path
        if is_file_name and _local(src, candidate) is not None:
            return candidate
        if wants_folder and is_folder(src, candidate):
            return candidate
    return None


def href(run_id: int, path: str) -> str:
    return f"/runs/{run_id}/files/{quote(path)}"


def linker(conn, task_id: int):
    """For the Markdown renderer: turns the text of a code span into the
    address of the file it names, or None. Git is asked only when the first
    span that looks like a file comes by."""
    state: dict = {}
    contexts: list[str] = []  # folders named so far in this text, the latest first

    def link(text: str) -> str | None:
        if "." not in text and "/" not in text:
            return None
        if "files" not in state:
            state["files"], state["run"], state["src"] = frozenset(), None, None
            run = runchanges.latest_run(conn, task_id)
            # A task that only wrote a report has no branch to read; its report is still linked.
            state["plain"] = run is None
            if run is None:
                run = conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                                   (task_id,)).fetchone()
            if run is not None:
                try:
                    state["src"] = source(conn, run)
                    state["files"] = frozenset() if state["plain"] else listing(state["src"])
                    state["run"] = run["id"]
                except NotThere:
                    pass
        if state["run"] is None:
            return None
        src, files = state["src"], state["files"]
        try:
            if state["plain"]:
                path = in_reports(src, text)
            else:
                path = match(files, text) or on_disk(src, text, contexts) or in_reports(src, text)
            if not path:
                return None
            is_file = path in files or _local(src, path) is not None
        except OSError:
            return None
        folder_named = path if not is_file else str(PurePosixPath(path).parent)
        if folder_named not in ("", "."):
            if folder_named in contexts:
                contexts.remove(folder_named)
            contexts.insert(0, folder_named)
        return href(state["run"], path)

    return link


WRITTEN_GRACE = 60  # seconds after a run's end that still count as its writing
# Names of ignored files that stay closed even when the run wrote them.
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".kdbx")
SECRET_WORDS = ("secret", "credential", "password", "passwd", "token", "id_rsa", "id_ed25519", "private")


def looks_secret(path: str) -> bool:
    parts = PurePosixPath(path.lower()).parts
    name = parts[-1] if parts else ""
    return (any(part.startswith(".") for part in parts) or name.endswith(SECRET_SUFFIXES)
            or any(word in name for word in SECRET_WORDS))


def _written(src: Source, target: Path, path: str) -> bool:
    """An ignored file the run itself wrote (its modification time falls in the
    run's window): a brief or a text the agent put into an ignored folder on
    purpose. A name that looks like a secret or a hidden file stays closed."""
    if src.window is None or looks_secret(path):
        return False
    try:
        moment = target.stat().st_mtime
    except OSError:
        return False
    return src.window[0] <= moment <= src.window[1]


def _where(src: Source, path: str) -> tuple[Path, str] | None:
    """The file on disk and which copy it is, the run's worktree first, then
    the user's working copy. It must be a plain file inside that folder. An
    ignored file is shown only when it is media (a rendered video is ignored
    on purpose; a secrets file is too, and stays closed) or when the run wrote
    it (`_written`)."""
    if is_report(path):
        place = _report(src, path)
        return (place, REPORTS_LABEL) if place is not None and place.is_file() else None
    for root, label in roots(src):
        if root is not src.root and path in listing(src):
            continue  # the run's own version of the file is the one to show, not the user's copy of it
        if not (root / path).is_file():
            continue  # most candidates are not there: `resolve` below walks every part of the path
        target = _inside(root, path)
        if target is None or not target.is_file():
            continue
        # a link opens what it points at, so that file has to be one that may be shown too
        real = target.relative_to(root.resolve()).as_posix()
        if all(media_type(name) or name in disk_listing(root) or _written(src, target, name) for name in {path, real}):
            return target, label
    return None


def _local(src: Source, path: str) -> Path | None:
    found = _where(src, path)
    return found[0] if found else None


def _blob(src: Source, path: str) -> bytes:
    """The file's content. Its size is asked first: git would hand over a huge one whole, into memory."""
    if _blob_size(src, path) > BLOB_LIMIT:
        raise NotThere("The file is too large to read from git.")
    return _cat(src, path, "blob")


def _blob_size(src: Source, path: str) -> int:
    return int(_cat(src, path, "-s"))


def _cat(src: Source, path: str, what: str) -> bytes:
    if path not in listing(src):
        raise NotThere(f"{path} is not in {src.label}.")
    binary = shutil.which("git")
    if binary is None:
        raise NotThere("git not found in PATH")
    try:
        done = subprocess.run([binary, "-C", str(src.top), "cat-file", what, f"{src.ref}:{path}"],
                              capture_output=True, timeout=READ_TIMEOUT, env=worktree.git_env(),
                              stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        raise NotThere(f"{path} could not be read from git.") from None
    if done.returncode != 0:
        raise NotThere(f"{path} is not in {src.label}.")
    return done.stdout


def locate(conn, run, path: str) -> tuple[Source, str, Path | None]:
    """The source, the checked path and the file on disk (None: read from git)."""
    checked = clean(path)
    if checked is None:
        raise NotThere("This is not a path inside the repository.")
    src = source(conn, run)
    return src, checked, _local(src, checked)


def folder(src: Source, path: str) -> Found | None:
    """What lies in the folder `path` ("" is the top of the repository), or
    None when there is no such folder. In a worktree the media files git
    ignores are listed too (a render), like `_local` opens them."""
    prefix = path + "/" if path else ""
    names: dict[str, bool] = {}
    if is_report(path):
        place = _report(src, path)
        if place is None or not place.is_dir():
            return None
        try:
            names = {item.name: item.is_dir() for item in place.iterdir() if not item.name.startswith(".")}
        except OSError:
            names = {}
        order = sorted(names.items(), key=lambda pair: (not pair[1], pair[0].lower()))
        return Found(path, "folder", len(order), label=REPORTS_LABEL,
                     entries=tuple((name, prefix + name, is_dir) for name, is_dir in order))
    if not path and src.reports is not None and any(src.reports.iterdir()):
        names[reports.VIRTUAL] = True
    for name in listing(src):
        if name.startswith(prefix):
            head, slash, _ = name[len(prefix):].partition("/")
            names[head] = names.get(head, False) or bool(slash)
    for root, _ in roots(src):
        for name in disk_listing(root):
            if name.startswith(prefix):
                head, slash, _ = name[len(prefix):].partition("/")
                names[head] = names.get(head, False) or bool(slash)
        place = _inside(root, path) if path else root.resolve()
        if place is None or not place.is_dir():
            continue
        try:
            for item in place.iterdir():
                if item.name in names or item.name.startswith(".") or item.name in SKIPPED_FOLDERS:
                    continue
                if item.is_dir():
                    names[item.name] = True
                elif media_type(item.name) and item.is_file():
                    names[item.name] = False
        except OSError:
            pass
    if not names:
        return None
    order = sorted(names.items(), key=lambda pair: (not pair[1], pair[0].lower()))
    entries = tuple((name, prefix + name, is_dir) for name, is_dir in order)
    return Found(path, "folder", len(entries), label=src.label, entries=entries)


def raw(conn, run, path: str) -> tuple[Path | None, bytes, str]:
    """A media file for the browser: (the file on disk or None, its bytes when
    it comes from git, its media type). Only images, video, sound and PDF: any
    other file is shown as escaped text on a page, or downloaded (`download`),
    never opened by the browser as it is."""
    src, checked, local = locate(conn, run, path)
    mime = media_type(checked)
    if mime is None:
        raise NotThere("Only images, video, sound and PDF are sent as files.")
    if local is not None:
        return local, b"", mime
    return None, _blob(src, checked), mime


def download(conn, run, path: str) -> tuple[Path | None, bytes, str]:
    """Any file the page can show, for saving: (the file on disk or None, its
    bytes when it comes from git, its name). A folder is not a file."""
    src, checked, local = locate(conn, run, path)
    if local is not None:
        return local, b"", local.name
    if checked not in listing(src):
        raise NotThere(f"{checked} is not a file in {src.label}.")
    return None, _blob(src, checked), PurePosixPath(checked).name


def read(conn, run, path: str) -> Found:
    path = (path or "").strip().rstrip("/")
    if not path:
        found = folder(source(conn, run), "")
        if found is None:
            raise NotThere("There are no files to show.")
        return found
    src, checked, local = locate(conn, run, path)
    if local is None and checked not in listing(src):
        found = folder(src, checked)
        if found is not None:
            return found
    kind = kind_of(checked)
    where = _where(src, checked)
    label = where[1] if where else src.label
    if kind in SHOWN_KINDS:
        if local is not None:
            return Found(checked, kind, local.stat().st_size, label=label)
        return Found(checked, kind, _blob_size(src, checked), label=src.label)
    if local is not None:
        size = local.stat().st_size
        with local.open("rb") as handle:
            data = handle.read(TEXT_LIMIT + 1)
    else:
        data = _blob(src, checked)
        size = len(data)
    if b"\0" in data[:8000]:
        return Found(checked, "binary", size, label=label)
    cut = len(data) > TEXT_LIMIT
    text = data[:TEXT_LIMIT].decode("utf-8", errors="replace")
    return Found(checked, kind, size, text=text, cut=cut, label=label)
