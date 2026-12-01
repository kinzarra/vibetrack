"""Project logos: a small picture shown instead of a project's monogram.

On disk (`~/.vibetrack/logos/`): `<sha256>.png`, one file per distinct logo,
named by its content so the dashboard can cache it forever. The `logo`
column of `projects` names the file; a file goes when no project names it
any more (`release`).

Every upload is decoded and drawn again by Pillow, scaled to fit `SIDE` px
and saved as PNG (transparency kept). Only raster images are accepted (PNG,
JPEG, GIF, WebP), decided from the first bytes: an SVG or HTML file can
never reach the dashboard's origin as a logo. The first frame of an
animation is used.
"""

import hashlib
import io
import re
from pathlib import Path

from vibetrack import attachments, paths

MAX_BYTES = 5 * 1024 * 1024
SIDE = 256
NAME = re.compile(r"[0-9a-f]{64}\.png")
KINDS = "PNG, JPG, GIF or WebP"


class Refused(ValueError):
    """The upload is not a usable logo; the message is shown as is."""


def root() -> Path:
    path = paths.home() / "logos"
    path.mkdir(mode=paths.PRIVATE_DIR, exist_ok=True)
    return path


def file_path(name: str | None) -> Path | None:
    """The file of a logo name, or None for anything that is not one."""
    if not name or not NAME.fullmatch(name):
        return None
    return root() / name


def render(data: bytes) -> bytes:
    """The logo as we store it: PNG, at most `SIDE` px on its long side."""
    if not data:
        raise Refused("choose an image for the logo")
    if len(data) > MAX_BYTES:
        raise Refused(f"the logo is larger than {MAX_BYTES // (1024 * 1024)} MB")
    if attachments.sniff_image(data) is None:
        raise Refused(f"the logo must be a {KINDS} image")
    try:
        from PIL import Image, ImageOps

        image = Image.open(io.BytesIO(data))
        image.load()  # the first frame of an animation
        image = ImageOps.exif_transpose(image)
        image = image.convert("RGBA")
        image.thumbnail((SIDE, SIDE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "PNG", optimize=True)
    except Exception:  # noqa: BLE001  (a broken, truncated or enormous image)
        raise Refused("could not read this image; try another file") from None
    return out.getvalue()


def put(data: bytes) -> str:
    """Store an upload as a logo; returns its file name."""
    png = render(data)
    name = f"{hashlib.sha256(png).hexdigest()}.png"
    target = root() / name
    if not (target.is_file() and target.stat().st_size == len(png)):
        attachments.write_atomic(target, png)
    return name


def release(conn, name: str | None) -> None:
    """Delete a logo file no project uses any more."""
    path = file_path(name)
    if path is None:
        return
    if conn.execute("SELECT 1 FROM projects WHERE logo = ? LIMIT 1", (name,)).fetchone():
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
