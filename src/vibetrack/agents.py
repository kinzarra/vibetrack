"""Agents: who runs a task, and how.

Two things share this module:

  * session identity (`identity`): one Claude Code session gets a stable name
    and color from its session id, so "Kestrel took it" on a card is the same
    Kestrel on the task page, in the comments, and when the session is resumed;
  * the `agents` table (`resolve` and friends): a named preset of how Claude
    runs a task, like a team member with a role: model, effort, access,
    allowed tools, browser and working rules. A task uses its own agent, else
    its project's, else the default agent. The settings a run actually gets
    come from `resolve`, the one place where agent and task settings combine.

Creating and changing agents goes through `store` (validation, `Invalid`).
"""

import json
import os
import re
import shutil
from pathlib import Path

from vibetrack import access, actors

NAME_MAX = 40
ROLE_MAX = 60
INSTRUCTIONS_MAX = 8000
# An alias like sonnet or a model ID. The first character is a letter or a
# digit, so a model can never be read as a command-line flag.
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,79}")
MODEL_HINT = "a model is an alias like sonnet or a model ID: it starts with a letter or digit, then letters, digits and . _ - [ ]"
MODEL_ALIASES = ("fable", "opus", "sonnet", "haiku")  # as `claude --help` names them
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # what `claude --effort` accepts
# Access modes from the most open to the strictest; a run gets the stricter
# of the agent's and the task's.
STRICTNESS = ("auto", "acceptEdits", "default")
BROWSER_TOOLS = "mcp__claude-in-chrome__*"
# VibeTrack's own tools an agent may always use, whatever its access mode:
# reading the tracker, a note on a task, a new task (saved in Backlog, where
# nothing runs until the owner moves it). The ones that change a task's
# status stay with the access mode.
TRACKER_TOOLS = " ".join(f"mcp__vibetrack__{name}" for name in (
    "list_projects", "list_tasks", "get_task", "create_task", "add_comment"))

ROLE_NOTE = (
    "--- Your role and working rules, set by the user (agent {name}{role}) ---\n"
    "{instructions}\n"
    "--- End of your role and working rules ---"
)
BROWSER_NOTE = (
    "You may use the user's real Chrome browser (the Claude in Chrome tools), "
    "where the user is signed in to their accounts. Open your own new tab and "
    "close the tabs you opened when you are done. Never enter passwords or "
    "payment details. Never submit forms or post anything unless the task "
    "explicitly says to. If a site needs a login, or a permission prompt "
    "appears in Chrome, stop and report it with `RESULT: BLOCKED`."
)

NAMES = (
    "Ada", "Atlas", "Cleo", "Finn", "Hugo", "Iris", "Juno", "Kestrel",
    "Kit", "Lux", "Lyra", "Milo", "Nika", "Nova", "Orion", "Otto",
    "Pax", "Remy", "Rhea", "Sage", "Tess", "Vega", "Wren", "Zane",
)
# The direction an agent works in: how the Agents page, the role gallery and
# the skills of the agent's form are grouped. `general` is the catch-all.
AREAS = (
    ("engineering", "Engineering"),
    ("design", "Design"),
    ("marketing", "Marketing and content"),
    ("product", "Product and research"),
    ("general", "General"),
)
AREA_KEYS = tuple(key for key, _ in AREAS)
AREA_LABELS = dict(AREAS)
DEFAULT_AREA = "general"
# Directions whose work is reports and plans: their tasks open no pull request
# by themselves in a project that delivers by pull request (delivery.way).
NO_PR_AREAS = ("marketing", "product")
_AREA_WORDS = (
    ("design", ("design",)),
    ("marketing", ("market", "seo", "copywrit", "social", "smm", "script", "content", "growth")),
    ("product", ("product", "research", "analyst", "brief", "data ")),
    ("engineering", ("engineer", "develop", "review", "qa", "devops", "architect", "lead", "writer", "security",
                     "debug", "test", "programm")),
)


def guess_area(role: str | None) -> str:
    """The direction a role's title points to ("Backend engineer": engineering),
    for an agent whose direction nobody picked; `general` when it says nothing."""
    text = f"{(role or '').lower()} "
    for area, words in _AREA_WORDS:
        if any(word in text for word in words):
            return area
    return DEFAULT_AREA


def by_area(cards: list[dict], area_of) -> list[dict]:
    """Cards in groups by direction, in the order of `agents.AREAS`; empty
    groups are left out. `area_of` reads a card's direction."""
    groups = []
    for key, label in AREAS:
        found = [c for c in cards if (area_of(c) or DEFAULT_AREA) == key]
        if found:
            groups.append({"key": key, "name": label, "cards": found})
    return groups


COLOR_NAMES = (
    "Violet", "Sky", "Peach", "Pink", "Mint", "Gold", "Blue", "Teal",
    "Red", "Coral", "Amber", "Lime", "Olive", "Forest", "Indigo", "Slate",
)
COLORS = len(COLOR_NAMES)
# How many tasks one agent may work on at once (the To do queue, taskqueue.py).
PARALLEL_MIN, PARALLEL_MAX = 1, 5
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def identity(session_id: str | None) -> dict | None:
    """Name, short id and color class for a session; None without a valid id."""
    if not session_id or not SESSION_ID.fullmatch(session_id):
        return None
    number = int(session_id[:8], 16)
    name = NAMES[number % len(NAMES)]
    return {
        "name": name,
        "initial": name[0],
        "short": session_id[:8],
        "cls": f"tag-{(number // len(NAMES)) % 8}",
        "session": session_id,
    }


def session_exists(session_id: str, cwd: str) -> bool:
    """Can `claude --resume` find this session from `cwd`? Claude Code keeps a
    session under the folder it was started in, so one opened elsewhere cannot
    be continued from the task's repository. The layout of that folder belongs
    to Claude Code: if it changes, this says no and a fresh session starts."""
    found = session_file(session_id, cwd)
    return found is not None and found.is_file()


def session_file(session_id: str, cwd: str) -> Path | None:
    """Where Claude Code keeps a session started in `cwd` (see `session_exists`)."""
    if not SESSION_ID.fullmatch(session_id or ""):
        return None
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        real = str(Path(cwd).resolve())
    except OSError:
        return None
    return config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", real) / f"{session_id}.jsonl"


def copy_session(session_id: str, from_cwd: str, to_cwd: str) -> bool:
    """Make a session started in `from_cwd` resumable from `to_cwd` too (the
    merge queue continues the agent's session in its merge worktree). Best
    effort: False when there is nothing to copy or it cannot be done; the run
    then starts a new session."""
    source, target = session_file(session_id, from_cwd), session_file(session_id, to_cwd)
    if source is None or target is None or not source.is_file():
        return False
    try:
        if target.is_file() and target.stat().st_mtime >= source.stat().st_mtime:
            return True  # the copy went on there already (an earlier round of the same merge)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    except OSError:
        return False
    return True


# ------------------------------------------------------------ agent table


def field(row, name: str, default=None):
    """A column that may be missing: rows from before a migration, or plain
    dicts in tests."""
    return row[name] if row is not None and name in row.keys() else default


def all_agents(conn) -> list:
    """Every agent, the default one first."""
    return conn.execute("SELECT * FROM agents ORDER BY is_default DESC, name COLLATE NOCASE, id").fetchall()


def max_parallel(agent) -> int:
    """Tasks the agent may work on at once; 1 for rows from before the setting."""
    value = field(agent, "max_parallel", 1)
    return value if isinstance(value, int) and PARALLEL_MIN <= value <= PARALLEL_MAX else 1


def get(conn, agent_id):
    if agent_id is None:
        return None
    return conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()


def default(conn):
    return conn.execute("SELECT * FROM agents WHERE is_default = 1 ORDER BY id LIMIT 1").fetchone()


def for_project(conn, project_id: int | None):
    """The agent a project's tasks get when they have none of their own."""
    if project_id is not None:
        row = conn.execute(
            "SELECT a.* FROM projects p JOIN agents a ON a.id = p.agent_id WHERE p.id = ?", (project_id,)
        ).fetchone()
        if row is not None:
            return row
    return default(conn)


def for_task(conn, task):
    """The task's agent, else its project's, else the default agent. None for
    a task assigned to a person: no agent runs it (see actors.py)."""
    if actors.task_human(conn, task) is not None:
        return None
    return get(conn, field(task, "agent_id")) or for_project(conn, field(task, "project_id"))


def stricter(first: str | None, second: str | None) -> str:
    modes = [m if m in STRICTNESS else access.DEFAULT_MODE for m in (first, second)]
    return max(modes, key=STRICTNESS.index)


def union_tools(*lists: str | None) -> str | None:
    """Allow-lists combined without repeats. One non-empty list is returned
    exactly as typed, so a task without an agent tool list runs as before."""
    present = [text.strip() for text in lists if text and text.strip()]
    if len(present) <= 1:
        return present[0] if present else None
    return " ".join(dict.fromkeys(t for text in present for t in access.tokens(text)))


def with_browser_tools(settings: dict) -> dict:
    """Browser is a capability like a sticker: in the stricter access modes the
    browser tools must be on the allow-list, or every call would be refused."""
    if settings["use_browser"] and settings["permission_mode"] in ("acceptEdits", "default"):
        settings["allowed_tools"] = union_tools(settings["allowed_tools"], BROWSER_TOOLS)
    if settings["permission_mode"] in ("acceptEdits", "default"):
        # The tracker's own tools are part of the job in every mode: a Product
        # Owner in Locked reads the tasks and files new ones in Backlog.
        settings["allowed_tools"] = union_tools(settings["allowed_tools"], TRACKER_TOOLS)
    return settings


def plain(task) -> dict:
    """Run settings from the task alone (no agent): how runs worked before."""
    return with_browser_tools({
        "agent": None,
        "model": field(task, "model"),
        "effort": None,
        "permission_mode": field(task, "permission_mode"),
        "allowed_tools": field(task, "allowed_tools"),
        "use_browser": bool(field(task, "use_browser", 0)),
        "instructions": None,
    })


def resolve(conn, task, agent_id: int | None = None) -> dict:
    """The effective settings of a run of `task`. `agent_id` pins the agent
    (the one recorded on the run); otherwise the task's agent is used.

    model: the task's, else the agent's. effort: the agent's. access: the
    stricter of agent and task (a task can only restrict). tools: agent's plus
    task's. browser: on if either turns it on. instructions: the agent's."""
    agent = get(conn, agent_id) or for_task(conn, task)
    if agent is None:
        return plain(task)
    settings = {
        "model": field(task, "model"),
        "permission_mode": field(task, "permission_mode"),
        "allowed_tools": field(task, "allowed_tools"),
        "use_browser": bool(field(task, "use_browser", 0)),
    }
    settings.update({
        "agent": agent,
        "model": settings["model"] or agent["model"],
        "effort": agent["effort"],
        "permission_mode": stricter(agent["permission_mode"], settings["permission_mode"]),
        "allowed_tools": union_tools(agent["allowed_tools"], settings["allowed_tools"]),
        "use_browser": settings["use_browser"] or bool(field(agent, "use_browser", 0)),
        "instructions": (agent["instructions"] or "").strip() or None,
    })
    return with_browser_tools(settings)


def can_change_files(conn, task, agent_id: int | None = None) -> bool:
    """Would a run of `task` by this agent (default: the task's own) be
    allowed to change files? Worked out from the settings the run would get."""
    settings = resolve(conn, task, agent_id)
    return access.can_change_files(settings["permission_mode"], settings["allowed_tools"])


def files_narrowed(conn, task, agent_id: int | None = None) -> bool:
    """`access.files_narrowed` for a run of `task` by this agent (default: the task's own)."""
    settings = resolve(conn, task, agent_id)
    return access.files_narrowed(settings["permission_mode"], settings["allowed_tools"])


def role_note(settings: dict) -> str | None:
    """The agent's working rules as a delimited block for the system prompt."""
    agent = settings.get("agent")
    if not settings.get("instructions") or agent is None:
        return None
    role = f", {json.dumps(agent['role'], ensure_ascii=False)}" if agent["role"] else ""
    return ROLE_NOTE.format(
        name=json.dumps(agent["name"], ensure_ascii=False), role=role, instructions=settings["instructions"]
    )


def face(agent) -> dict | None:
    """Initial, color class and icon of an agent from the table, for its avatar."""
    if agent is None:
        return None
    return avatar(agent["name"], agent["color"], field(agent, "icon"))


# ------------------------------------------------------------------ icons
#
# The avatar an agent can wear instead of its initial. One family: a 24 px
# grid, 1.8 px round strokes in currentColor (the agent's color), and at most
# one small filled accent, so any two icons sit well side by side at 16 px on
# a task card and at 44 px in the gallery. The markup is ours, never user
# input, so templates may output it as is. Order is the picker's order:
# engineering first, then making, then thinking and people.

ICONS = (
    ("code", "Code", '<path d="M8.5 7 3.5 12l5 5M15.5 7l5 5-5 5"/><path d="m13.4 5-2.8 14"/>'),
    ("terminal", "Terminal", '<rect x="3" y="4.5" width="18" height="15" rx="3.5"/><path d="m7.2 9.8 2.8 2.4-2.8 2.4"/><path d="M12.6 15h4.2"/>'),
    ("bug", "Bug hunter", '<rect x="7.5" y="7.8" width="9" height="12" rx="4.5"/><path d="M9.6 7.9a2.4 2.4 0 0 1 4.8 0M12 12.2v7.4M3.8 13.2h3.6M16.6 13.2h3.6M4.8 8.6l2.9 1.6M19.2 8.6l-2.9 1.6M4.8 18.6l2.9-1.6M19.2 18.6l-2.9-1.6"/>'),
    ("gear", "Operations", '<path d="M10.3 3.5h3.4l.5 2.4 1.7 1 2.3-.8 1.7 2.9-1.8 1.6v2.8l1.8 1.6-1.7 2.9-2.3-.8-1.7 1-.5 2.4h-3.4l-.5-2.4-1.7-1-2.3.8-1.7-2.9 1.8-1.6v-2.8L4.1 9l1.7-2.9 2.3.8 1.7-1 .5-2.4Z"/><circle cx="12" cy="12" r="2.6"/>'),
    ("database", "Data", '<ellipse cx="12" cy="6" rx="7" ry="2.8"/><path d="M5 6v12c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8V6M5 12c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8"/>'),
    ("cube", "Building block", '<path d="M12 2.8 20 7.3v9.4l-8 4.5-8-4.5V7.3l8-4.5Z"/><path d="M4 7.3 12 12l8-4.7M12 12v9.2"/>'),
    ("layers", "Architecture", '<path d="m12 3.5 8.5 4.5-8.5 4.5L3.5 8 12 3.5Z"/><path d="m3.5 12 8.5 4.5 8.5-4.5M3.5 16l8.5 4.5 8.5-4.5"/>'),
    ("shield", "Security", '<path d="m12 3 7 3v5.5c0 4.5-3 8-7 9.5-4-1.5-7-5-7-9.5V6l7-3Z"/><path d="m9 12 2.1 2.1L15.2 10"/>'),
    ("key", "Keys", '<circle cx="8" cy="15.5" r="4.5"/><path d="m11.2 12.3 8.3-8.3M16.4 7.4l2.6 2.6M13.9 9.9l2 2"/><circle cx="8" cy="15.5" r="1.3" fill="currentColor" stroke="none"/>'),
    ("pulse", "Monitoring", '<path d="M3 12.5h4l2.5-6.5 5 12.5 2.5-6h4"/>'),
    ("rocket", "Launch", '<path d="M12.4 15.6 8.4 11.6C10.4 6.6 14.4 3.6 20.4 3.6c0 6-3 10-8 12Z"/><path d="M8.4 11.6H5l2.4-3.4h3.8M12.4 15.6V19l3.4-2.4v-3.8M6.6 17.4c-1 .6-1.9 2.1-1.9 2.1s1.5-.9 2.1-1.9"/><circle cx="15.6" cy="8.4" r="1.5" fill="currentColor" stroke="none"/>'),
    ("bolt", "Fast", '<path d="M13 2.8 5 13.6h6.2l-1 7.6L18.4 10.2h-6.2l.8-7.4Z"/>'),
    ("flask", "Experiments", '<path d="M9.6 3.5h4.8M10.2 3.5v5.6L5 18.2a1.9 1.9 0 0 0 1.7 2.8h10.6a1.9 1.9 0 0 0 1.7-2.8l-5.2-9.1V3.5"/><path d="M7.4 15h9.2"/><circle cx="10.6" cy="18" r="1.1" fill="currentColor" stroke="none"/>'),
    ("mobile", "Mobile", '<rect x="6.8" y="2.8" width="10.4" height="18.4" rx="2.8"/><path d="M10.5 17.8h3"/>'),
    ("brush", "Design", '<path d="M20.2 3.8c-3.6 1.5-8.1 6-9.6 8.6l2 2c2.6-1.5 7.1-6 7.6-10.6Z"/><path d="M10.6 12.4c-2 0-3.6 1.6-3.6 3.6 0 1.4-1 2.5-2.4 2.5 1 1.5 3 2.1 4.6 2.1 2.5 0 4-1.8 4-3.7"/>'),
    ("pen", "Writing", '<path d="m12 3.2 6 6.6-2.4 8.2H8.4L6 9.8l6-6.6Z"/><path d="M12 3.2v7.3M8.4 21h7.2"/><circle cx="12" cy="12" r="1.6" fill="currentColor" stroke="none"/>'),
    ("book", "Docs", '<path d="M3.8 5.6C6.4 4 9.4 4 12 6c2.6-2 5.6-2 8.2-.4v13.3c-2.6-1.5-5.6-1.5-8.2.5-2.6-2-5.6-2-8.2-.5V5.6Z"/><path d="M12 6v13.4"/>'),
    ("megaphone", "Marketing", '<path d="M4 10v4a1 1 0 0 0 1 1h2.2l8.8 4.4V4.6L7.2 9H5a1 1 0 0 0-1 1Z"/><path d="m7.6 15.2 1 4.8h2.4l-.7-3.7M19.2 9.4a3.6 3.6 0 0 1 0 5.2"/>'),
    ("chat", "Support", '<path d="M20 11.5c0 4-3.6 7-8 7-1.2 0-2.3-.2-3.3-.6L4 19.5l1.3-3.6C4.5 14.6 4 13.1 4 11.5c0-4 3.6-7 8-7s8 3 8 7Z"/><circle cx="8.6" cy="11.6" r="1" fill="currentColor" stroke="none"/><circle cx="12" cy="11.6" r="1" fill="currentColor" stroke="none"/><circle cx="15.4" cy="11.6" r="1" fill="currentColor" stroke="none"/>'),
    ("globe", "Web", '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.3 2.3 3.4 5.2 3.4 8.5s-1.1 6.2-3.4 8.5c-2.3-2.3-3.4-5.2-3.4-8.5s1.1-6.2 3.4-8.5Z"/>'),
    ("search", "Research", '<circle cx="10.5" cy="10.5" r="6.2"/><path d="m15.2 15.2 5 5M7.6 9.2a3.2 3.2 0 0 1 2.4-2"/>'),
    ("chart", "Analytics", '<path d="M4 3.8V20h16.2"/><path d="m7.6 15.2 3.6-4.2 3 2.6 5-6.4"/><circle cx="19.2" cy="7.2" r="1.5" fill="currentColor" stroke="none"/>'),
    ("eye", "Review", '<path d="M2.6 12S6 5.6 12 5.6 21.4 12 21.4 12 18 18.4 12 18.4 2.6 12 2.6 12Z"/><circle cx="12" cy="12" r="3.2"/><circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>'),
    ("target", "Goals", '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.6"/><circle cx="12" cy="12" r="1.5" fill="currentColor" stroke="none"/>'),
    ("compass", "Navigator", '<circle cx="12" cy="12" r="8.5"/><path d="m15.6 8.4-2.1 5.1-5.1 2.1 2.1-5.1 5.1-2.1Z"/><circle cx="12" cy="12" r="1" fill="currentColor" stroke="none"/>'),
    ("spark", "Ideas", '<path d="M11 4.5c.7 4.1 3.4 6.8 7.5 7.5-4.1.7-6.8 3.4-7.5 7.5-.7-4.1-3.4-6.8-7.5-7.5 4.1-.7 6.8-3.4 7.5-7.5Z"/><path d="M18.6 2.8v3.6M16.8 4.6h3.6"/>'),
    ("leaf", "Cleanup", '<path d="M5.2 19.6C4.4 11 9.6 4.6 20 4.6c0 10.4-6.4 15.6-14.8 15"/><path d="M5.2 19.6c2.8-4 6-7 10-9.2"/>'),
    ("crown", "Lead", '<path d="m4 8.2 4.2 4 3.8-6.2 3.8 6.2 4.2-4-1.6 9.8H5.6L4 8.2Z"/><path d="M6 20.6h12"/><circle cx="12" cy="13.6" r="1.2" fill="currentColor" stroke="none"/>'),
)
ICON_KEYS = frozenset(key for key, _, _ in ICONS)
ICON_MARKUP = {key: markup for key, _, markup in ICONS}


def avatar(name: str | None, color, icon: str | None = None) -> dict:
    """What an avatar needs: the name it stands for, its initial, its color
    class and its icon (None shows the initial). An unknown icon (one removed
    from the set) falls back to the initial instead of an empty circle."""
    name = name or "Claude"
    try:
        color = int(color or 0) % COLORS
    except (TypeError, ValueError):
        color = 0
    return {"name": name, "initial": name[:1].upper(), "cls": f"tag-{color}",
            "icon": icon if icon in ICON_KEYS else None}
