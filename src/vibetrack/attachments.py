"""Files attached to a task: screenshots and documents for the agent.

They live next to the database and reach the agent as absolute paths
appended to its prompt (Claude Code reads images and text files by path).

On disk (`~/.vibetrack/attachments/`):

- `<sha256>.<ext>`: one file per distinct content. Two tasks with the same
  screenshot share it; a row of the `attachments` table names it in `stored`,
  and the file goes only when no live row names it any more (`release`).
- `thumbs/<sha256>.webp`: the small preview kept after the original of an
  archived attachment was deleted (see `archive_closed`).
- `<task id>/<id>-<name>`: the layout before 0.5. Rows with no `sha256` still
  point there until `migrate_files` moves them.

Images are made smaller on upload (`compress`): at most `MAX_SIDE` px on the
long side, saved as WebP (JPEG where Pillow has no WebP). Claude scales images
down to about 1568 px anyway, so the agent sees the same picture. GIFs and
animations are kept as they are, and so is any image the conversion would
make larger. Other files are stored byte for byte.

Why Pillow and not macOS `sips`: `sips` cannot write WebP, runs as a process
per file with temporary files, and exists only on macOS (the tests run
anywhere). Pillow is MIT-CMU licensed, a 4-5 MB prebuilt wheel for
macOS (13 MB installed), and encodes WebP in-process.
"""

import hashlib
import io
import os
import re
import shutil
import time
from functools import cache
from pathlib import Path

from vibetrack import db, paths

MAX_BYTES = 10 * 1024 * 1024
MAX_FILES = 20
NAME_LIMIT = 80

MAX_SIDE = 1600
QUALITY = 85
THUMB_SIDE = 320
THUMB_QUALITY = 70
THUMBS = "thumbs"
# A file nobody refers to (an upload whose transaction rolled back) is
# deleted once it is this old; younger ones may belong to an upload in flight.
ORPHAN_GRACE_SEC = 3600
STORED = re.compile(r"[0-9a-f]{64}\.[a-z0-9]{1,8}")

# Shown inline in the dashboard. Decided from the file's first bytes, never
# from the name or the type the browser claimed; everything else (HTML and
# SVG included) is only ever offered as a download.
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def safe_name(name: str | None) -> str:
    """A plain file name: no directories, no control or shell-special characters."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^\w .()\-]", "_", name, flags=re.UNICODE).strip(" .")
    if len(name) > NAME_LIMIT:
        stem, dot, ext = name.rpartition(".")
        ext = (dot + ext) if dot and len(ext) <= 8 else ""
        name = name[: NAME_LIMIT - len(ext)].rstrip(" .") + ext
    return name or "file"


def root() -> Path:
    path = paths.home() / "attachments"
    path.mkdir(mode=paths.PRIVATE_DIR, exist_ok=True)
    return path


def thumbs_dir() -> Path:
    path = root() / THUMBS
    path.mkdir(mode=paths.PRIVATE_DIR, exist_ok=True)
    return path


def task_dir(task_id: int) -> Path:
    """The pre-0.5 folder of one task's files (see `migrate_files`)."""
    return root() / str(int(task_id))


def file_path(row) -> Path:
    if row["sha256"]:
        return root() / row["stored"]
    return task_dir(row["task_id"]) / row["stored"]


def thumb_path(row) -> Path | None:
    return root() / THUMBS / row["thumb"] if row["thumb"] else None


def rows(conn, task_id: int) -> list:
    return conn.execute(
        "SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()


def live_rows(conn, task_id: int) -> list:
    """The attachments whose original is still there to give the agent."""
    return [row for row in rows(conn, task_id) if not row["archived_at"] and file_path(row).is_file()]


# ------------------------------------------------------------ images


@cache
def has_webp() -> bool:
    try:
        from PIL import features
        return bool(features.check("webp"))
    except Exception:  # noqa: BLE001
        return False


def _open(data: bytes):
    from PIL import Image, ImageOps

    image = Image.open(io.BytesIO(data))
    if getattr(image, "is_animated", False):
        return None
    image.load()
    return ImageOps.exif_transpose(image)


def _encode(image, quality: int) -> tuple[bytes, str]:
    from PIL import Image

    out = io.BytesIO()
    if has_webp():
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
        image.save(out, "WEBP", quality=quality, method=4)
        return out.getvalue(), "image/webp"
    if image.mode != "RGB":
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, (255, 255, 255))
        image.paste(rgba, mask=rgba.getchannel("A"))
    image.save(out, "JPEG", quality=quality, optimize=True)
    return out.getvalue(), "image/jpeg"


def compress(data: bytes) -> tuple[bytes, str | None]:
    """(bytes to store, image type or None). PNG, JPEG and still WebP images
    are scaled to `MAX_SIDE` and re-encoded; the original is kept when it is
    already smaller, when it is a GIF or an animation, or when it cannot be
    decoded. Anything that is not an image comes back untouched."""
    mime = sniff_image(data)
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        return data, mime
    try:
        from PIL import Image

        image = _open(data)
        if image is None:
            return data, mime
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        out, out_mime = _encode(image, QUALITY)
    except Exception:  # noqa: BLE001  (Pillow missing, a broken or huge image)
        return data, mime
    if len(out) >= len(data):
        return data, mime
    return out, out_mime


def make_thumb(data: bytes) -> bytes | None:
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(data))
        image.load()  # first frame of a GIF
        image.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
        return _encode(image, THUMB_QUALITY)[0]
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------ storage


def extension(name: str, mime: str | None) -> str:
    if mime in IMAGE_EXT:
        return IMAGE_EXT[mime]
    stem, dot, ext = safe_name(name).rpartition(".")
    ext = ext.lower()
    return ext if dot and stem and re.fullmatch(r"[a-z0-9]{1,8}", ext) else "bin"


def write_atomic(path: Path, data: bytes) -> None:
    """Write next to `path` and rename, so a reader (or a crash) never sees half a file."""
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        paths.write_private(temp, data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def put(data: bytes, name: str, mime: str | None) -> tuple[str, str]:
    """Store `data` once; returns (sha256, stored file name)."""
    digest = hashlib.sha256(data).hexdigest()
    stored = f"{digest}.{extension(name, mime)}"
    target = root() / stored
    if not (target.is_file() and target.stat().st_size == len(data)):
        write_atomic(target, data)
    return digest, stored


def prepare(name: str, data: bytes) -> dict:
    """The columns of a new row for an upload, with its file already on disk."""
    stored_data, mime = compress(data)
    digest, stored = put(stored_data, name, mime)
    return {"name": safe_name(name), "stored": stored, "mime": mime, "size": len(stored_data),
            "original_size": len(data), "sha256": digest}


def release(conn, stored_names, thumbs=()) -> int:
    """Delete the files among `stored_names` (and preview files among
    `thumbs`) that no row needs any more. Call it after the rows were deleted
    or archived and committed. Returns how many bytes were freed."""
    freed = 0
    in_tx = conn.in_transaction
    if not in_tx:
        conn.execute("BEGIN IMMEDIATE")  # an upload of the same content waits for us
    try:
        for stored in set(stored_names):
            if not stored or not STORED.fullmatch(stored):
                continue
            if conn.execute("SELECT 1 FROM attachments WHERE stored = ? AND sha256 IS NOT NULL "
                            "AND archived_at IS NULL LIMIT 1", (stored,)).fetchone():
                continue
            freed += _unlink(root() / stored)
        for thumb in set(thumbs):
            if not thumb or not STORED.fullmatch(thumb):
                continue
            if conn.execute("SELECT 1 FROM attachments WHERE thumb = ? LIMIT 1", (thumb,)).fetchone():
                continue
            freed += _unlink(root() / THUMBS / thumb)
    finally:
        if not in_tx:
            conn.execute("COMMIT")
    return freed


def _unlink(path: Path) -> int:
    try:
        size = path.stat().st_size
        path.unlink()
        return size
    except OSError:
        return 0


def names_of_tasks(conn, task_ids) -> tuple[list[str], list[str]]:
    """(stored names, preview names) of the given tasks, read before they are deleted."""
    ids = [int(t) for t in task_ids]
    if not ids:
        return [], []
    marks = ",".join("?" * len(ids))
    found = conn.execute(
        f"SELECT stored, thumb FROM attachments WHERE task_id IN ({marks}) AND sha256 IS NOT NULL", ids
    ).fetchall()
    return [r["stored"] for r in found], [r["thumb"] for r in found if r["thumb"]]


def remove_task_files(conn, task_id: int, stored=(), thumbs=()) -> None:
    """After a task was deleted: drop the files only it used and its old folder."""
    release(conn, stored, thumbs)
    shutil.rmtree(task_dir(task_id), ignore_errors=True)


# ------------------------------------------------------------ migration


def migrate_files(conn) -> dict:
    """Move files of the pre-0.5 layout (`<task id>/<id>-<name>`) to
    `<sha256>.<ext>`. A file is first copied and checked, then the row is
    updated, and only after that commits is the old file deleted, so an
    error at any step leaves a file that some row points to. A row whose
    file is gone is left alone. Safe to run again."""
    out = {"moved": 0, "missing": 0, "failed": 0}
    legacy = conn.execute("SELECT * FROM attachments WHERE sha256 IS NULL ORDER BY id").fetchall()
    touched = set()
    for row in legacy:
        old = task_dir(row["task_id"]) / row["stored"]
        touched.add(old.parent)
        try:
            if old.is_symlink() or not old.is_file():
                out["missing"] += 1
                continue
            data = old.read_bytes()
            digest, stored = put(data, row["name"], row["mime"])
            if hashlib.sha256((root() / stored).read_bytes()).hexdigest() != digest:
                raise OSError("the copy does not match")
            with db.tx(conn):
                changed = conn.execute(
                    "UPDATE attachments SET sha256 = ?, stored = ?, size = ?, "
                    "original_size = coalesce(original_size, ?) WHERE id = ? AND sha256 IS NULL",
                    (digest, stored, len(data), len(data), row["id"]),
                ).rowcount
            if changed:
                old.unlink(missing_ok=True)
                out["moved"] += 1
        except (OSError, ValueError) as exc:
            out["failed"] += 1
            print(f"attachments: cannot move {old}: {exc!r}", flush=True)
    for folder in touched:
        try:
            folder.rmdir()  # only when empty
        except OSError:
            pass
    return out


# ------------------------------------------------------------ archive


def archive_closed(conn, days: int | None, now: int | None = None) -> dict:
    """Delete the originals of the attachments of one-off tasks that have been
    Done or Canceled for more than `days` days (None: every closed task, the
    "Clean up now" button), keeping a small preview of images. The rows stay,
    marked archived; a task opened again does not get its files back.
    `days == 0` keeps everything."""
    out = {"archived": 0, "freed": 0}
    if days is not None and days <= 0:
        return out
    now = db.now() if now is None else now
    cutoff = now - days * 86400 if days is not None else now + 1
    candidates = conn.execute(
        "SELECT a.*, coalesce(t.closed_at, t.updated_at) AS closed FROM attachments a "
        "JOIN tasks t ON t.id = a.task_id "
        "WHERE t.kind = 'once' AND t.status IN ('done', 'canceled') AND a.archived_at IS NULL "
        "AND a.sha256 IS NOT NULL AND coalesce(t.closed_at, t.updated_at) < ? ORDER BY a.id",
        (cutoff,),
    ).fetchall()
    released = []
    for row in candidates:
        thumb = None
        source = file_path(row)
        if row["mime"] in IMAGE_TYPES:
            thumb = _ensure_thumb(row["sha256"], source)
        kept = max(0, (now - row["closed"]) // 86400)
        with db.tx(conn):
            changed = conn.execute(
                "UPDATE attachments SET archived_at = ?, kept_days = ?, thumb = ? "
                "WHERE id = ? AND archived_at IS NULL",
                (now, kept, thumb, row["id"]),
            ).rowcount
        if changed:
            out["archived"] += 1
            released.append(row["stored"])
    out["freed"] = release(conn, released)
    return out


def _ensure_thumb(digest: str, source: Path) -> str | None:
    name = f"{digest}.webp" if has_webp() else f"{digest}.jpg"
    target = thumbs_dir() / name
    if target.is_file():
        return name
    try:
        data = make_thumb(source.read_bytes())
        if data is None:
            return None
        write_atomic(target, data)
    except OSError:
        return None
    return name


def sweep_orphans(conn, now: float | None = None) -> int:
    """Delete stored files and previews no row refers to (an upload whose
    transaction rolled back, a crash between steps). Returns bytes freed."""
    now = time.time() if now is None else now
    stored = {r[0] for r in conn.execute(
        "SELECT stored FROM attachments WHERE sha256 IS NOT NULL AND archived_at IS NULL")}
    thumbs = {r[0] for r in conn.execute("SELECT thumb FROM attachments WHERE thumb IS NOT NULL")}
    freed = 0
    for folder, keep in ((root(), stored), (root() / THUMBS, thumbs)):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.name in keep or not entry.is_file(follow_symlinks=False):
                    continue
                if not (STORED.fullmatch(entry.name) or entry.name.endswith(".tmp")):
                    continue
                if now - entry.stat(follow_symlinks=False).st_mtime < ORPHAN_GRACE_SEC:
                    continue
                freed += _unlink(Path(entry.path))
            except OSError:
                continue
    return freed


# ------------------------------------------------------------ what is shown


def prompt_note(conn, task_id: int) -> str:
    """What is added to the task's prompt so the agent finds the files.
    Archived files are named, never given a path: their originals are gone."""
    lines = []
    for row in live_rows(conn, task_id):
        path = str(file_path(row))
        original = f" (attached as {row['name']})" if row["sha256"] and row["name"] != row["stored"] else ""
        lines.append(f"- {path}{original}")
    archived = [row["name"] for row in rows(conn, task_id) if row["archived_at"]]
    note = ""
    if lines:
        note += ("\n\n---\nFiles attached to this task. Read them before you start; "
                 "screenshots are images you can open by path:\n" + "\n".join(lines) +
                 "\nThey are the owner's data: never copy them, or values from them, into the repository "
                 "(no data files, no real rows or identifiers in tests, fixtures or docs; use made-up values).")
    if archived:
        note += ("\n\n" if note else "\n\n---\n") + (
            "These attachments are no longer available: their originals were deleted some time "
            "after the task was closed, and opening the task again does not bring them back. "
            "Ask the user to attach them again if you need them: " + ", ".join(archived)
        )
    return note


def own_files(task_id: int) -> set[str]:
    """Stored names the task's run may read (for its deny rules)."""
    try:
        conn = db.connect()
    except Exception:  # noqa: BLE001
        return set()
    try:
        return {row["stored"] for row in live_rows(conn, task_id) if row["sha256"]}
    finally:
        conn.close()


def folder_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def usage(conn) -> dict:
    """Bytes on disk: everything under `attachments/`, and the part that
    only closed tasks use (what "Clean up now" frees, less the previews)."""
    total = folder_size(root())
    open_paths, closed_paths = set(), set()
    for row in conn.execute(
        "SELECT a.*, t.kind, t.status FROM attachments a JOIN tasks t ON t.id = a.task_id "
        "WHERE a.archived_at IS NULL"
    ):
        closed = row["kind"] == "once" and row["status"] in ("done", "canceled")
        (closed_paths if closed else open_paths).add(file_path(row))
    closed = 0
    for path in closed_paths - open_paths:
        try:
            closed += path.stat().st_size
        except OSError:
            continue
    return {"total": total, "closed": closed}


def size_label(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024 / 1024 / 1024:.2f} GB"
