"""Keep the owner's data out of git.

A task may come with the owner's files (a sales export, a price list, a
table of article numbers). The agent reads them to do the work, but the
work that goes to the repository must not carry them: not the file itself,
not another data file, and not the real values copied into a test fixture
or a document. Before VibeTrack pushes a run's branch (delivery.py) it looks
at what the branch adds over its base and stops the push when it finds

- a file whose bytes are those of one of the task's attachments;
- a new data file (a spreadsheet, a CSV, a database dump, an archive);
- an added line that holds a value taken from the task's attachments: an
  identifier such as an article number, a card code or a document number
  (`values`: a token of at least `MIN_TOKEN` characters with a digit in it,
  not a plain decimal number and not a date).

The check only reads git and the attachment files. An attachment that cannot
be read is skipped; a branch whose diff git cannot give (a timeout, a broken
repository) raises `Unreadable`, so the push or the merge waits instead of
going ahead unchecked.
"""

import csv
import io
import re
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree

from vibetrack import attachments, worktree

# Files that hold data rather than code. Matched on the lowered suffix.
DATA_SUFFIXES = (
    ".xlsx", ".xlsm", ".xls", ".ods", ".numbers", ".csv", ".tsv", ".parquet", ".feather", ".arrow",
    ".sqlite", ".sqlite3", ".db", ".dump", ".bak", ".mdb", ".accdb", ".dbf", ".sav", ".dta",
    ".zip", ".7z", ".rar", ".gz", ".tgz",
)
SPREADSHEETS = (".xlsx", ".xlsm")
TEXT_DATA = (".csv", ".tsv", ".txt", ".json", ".xml")

HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MIN_TOKEN = 6
MAX_VALUES = 200_000  # distinct values read from one task's attachments
MAX_READ = 20 * 1024 * 1024  # bytes of one attachment (or one part of a spreadsheet) read for values
MAX_FINDINGS = 12

TOKEN = re.compile(r"[\w][\w\-/.]*[\w]", re.UNICODE)
DECIMAL = re.compile(r"[-+]?\d+[.,]\d+")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}(T[\d:.]+)?|\d{1,2}[./]\d{1,2}[./]\d{2,4}")


def tokens(text: str) -> set[str]:
    """The identifier-like values of a piece of text (see the module notes)."""
    found = set()
    for match in TOKEN.finditer(text):
        word = match.group(0).strip("-/.")
        if len(word) < MIN_TOKEN or not any(ch.isdigit() for ch in word):
            continue
        if DECIMAL.fullmatch(word) or DATE.fullmatch(word):
            continue
        found.add(word.casefold())
    return found


def _sheet_text(path: Path) -> str:
    """The cell values of an .xlsx: shared strings, inline strings, numbers."""
    parts = []
    with zipfile.ZipFile(path) as book:
        for info in book.infolist():
            name = info.filename
            if not (name == "xl/sharedStrings.xml" or name.startswith("xl/worksheets/")) or not name.endswith(".xml"):
                continue
            if info.file_size > MAX_READ:
                continue
            root = ElementTree.fromstring(book.read(info))
            for node in root.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag in ("t", "v") and node.text:
                    parts.append(node.text)
    return "\n".join(parts)


def attachment_values(paths: list[Path]) -> set[str]:
    """Identifier-like values in the given attachments (spreadsheets and text
    data; images and other binaries give none)."""
    values: set[str] = set()
    for path in paths:
        suffix = path.suffix.lower()
        try:
            if suffix in SPREADSHEETS or zipfile.is_zipfile(path) and _looks_like_xlsx(path):
                text = _sheet_text(path)
            elif suffix in TEXT_DATA or _is_text(path):
                text = _head(path, MAX_READ).decode("utf-8", errors="replace")
                if suffix in (".csv", ".tsv"):
                    text = "\n".join(" ".join(row) for row in csv.reader(io.StringIO(text)))
            else:
                continue
        except (OSError, zipfile.BadZipFile, zlib.error, EOFError, ElementTree.ParseError, csv.Error, ValueError,
                LookupError, RuntimeError):  # damaged, encrypted, or packed in a way Python cannot read
            continue
        values |= tokens(text)
        if len(values) >= MAX_VALUES:
            break
    return values


def _head(path: Path, size: int) -> bytes:
    """The first `size` bytes, without reading the rest (an attachment can be a video of gigabytes)."""
    with path.open("rb") as handle:
        return handle.read(size)


def _looks_like_xlsx(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as book:
            return "xl/workbook.xml" in book.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def _is_text(path: Path) -> bool:
    try:
        head = _head(path, 4096)
    except OSError:
        return False
    if not head or b"\0" in head or attachments.sniff_image(head):
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class Unreadable(Exception):
    """git could not say what the branch adds, so the branch was not checked."""


def _git(top, *args: str, check: bool = False):
    try:
        # paths as they are (`core.quotePath=false`): a quoted `"b/\320..."` is not a path the scan can read;
        # line ends too (`exact`): a lone CR read as a new line would put the count of a hunk's lines out
        return worktree.run_git(top, "-c", "core.quotePath=false", *args, check=check, exact=True)
    except worktree.WorktreeError:
        return None


def _diff(top, *args: str) -> str:
    done = _git(top, *args)
    if done is None or done.returncode != 0:
        detail = ((done.stderr or "").strip()[:200] if done is not None else "") or "git did not answer in time"
        raise Unreadable(f"git diff of the branch failed: {detail}")
    return done.stdout


def added_files(top, base: str, head: str) -> list[str]:
    """Files the branch adds or changes over `base` (paths in the repository)."""
    out = _diff(top, "diff", "--name-only", "--diff-filter=ACMR", "-z", f"{base}...{head}")
    return [name for name in out.split("\0") if name]


def added_lines(top, base: str, head: str) -> list[tuple[str, int, str]]:
    """(path, line number, text) of every line the branch adds over `base`."""
    text = _diff(top, "diff", "--no-color", "--no-ext-diff", "--no-prefix", "-U0", "--diff-filter=ACMR",
                 f"{base}...{head}")
    # A hunk's lines are counted from its `@@ -a,b +c,d @@` header, so an added
    # line that itself starts with `++ ` (shown as `+++ ...`) is never taken
    # for the header of the next file.
    out, path, line, old_left, new_left = [], None, 0, 0, 0
    for raw in text.split("\n"):  # not splitlines: a form feed or a lone CR inside a line is still that line
        if old_left > 0 or new_left > 0:
            if raw.startswith("+"):
                if path is not None:
                    out.append((path, line, raw[1:].removesuffix("\r")))
                line += 1
                new_left -= 1
            elif raw.startswith("-"):
                old_left -= 1
            elif not raw.startswith("\\"):  # "\ No newline at end of file"
                old_left, new_left = old_left - 1, new_left - 1
        elif raw.startswith("diff --git "):
            path = None
        elif raw.startswith("+++ "):
            path = raw[4:].rstrip("\t") if raw != "+++ /dev/null" else None
        elif raw.startswith("@@"):
            match = HUNK.match(raw)
            if match:
                old_left = int(match.group(1)) if match.group(1) is not None else 1
                line = int(match.group(2))
                new_left = int(match.group(3)) if match.group(3) is not None else 1
    return out


def _blob_id(top, ref: str) -> str | None:
    done = _git(top, "rev-parse", "--verify", "--quiet", ref)
    return done.stdout.strip() or None if done is not None and done.returncode == 0 else None


def _file_blob_id(top, path: Path) -> str | None:
    """The git object id the file would have (`git hash-object`), to compare with what the branch holds."""
    done = _git(top, "hash-object", "--no-filters", "--", str(path))
    return done.stdout.strip() or None if done is not None and done.returncode == 0 else None


def scan(top, base: str, head: str, attachment_rows: list) -> list[str]:
    """What the branch `head` adds over `base` that is the owner's data, one
    line each (empty when nothing is). `attachment_rows` are the rows of the
    task's attachments (attachments.live_rows)."""
    findings: list[str] = []
    files = added_files(top, base, head)
    paths = [attachments.file_path(row) for row in attachment_rows]
    blobs = {}
    for row, path in zip(attachment_rows, paths):
        blob = _file_blob_id(top, path) if path.is_file() else None
        if blob:
            blobs[blob] = row["name"]
    for name in files:
        if blobs:
            blob = _blob_id(top, f"{head}:{name}")
            if blob in blobs:
                findings.append(f"`{name}` is the attached file «{blobs[blob]}».")
                continue
        if Path(name).suffix.lower() in DATA_SUFFIXES:
            findings.append(f"`{name}` is a data file ({Path(name).suffix.lower()}).")
    values = attachment_values([p for p in paths if p.is_file()])
    if values:
        for path, number, text in added_lines(top, base, head):
            hit = sorted(tokens(text) & values)
            if hit:
                findings.append(f"`{path}:{number}` holds {', '.join(f'`{v}`' for v in hit[:3])} "
                                "from the task's attachments.")
            if len(findings) >= MAX_FINDINGS:
                break
    return findings[:MAX_FINDINGS]


def task_attachments(conn, task_id: int) -> list:
    """The attachments of the task, of the tasks above it and of every task
    below the topmost one: an epic's branch holds its subtasks' work, and a
    merge request task (repomrs.py) carries work made with the files of the
    epic and its other subtasks, never with files of its own."""
    tree = conn.execute(
        "WITH RECURSIVE above(id, parent_id) AS (SELECT id, parent_id FROM tasks WHERE id = ? "
        "UNION SELECT t.id, t.parent_id FROM tasks t JOIN above a ON t.id = a.parent_id), "
        "tree(id) AS (SELECT id FROM above UNION SELECT t.id FROM tasks t JOIN tree x ON t.parent_id = x.id) "
        "SELECT id FROM tree ORDER BY id", (task_id,)).fetchall()
    return [found for row in tree for found in attachments.live_rows(conn, row["id"])]


def fix_message(where: str, findings: list[str]) -> str:
    """What the agent is told when its branch holds the owner's data."""
    listed = "\n".join(f"- {line}" for line in findings)
    return (f"{where}: it holds data the owner gave you.\n\n{listed}\n\n{FIX_RULES}\n\nTake the data out: "
            "delete the data files from your branch, and replace real values in code, tests and docs with made-up "
            "ones. If a commit already holds them, a new commit that removes them is enough. Do not push. End "
            "with the RESULT line as before.")


FIX_RULES = (
    "Data the owner gave you (attached files, exports, database rows, answers of their services) never goes "
    "into the repository: no data files (xlsx, csv, dumps, archives), and no real values from them in code, "
    "tests, fixtures, docs or commit messages: no real article numbers, codes, document numbers, names, "
    "prices or rows. Tests and examples use made-up values of the same shape (`ART-0001`, `DOC-0001`). "
    "The data itself is loaded by running the code, never by committing it."
)
