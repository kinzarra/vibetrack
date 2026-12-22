"""Import agents written for Claude Code.

A Claude Code agent is a Markdown file: YAML-like frontmatter (`name`,
`description`, `model`, `tools`, ...) and a body with its instructions. This
module reads such files from the user's Claude Code (`<config>/agents/*.md`,
`<repo>/.claude/agents/*.md` of VibeTrack projects) or from a public GitHub
link, and turns one into the fields of the agent form. Nothing here is ever
executed, and nothing is saved: the person reviews the form and creates the
agent themselves.

Link imports fetch only on the person's POST, only over https, only from
GitHub hosts, with size, count and time limits and no redirects elsewhere.
"""

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

from vibetrack import access, agents, roles

FILE_MAX = 200 * 1024
LIST_MAX = 200
LIST_JSON_MAX = 2 * 1024 * 1024
TIMEOUT_SEC = 15
HOSTS = ("github.com", "raw.githubusercontent.com", "api.github.com")
LOCAL_MAX = 300  # files listed from the user's Claude Code
SOURCE_MAX = 300
IMPORTED_MODE = "acceptEdits"
IMPORTED_NOTE = "Imported agents start with Edits only. Review the rules before giving more access."
# Tools a Claude Code agent may list that are safe to carry over as typed
# rules: they only read. Everything else maps to a sticker or is left out.
READ_ONLY_TOOLS = ("Read", "Grep", "Glob", "LS", "TodoWrite", "NotebookRead")
STICKER_TOOLS = {"Edit": "files", "Write": "files", "MultiEdit": "files", "NotebookEdit": "files",
                 "Bash": "shell", "WebSearch": "web", "WebFetch": "web"}
SEGMENT = re.compile(r"[A-Za-z0-9._-]{1,100}")


class Refused(ValueError):
    """The link or the file cannot be imported; the message is for the person."""


# ------------------------------------------------------------- frontmatter


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        inner = value[1:-1]
        return re.sub(r'\\(["\\nt])', lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), inner)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if " #" in value:  # a trailing comment on an unquoted value
        value = value.split(" #", 1)[0].rstrip()
    return value


def inline_list(value: str) -> list[str] | None:
    value = value.strip()
    if not (value.startswith("[") and value.endswith("]")):
        return None
    return [unquote(item) for item in value[1:-1].split(",") if item.strip()]


def frontmatter(text: str) -> tuple[dict, str]:
    """(metadata, body) of a Markdown file. Tolerant: CRLF, a BOM, quoted
    values, `[a, b]` and `- a` lists, `|`/`>` blocks and unknown keys all
    work; anything it does not understand is skipped, never an error. A file
    without a closed `---` block is all body."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return {}, text.strip()
    meta: dict = {}
    key = None
    block: list[str] | None = None
    block_style = ""
    for raw in lines[1:end]:
        if block is not None:
            if raw.strip() == "" or raw[:1] in (" ", "\t"):
                block.append(raw.strip())
                continue
            meta[key] = ("\n" if block_style == "|" else " ").join(block).strip()
            block = None
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and key is not None and isinstance(meta.get(key), list):
            meta[key].append(unquote(stripped[2:]))
            continue
        match = re.match(r"([A-Za-z_][A-Za-z0-9_-]*)\s*:(.*)$", stripped)
        if not match or raw[:1] in (" ", "\t"):
            continue
        key, value = match.group(1), match.group(2).strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            block, block_style = [], value[0]
            continue
        if value == "":
            meta[key] = []  # a list may follow; an empty value otherwise
            continue
        listed = inline_list(value)
        meta[key] = listed if listed is not None else unquote(value)
    if block is not None:
        meta[key] = ("\n" if block_style == "|" else " ").join(block).strip()
    body = "\n".join(lines[end + 1:]).strip()
    return meta, body


def text_value(meta: dict, key: str) -> str:
    value = meta.get(key)
    if isinstance(value, list):
        value = ", ".join(value)
    return value.strip() if isinstance(value, str) else ""


def one_line(text: str, limit: int) -> str:
    text = re.sub(r"\\n", " ", text)
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut[limit // 2:]:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,.;:-") + "…"


def tool_list(meta: dict) -> list[str]:
    value = meta.get("tools")
    items = value if isinstance(value, list) else access.tokens(value if isinstance(value, str) else "")
    return [t.strip() for t in items if isinstance(t, str) and t.strip()]


# ---------------------------------------------------------------- mapping


def to_form(conn, text: str, fallback_name: str, source: str) -> dict:
    """A Claude Code agent file as agent form values plus notes for the person."""
    meta, body = frontmatter(text)
    notes = []
    name = one_line(text_value(meta, "name") or fallback_name, agents.NAME_MAX) or "Imported"
    name = roles.free_name(conn, name)
    role = one_line(text_value(meta, "description"), agents.ROLE_MAX)
    model = text_value(meta, "model")
    if model in ("", "inherit"):
        model = ""
    elif not agents.MODEL_RE.fullmatch(model):
        notes.append(f"The model {one_line(model, 40)!r} is not valid here; the default model is used.")
        model = ""
    stickers, custom, skipped = set(), [], []
    for tool in tool_list(meta):
        if tool in STICKER_TOOLS:
            stickers.add(STICKER_TOOLS[tool])
        elif tool in READ_ONLY_TOOLS:
            custom.append(tool)
        else:
            skipped.append(tool)
    if skipped:
        shown = ", ".join(one_line(t, 40) for t in skipped[:10])
        notes.append(f"Not carried over: {shown}{', …' if len(skipped) > 10 else ''}. Add them by hand if you trust them.")
    rules = body
    if len(rules) > agents.INSTRUCTIONS_MAX:
        note = f"\n\n[Truncated by VibeTrack: the original was {len(body)} characters.]"
        rules = rules[:agents.INSTRUCTIONS_MAX - len(note)].rstrip() + note
        notes.append(f"The instructions were {len(body)} characters; they were cut to {agents.INSTRUCTIONS_MAX}.")
    return {
        "form": {
            "name": name, "role": role, "color": "", "model": model, "effort": "",
            "permission_mode": IMPORTED_MODE,
            "allowed_tools": access.join(sorted(stickers), " ".join(custom)),
            "use_browser": 0, "instructions": rules, "source": source[:SOURCE_MAX],
        },
        "notes": notes,
        "body": body,
        "meta": {k: (", ".join(v) if isinstance(v, list) else v) for k, v in meta.items()},
    }


# ------------------------------------------------------------ local files


def read_limited(path: Path) -> str:
    with path.open("rb") as fh:
        data = fh.read(FILE_MAX + 1)
    if len(data) > FILE_MAX:
        raise Refused(f"{path.name} is larger than {FILE_MAX // 1024} KB")
    return data.decode("utf-8", errors="replace")


def local_files(conn) -> list[dict]:
    """Agent files in the user's Claude Code and in the projects' repositories.
    Only names and paths; nothing is read except a file's frontmatter."""
    places = [("Your Claude Code", roles.config_dir() / "agents")]
    for row in conn.execute(
        "SELECT p.name, r.path FROM repos r JOIN projects p ON p.id = r.project_id ORDER BY p.name, r.path"
    ):
        places.append((row["name"], Path(row["path"]) / ".claude" / "agents"))
    found, seen = [], set()
    for label, folder in places:
        try:
            files = sorted(folder.glob("*.md"))
        except OSError:
            continue
        for path in files:
            try:
                real = str(path.resolve())
                if real in seen or not path.is_file():
                    continue
                with path.open("rb") as fh:
                    head = fh.read(4096).decode("utf-8", errors="replace")
            except OSError:
                continue
            seen.add(real)
            meta, _ = frontmatter(head)
            found.append({
                "path": str(path), "where": label, "file": path.name,
                "name": one_line(text_value(meta, "name") or path.stem, agents.NAME_MAX),
                "description": one_line(text_value(meta, "description"), 140),
            })
            if len(found) >= LOCAL_MAX:
                return found
    return found


def local_file(conn, path: str) -> dict | None:
    """One of the listed files, by the path the list gave; None otherwise."""
    return next((f for f in local_files(conn) if f["path"] == path), None)


# ------------------------------------------------------------------ links


class SameHostsOnly(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to https on the allowed GitHub hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SameHostsOnly())


def check_url(url: str):
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        raise Refused("That is not a valid link.") from None
    if parts.scheme != "https":
        raise Refused("Only https:// links are imported.")
    if parts.hostname not in HOSTS or parts.username or parts.password or port not in (None, 443):
        raise Refused("Only links to github.com or raw.githubusercontent.com are imported.")
    return parts


def parse_link(url: str) -> dict:
    """A pasted GitHub link as what to fetch: a file or a folder."""
    parts = check_url(url)
    segs = [s for s in parts.path.split("/") if s]
    if not all(SEGMENT.fullmatch(s) for s in segs):
        raise Refused("The link has characters that are not allowed in a GitHub path.")
    if parts.hostname == "raw.githubusercontent.com":
        if len(segs) < 4 or not segs[-1].lower().endswith(".md"):
            raise Refused("A raw.githubusercontent.com link must point to a .md file.")
        return {"kind": "file", "raw": f"https://raw.githubusercontent.com/{'/'.join(segs)}",
                "source": f"https://raw.githubusercontent.com/{'/'.join(segs)}"}
    if parts.hostname == "api.github.com":
        raise Refused("Paste the github.com address of the file or folder instead.")
    if len(segs) >= 5 and segs[2] == "blob":
        if not segs[-1].lower().endswith(".md"):
            raise Refused("Only Markdown (.md) agent files can be imported.")
        owner, repo, _, ref, *path = segs
        return {"kind": "file", "raw": f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{'/'.join(path)}",
                "source": f"https://github.com/{'/'.join(segs)}"}
    if len(segs) == 2 or (len(segs) >= 4 and segs[2] == "tree"):
        owner, repo = segs[0], segs[1]
        ref = segs[3] if len(segs) >= 4 else ""
        path = "/".join(segs[4:])
        api = f"https://api.github.com/repos/{owner}/{repo}/contents/{quote(path)}"
        if ref:
            api += f"?ref={quote(ref)}"
        return {"kind": "folder", "api": api, "source": f"https://github.com/{'/'.join(segs)}",
                "owner": owner, "repo": repo, "ref": ref}
    raise Refused("Paste a link to a .md file (…/blob/…) or a folder (…/tree/…) on github.com.")


def fetch(url: str, limit: int, deadline: float, accept: str = "*/*") -> bytes:
    """GET with the limits: https on allowed hosts only, at most `limit`
    bytes, and no later than `deadline`."""
    check_url(url)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Refused(f"GitHub did not answer within {TIMEOUT_SEC} seconds.")
    request = urllib.request.Request(url, headers={"User-Agent": "VibeTrack", "Accept": accept})
    try:
        with OPENER.open(request, timeout=remaining) as response:
            check_url(response.geturl())
            length = response.headers.get("Content-Length")
            if length and length.isdecimal() and int(length) > limit:
                raise Refused(f"The file is larger than {limit // 1024} KB.")
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise Refused(f"GitHub did not answer within {TIMEOUT_SEC} seconds.")
                chunk = response.read(min(65536, limit + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise Refused(f"The file is larger than {limit // 1024} KB.")
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise Refused(http_message(exc)) from None
    except Refused:
        raise
    except (TimeoutError, OSError) as exc:  # URLError is an OSError
        if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
            raise Refused(f"GitHub did not answer within {TIMEOUT_SEC} seconds.") from None
        raise Refused("Could not reach GitHub. Check your connection and the link.") from None


def http_message(exc: urllib.error.HTTPError) -> str:
    headers = exc.headers or {}
    if exc.code in (403, 429) and (headers.get("X-RateLimit-Remaining") == "0" or exc.code == 429):
        reset = headers.get("X-RateLimit-Reset")
        when = ""
        if reset and reset.isdecimal():
            when = " Try again after " + time.strftime("%H:%M", time.localtime(int(reset))) + "."
        return "GitHub's limit for requests without a login is used up for now." + (when or " Try again later.")
    if exc.code == 404:
        return "Not found on GitHub. Check the link; private repositories cannot be imported."
    return f"GitHub answered with an error ({exc.code})."


def fetch_link(conn, url: str) -> dict:
    """What a pasted link holds: {"kind": "file", ...import} or {"kind": "folder", "files": [...]}."""
    target = parse_link(url)
    deadline = time.monotonic() + TIMEOUT_SEC
    if target["kind"] == "file":
        data = fetch(target["raw"], FILE_MAX, deadline)
        name = Path(urlsplit(target["raw"]).path).stem
        result = to_form(conn, data.decode("utf-8", errors="replace"), name, target["source"])
        return {"kind": "file", "source": target["source"], "raw_text": data.decode("utf-8", errors="replace"),
                **result}
    data = fetch(target["api"], LIST_JSON_MAX, deadline, accept="application/vnd.github+json")
    try:
        listing = json.loads(data)
    except ValueError:
        raise Refused("GitHub sent something that is not a folder listing.") from None
    if isinstance(listing, dict):
        raise Refused("That link is a file, not a folder. Use the …/blob/… link of the file.")
    if not isinstance(listing, list):
        raise Refused("GitHub sent something that is not a folder listing.")
    files = []
    for item in listing:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        name, html = item.get("name"), item.get("html_url")
        if not isinstance(name, str) or not name.lower().endswith(".md") or not isinstance(html, str):
            continue
        try:
            check_url(html)
        except Refused:
            continue
        size = item.get("size") if isinstance(item.get("size"), int) else 0
        files.append({"name": name, "url": html, "size": size, "too_big": size > FILE_MAX})
    return {"kind": "folder", "source": target["source"], "files": files[:LIST_MAX],
            "cut": max(0, len(files) - LIST_MAX)}


def source_link(source: str | None) -> dict | None:
    """How to show where an agent came from: label and, for GitHub, a link."""
    if not source:
        return None
    if source.startswith("https://"):
        try:
            parts = check_url(source)
        except Refused:
            return {"label": source, "href": None}
        return {"label": f"{parts.hostname}{parts.path}", "href": source}
    return {"label": source, "href": None}
