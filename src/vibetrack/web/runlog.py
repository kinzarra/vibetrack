"""Turns a run log (`claude --output-format stream-json` lines) into simple
events for the run page.

The log format belongs to Claude Code and may change, so everything here is
defensive: unknown or incomplete events are skipped, never raised on.
"""

import json
from pathlib import Path

from vibetrack import paths

MAX_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 500
TOOL_INPUT_LIMIT = 200
TOOL_RESULT_LIMIT = 400
# One message or raw line on the run page; the full text stays in the log file.
TEXT_LIMIT = 20000
CUT_NOTE = "\n\n(cut: the rest is in the log file)"
# Input keys that say the most about a tool call, in order of preference.
TOOL_INPUT_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")


def resolve_log(log_path: str | None) -> tuple[str, Path | None]:
    """('ok', path) | ('missing', None) | ('unavailable', None).

    The path always comes from `runs.log_path`, never from the request, and is
    only read when it resolves to a file inside the logs directory."""
    if not log_path:
        return "missing", None
    try:
        path = Path(log_path).resolve()
        root = paths.logs_dir().resolve()
    except (OSError, RuntimeError, ValueError):
        return "unavailable", None
    if not path.is_relative_to(root) or path == root:
        return "unavailable", None
    if not path.exists():
        return "missing", None
    if not path.is_file():
        return "unavailable", None
    return "ok", path


def read_tail(path: Path, limit: int = MAX_BYTES) -> tuple[list[str], bool]:
    """Lines of the last `limit` bytes; True if the start was cut off."""
    with open(path, "rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        cut = size > limit
        handle.seek(size - limit if cut else 0)
        data = handle.read()
    if cut:
        # Drop the partial first line.
        data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    # Not splitlines(): JSON may hold U+2028 or U+0085 as they are, and it would cut the event in two.
    return data.decode("utf-8", errors="replace").split("\n"), cut


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def clip_text(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT].rstrip() + CUT_NOTE


def text_of(content) -> str:
    """Text out of a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def tool_input(value) -> str:
    if not isinstance(value, dict):
        return ""
    for key in TOOL_INPUT_KEYS:
        if isinstance(value.get(key), str) and value[key].strip():
            return clip(value[key].strip(), TOOL_INPUT_LIMIT)
    try:
        return clip(json.dumps(value, ensure_ascii=False), TOOL_INPUT_LIMIT)
    except (TypeError, ValueError):
        return ""


def blocks(event) -> list:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def parse_line(line: str) -> list[dict]:
    if not line.strip():
        return []
    try:
        event = json.loads(line)
    except ValueError:
        return [{"kind": "raw", "text": clip_text(line)}]
    if not isinstance(event, dict):
        return [{"kind": "raw", "text": clip_text(line)}]
    kind = event.get("type")
    out = []
    if kind == "assistant":
        for block in blocks(event):
            if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                out.append({"kind": "text", "text": clip_text(block["text"].strip())})
            elif block.get("type") == "tool_use":
                name = block.get("name") if isinstance(block.get("name"), str) else "tool"
                out.append({"kind": "tool", "name": name, "input": tool_input(block.get("input"))})
    elif kind == "user":
        for block in blocks(event):
            if block.get("type") == "tool_result":
                out.append({
                    "kind": "tool_result",
                    "text": clip(text_of(block.get("content")).strip(), TOOL_RESULT_LIMIT),
                    "is_error": bool(block.get("is_error")),
                })
    elif kind == "result":
        cost = event.get("total_cost_usd")
        turns = event.get("num_turns")
        out.append({
            "kind": "result",
            "is_error": bool(event.get("is_error")) or event.get("subtype") not in (None, "success"),
            "subtype": event.get("subtype") if isinstance(event.get("subtype"), str) else None,
            "cost": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
            "turns": turns if isinstance(turns, int) and not isinstance(turns, bool) else None,
        })
    return out


def parse_lines(lines: list[str]) -> tuple[list[dict], bool]:
    """Events, and True if older events were dropped to stay within the limit."""
    events = []
    for line in lines:
        try:
            events.extend(parse_line(line))
        except Exception:  # a malformed event never breaks the page
            continue
    if len(events) > MAX_EVENTS:
        return events[-MAX_EVENTS:], True
    return events, False


# The run page polls a live log every few seconds. Parsing up to MAX_BYTES each
# time is wasted when the agent has written nothing since, so the last few
# parsed logs are kept, keyed by the file's size and modification time.
CACHE_SIZE = 4
_cache: dict[str, tuple[tuple[int, int], dict]] = {}


def clear_cache() -> None:
    _cache.clear()


def load(log_path: str | None) -> dict:
    """Everything the log template needs: state, events, truncation flag."""
    state, path = resolve_log(log_path)
    if state != "ok":
        return {"state": state, "events": [], "truncated": False}
    try:
        info = path.stat()
        stamp = (info.st_size, info.st_mtime_ns)
        hit = _cache.get(str(path))
        if hit is not None and hit[0] == stamp:
            return hit[1]
        lines, cut = read_tail(path)
    except OSError:
        return {"state": "unavailable", "events": [], "truncated": False}
    events, dropped = parse_lines(lines)
    loaded = {"state": "ok", "events": events, "truncated": cut or dropped}
    _cache.pop(str(path), None)
    while len(_cache) >= CACHE_SIZE:
        _cache.pop(next(iter(_cache)), None)
    _cache[str(path)] = (stamp, loaded)
    return loaded
