"""What an unattended run may do without asking.

Two layers:
  * a permission mode. `auto` is the default: Claude works without prompts and
    Claude Code's own safety classifier stops risky actions. It is NOT the
    "skip all permission checks" switch, which VibeTrack never uses;
  * an allow-list of tools on top, picked with stickers in the dashboard
    (file edits, shell, web, one per MCP connector) or typed by hand.
"""

import json
import os
import re
from functools import lru_cache
from pathlib import Path

MODES = (
    ("auto", "Auto", "Works without asking. Claude Code's safety check stops risky actions."),
    ("acceptEdits", "Edits only", "May edit files in the repository. Anything else needs a sticker below."),
    ("default", "Locked", "Only the tools you allow below and the repository's own allow rules; anything else is refused."),
)
MODE_KEYS = tuple(key for key, _, _ in MODES)
DEFAULT_MODE = "auto"
# What each mode is called on `claude --permission-mode`. Every run passes
# one, so nothing is inherited from `permissions.defaultMode` in the user's or
# the repository's settings. Locked is `dontAsk`: in a headless run it refuses
# every call that is not pre-approved by an allow rule (or needs no approval,
# like reading files in the repository).
CLI_MODES = {"auto": "auto", "acceptEdits": "acceptEdits", "default": "dontAsk"}


def cli_mode(mode: str | None) -> str:
    """The `--permission-mode` value for a stored mode; unknown means Locked."""
    return CLI_MODES.get(mode or DEFAULT_MODE, CLI_MODES["default"])

PRESETS = (
    ("files", "Edit files", ("Edit", "Write", "NotebookEdit")),
    ("shell", "Shell", ("Bash",)),
    ("web", "Web", ("WebSearch", "WebFetch")),
)
# The tools that change files: the "Edit files" sticker.
FILE_TOOLS = next(rules for key, _, rules in PRESETS if key == "files")
CONNECTOR_NAME = re.compile(r"[A-Za-z0-9_-]{1,60}")
OWN_SERVER = "vibetrack"


def connectors() -> list[str]:
    """Names of the MCP servers set up in the user's Claude Code."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    path = Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
    try:
        info = path.stat()
    except OSError:
        return []
    return list(_connectors_in(path, info.st_mtime_ns, info.st_size, info.st_ino))


@lru_cache(maxsize=4)
def _connectors_in(path: Path, _mtime: int, _size: int, _inode: int) -> tuple[str, ...]:
    """The names in one version of the config file. It can be megabytes, and
    the Agents page asks twice per agent, so a version is read once. Its
    format is not ours: any surprise means no stickers."""
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers")
    except (OSError, ValueError, AttributeError):
        return ()
    if not isinstance(servers, dict):
        return ()
    return tuple(sorted(
        name for name in servers
        if isinstance(name, str) and CONNECTOR_NAME.fullmatch(name) and name != OWN_SERVER
    ))


def options(names: list[str] | None = None) -> list[tuple[str, str, tuple[str, ...]]]:
    """Every sticker: (key, label, the tool rules it stands for)."""
    names = connectors() if names is None else names
    return list(PRESETS) + [(f"mcp:{name}", name, (f"mcp__{name}__*",)) for name in names]


def tokens(text: str | None) -> list[str]:
    """Split an allow-list on spaces and commas, keeping `Bash(git *)` whole."""
    return [t for t in re.findall(r"[^\s,(]+(?:\([^)]*\))?", text or "") if t]


def split(allowed_tools: str | None, names: list[str] | None = None) -> tuple[set[str], str]:
    """An allow-list as (checked sticker keys, the rest as typed text)."""
    rest = tokens(allowed_tools)
    checked = set()
    for key, _, rules in options(names):
        if all(rule in rest for rule in rules):
            checked.add(key)
            rest = [t for t in rest if t not in rules]
    return checked, " ".join(rest)


def can_change_files(mode: str | None, allowed_tools: str | None) -> bool:
    """May a run with this mode and allow-list (as `agents.resolve` gives
    them) change files? Auto and Edits only may. Locked (and an unknown mode,
    which runs Locked: `cli_mode`) only with a file tool on the allow-list,
    whole or narrowed (`Edit(docs/**)`). Allow rules in the repository's own
    settings are not seen here."""
    if (mode or DEFAULT_MODE) in ("auto", "acceptEdits"):
        return True
    return any(token.split("(", 1)[0] in FILE_TOOLS for token in tokens(allowed_tools))


def files_narrowed(mode: str | None, allowed_tools: str | None) -> bool:
    """May the run change files only under some paths? Locked with file
    tools on the allow-list, every one of them narrowed (`Edit(marketing/**)`):
    an SEO agent that writes its reports and nothing else."""
    if (mode or DEFAULT_MODE) in ("auto", "acceptEdits"):
        return False
    rules = [token for token in tokens(allowed_tools) if token.split("(", 1)[0] in FILE_TOOLS]
    return bool(rules) and all("(" in rule for rule in rules)


def join(keys, custom: str | None, names: list[str] | None = None) -> str:
    """Checked stickers plus typed text as one allow-list, without repeats."""
    wanted = set(keys or [])
    out: list[str] = []
    for key, _, rules in options(names):
        if key in wanted:
            out.extend(rules)
    out.extend(tokens(custom))
    return " ".join(dict.fromkeys(out))
