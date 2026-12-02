"""Project logos: a small picture shown instead of a project's monogram.

On disk (`~/.vibetrack/logos/`): `<sha256>.png` or `<sha256>.svg`, one file
per distinct logo, named by its content so the dashboard can cache it
forever. The `logo` column of `projects` names the file; a file goes when no
project names it any more (`release`).

A raster upload (PNG, JPEG, GIF, WebP, decided from the first bytes) is
decoded and drawn again by Pillow, scaled to fit `SIDE` px and saved as PNG
(transparency kept); the first frame of an animation is used.

An SVG upload is never stored as it came: `clean_svg` rebuilds it from an
allow-list of drawing elements, drops scripts, event handlers, external
references and anything outside the SVG namespace, and the result is saved
as `<sha256>.svg`. HTML never passes: the first bytes must be an `<svg>`.
"""

import hashlib
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from vibetrack import attachments, paths

MAX_BYTES = 5 * 1024 * 1024
MAX_SVG_BYTES = 1024 * 1024
SIDE = 256
NAME = re.compile(r"[0-9a-f]{64}\.(?:png|svg)")
KINDS = "PNG, JPG, GIF, WebP or SVG"

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
# Drawing only: no script, style sheet, image, foreignObject, animation or link.
SVG_ELEMENTS = frozenset({
    "svg", "g", "defs", "title", "desc", "path", "circle", "ellipse", "rect", "line", "polyline", "polygon",
    "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern", "symbol", "use", "text", "tspan",
})
SVG_TAG = re.compile(rb"<svg[\s>/]", re.IGNORECASE)
# a value may point inside the file (url(#a), #a) and nowhere else
SAFE_URL = re.compile(r"url\(\s*['\"]?#[^)]*\)", re.IGNORECASE)
ANY_URL = re.compile(r"url\(", re.IGNORECASE)
UNSAFE_VALUE = re.compile(r"javascript:|data:|expression\(|@import", re.IGNORECASE)
LENGTH = re.compile(r"\s*([0-9]*\.?[0-9]+)")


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


def media_type(name: str) -> str:
    return "image/svg+xml" if name.endswith(".svg") else "image/png"


def looks_like_svg(data: bytes) -> bool:
    head = data[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith((b"<svg", b"<?xml", b"<!--", b"<!doctype svg")) and SVG_TAG.search(data[:4096]) is not None


def safe_attribute(name: str, value: str) -> bool:
    namespace, _, bare = name.rpartition("}")
    bare = bare.lower()
    if bare.startswith("on") or UNSAFE_VALUE.search(value):
        return False
    space = namespace.lstrip("{")
    if space == XML_NS:
        return bare == "space"  # not xml:base, which moves every relative address
    if space not in ("", XLINK_NS):
        return False
    if bare == "href":
        return value.strip().startswith("#")
    return len(ANY_URL.findall(value)) == len(SAFE_URL.findall(value))


MAX_DEPTH = 100  # drawings are a few groups deep; more is a file made to exhaust the stack


def clean_element(node: ET.Element, depth: int = 0) -> ET.Element | None:
    if depth > MAX_DEPTH:
        raise Refused("this SVG is nested too deeply")
    namespace, _, bare = node.tag.rpartition("}")
    if namespace != "{" + SVG_NS or bare not in SVG_ELEMENTS:
        return None
    clean = ET.Element(node.tag, {k: v for k, v in node.attrib.items() if safe_attribute(k, v)})
    clean.text = node.text
    for child in node:
        kept = clean_element(child, depth + 1)
        if kept is not None:
            kept.tail = child.tail
            clean.append(kept)
    return clean


def clean_svg(data: bytes) -> bytes:
    """An SVG rebuilt from what is safe to show as a picture (see the module doc)."""
    if len(data) > MAX_SVG_BYTES:
        raise Refused(f"the SVG is larger than {MAX_SVG_BYTES // 1024} KB")
    if re.search(rb"<!(?:DOCTYPE|ENTITY)", data, re.IGNORECASE):
        raise Refused("this SVG has a DOCTYPE or entities; export it as a plain SVG")
    try:
        root_node = ET.fromstring(data)
    except (ET.ParseError, ValueError, RecursionError):
        raise Refused("could not read this SVG; try another file") from None
    clean = clean_element(root_node)
    if clean is None or clean.tag != "{" + SVG_NS + "}svg":
        raise Refused("could not read this SVG; try another file")
    if "viewBox" not in clean.attrib:
        sizes = [LENGTH.match(clean.attrib.get(side, "")) for side in ("width", "height")]
        if not all(sizes):
            raise Refused("this SVG has no size; add a viewBox to it")
        clean.set("viewBox", f"0 0 {sizes[0].group(1)} {sizes[1].group(1)}")
    for side in ("width", "height"):  # the tile sets the size
        clean.attrib.pop(side, None)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    return ET.tostring(clean, encoding="utf-8")


def render(data: bytes) -> bytes:
    """The logo as we store it: a rebuilt SVG, or a PNG at most `SIDE` px on its long side."""
    if not data:
        raise Refused("choose an image for the logo")
    if len(data) > MAX_BYTES:
        raise Refused(f"the logo is larger than {MAX_BYTES // (1024 * 1024)} MB")
    if looks_like_svg(data):
        return clean_svg(data)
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
    picture = render(data)
    kind = "svg" if picture.startswith(b"<svg") else "png"
    name = f"{hashlib.sha256(picture).hexdigest()}.{kind}"
    target = root() / name
    if not (target.is_file() and target.stat().st_size == len(picture)):
        attachments.write_atomic(target, picture)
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
