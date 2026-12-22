"""Read-side of the dashboard: queries for the pages and value formatting.

Nothing here writes to the database.
"""

import re
import shlex
from datetime import datetime
from pathlib import Path

from urllib.parse import quote

from markupsafe import Markup

from vibetrack import (
    access, actors, agents, attachments, connections, db, delivery, folders, guide, mergequeue, paths, plans, repolock, reviews,
    prhost, runchanges, runfiles, runner,
    queries, servers, store, taskqueue, trust, usage,
)
from vibetrack.web import markdown

HEARTBEAT_STALE_SEC = 90
STRIP_RUNS = 7
FEED_PAGE = 30
SUMMARY_PREVIEW = 600
# The board shows only the latest few closed cards; the rest is on the closed list.
CLOSED_LIMIT = 8
CLOSED_PAGE = 50
CLOSED_STATUSES = store.CLOSED_STATUSES
GROUPS = (
    ("backlog", "Backlog"),
    ("todo", "To do"),
    ("in_progress", "In progress"),
    ("blocked", "Blocked"),
    ("review", "Review"),
    ("done", "Done"),
    ("canceled", "Canceled"),
)
STATUS_LABELS = dict(GROUPS)
RUN_LABELS = {
    "ok": "ok", "running": "running", "queued": "queued", "failed": "failed",
    "timeout": "timed out", "interrupted": "interrupted", "blocked": "blocked", "cancelled": "stopped",
    "limited": "usage limit",
}


# ------------------------------------------------------------- formatting


def abs_time(epoch: int | None) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M") if epoch else ""


def clock_time(epoch: int | None, now: int | None = None) -> str:
    """A moment as a person says it: `20:50` today, `tomorrow 08:15`, else the date."""
    if not epoch:
        return ""
    moment = datetime.fromtimestamp(epoch)
    today = datetime.fromtimestamp(db.now() if now is None else now).date()
    days = (moment.date() - today).days
    clock = moment.strftime("%H:%M")
    if days == 0:
        return clock
    if days == 1:
        return f"tomorrow {clock}"
    return f"{moment:%b} {moment.day} {clock}"


def rel_time(epoch: int | None, now: int | None = None) -> str:
    if not epoch:
        return "never"
    now = db.now() if now is None else now
    diff = epoch - now
    span = abs(diff)
    if span < 60:
        return "in <1m" if diff > 0 else "just now"
    if span < 3600:
        text = f"{span // 60}m"
    elif span < 86400:
        text = f"{span // 3600}h"
    else:
        text = f"{span // 86400}d"
    return f"in {text}" if diff > 0 else f"{text} ago"


def upcoming_time(epoch: int | None) -> str:
    """For a moment that should be in the future: once it has passed, the
    scheduler picks it up on its next tick."""
    if epoch and epoch <= db.now():
        return "due now"
    return rel_time(epoch)


def duration(seconds: int | None) -> str:
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def tilde(path: str | None) -> str:
    """`/Users/me/code/x` as `~/code/x`, for display only."""
    if not path:
        return ""
    home = str(paths.user_home())
    if path == home:
        return "~"
    return "~" + path[len(home):] if path.startswith(home + "/") else path


def process_name(process: dict) -> str:
    """A short program name keeps command arguments out of the main process list."""
    command = process.get("command") or ""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    if not words:
        return "Program"
    program = Path(words[0]).name.lower()
    if any(Path(word).name == "mcp-remote" for word in words[:4]):
        return "MCP connector"
    if program.startswith("claude"):
        return "Claude Code"
    if program.startswith("next"):
        return "Next.js server"
    runtime = ("Node.js" if program in ("node", "nodejs", "npm", "npx", "pnpm", "yarn", "bun")
               else "Python" if program.startswith("python") or program == "uv" else None)
    if runtime:
        return runtime + (" server" if process.get("ports") else " program")
    return Path(words[0]).name[:60]


def process_command(command: str) -> str:
    """The details can show a command, but never its recognizable credential arguments or headers."""
    command = trust.mask(command)
    value = r'''(?:"[^"]*"|'[^']*'|[^\s'\"]+)'''
    secret = r"[\w-]*(?:password|passwd|secret|token|api[-_]?key)[\w-]*"
    command = re.sub(r"(--" + secret + r"(?:\s+|=))" + value, r"\1***", command, flags=re.I)
    return re.sub(r"(\b" + secret + r"\s*:\s*)" + value, r"\1***", command, flags=re.I)


def repo_option(repo) -> str:
    """Keep local paths out of the selected repository's short label."""
    name = Path(repo["path"]).name or repo["path"]
    label = repo["label"]
    return f"{label} · {name}" if label and label != name else name


def run_state(run) -> str:
    """What to show for a run: its status, except that a run which exited
    cleanly but whose agent reported it could not do the work is `blocked`."""
    if run["status"] == "ok" and run["outcome"] == "blocked":
        return "blocked"
    return run["status"]


def run_label(status: str) -> str:
    return RUN_LABELS.get(status, status)


MERGE_LABELS = {"merge_conflict": "resolving merge conflict", "merge_checks": "fixing failed checks",
                "merge_return": "fixing a failed merge", "pr_fix": "fixing failed pull request checks"}


def trigger_label(run) -> str:
    purpose = agents.field(run, "purpose")
    if purpose in MERGE_LABELS:
        return MERGE_LABELS[purpose]
    resumed = "resume_session" in run.keys() and run["resume_session"]
    if run["trigger"] == "review":
        return "review"
    if run["trigger"] == "limit":
        return "continued after the usage limit"
    if run["trigger"] == "retry" and resumed:
        return "resumed after restart"
    if agents.field(run, "message"):
        return "your reply"
    if run["trigger"] == "manual" and resumed:
        return "continued"
    if run["trigger"] == "retry":
        return f"retry {run['attempt']}/{runner.MAX_ATTEMPTS}"
    return {"schedule": "scheduled", "catchup": "catch-up", "manual": "manual", "review": "review"}.get(
        run["trigger"], run["trigger"]
    )


def run_time(run) -> int | None:
    """The moment that best describes a run: when it finished, else started, else queued."""
    return run["finished_at"] or run["started_at"] or run["queued_at"]


def run_duration(run) -> str:
    if not run["started_at"]:
        return ""
    return duration((run["finished_at"] or db.now()) - run["started_at"])


def task_ref(row, key_field: str = "key", number_field: str = "number") -> str:
    return store.ref_text(row[key_field], row[number_field])


def short(text: str | None, limit: int = SUMMARY_PREVIEW) -> tuple[str, bool]:
    text = (text or "").strip()
    return (text, False) if len(text) <= limit else (text[:limit].rstrip() + "…", True)


TAG_COLORS = 8
KNOWN_TAGS = ("backend", "frontend", "service", "landing", "mobile", "infra", "docs", "shared")


def tag_class(label: str | None) -> str:
    """A stable color class for a repository label, so `backend` looks the
    same everywhere. Known roles get fixed colors, others one by their text."""
    name = (label or "").strip().lower()
    if name in KNOWN_TAGS:
        return f"tag-{KNOWN_TAGS.index(name)}"
    return f"tag-{sum(name.encode()) % TAG_COLORS}"


def session_ref(session_id: str | None) -> dict | None:
    """A Claude Code session as the agent's working notebook: shown only as a
    short code ("session 3a11b2c4") for resuming it in a terminal."""
    who = agents.identity(session_id)
    return {"short": who["short"], "session": who["session"]} if who else None


def run_agent(run) -> dict | None:
    """Who is on a run: the agent (the "person"), with its color and initial.
    The session is only an attribute (`short`/`session`), never a name."""
    if run is None:
        return None
    name = agents.field(run, "agent_name") or "Claude"
    session = session_ref(agents.field(run, "session_id") or agents.field(run, "resume_session"))
    return {
        "name": name,
        "agent": name,
        "initial": name[:1].upper(),
        "cls": f"tag-{agents.field(run, 'agent_color', 0) or 0}",
        "icon": agents.avatar(name, 0, agents.field(run, "agent_icon"))["icon"],
        "short": session["short"] if session else None,
        "session": session["session"] if session else None,
        "continued": bool(agents.field(run, "resume_session"))
        and agents.field(run, "resume_session") == agents.field(run, "session_id"),
    }


def claude_session(session_id: str | None) -> dict | None:
    """An interactive Claude Code session that took a task through MCP: it
    has no VibeTrack agent, so it is simply "Claude" plus its session code."""
    session = session_ref(session_id)
    if session is None:
        return None
    return {"name": "Claude", "agent": "Claude", "initial": "C", "cls": "tag-0", **session, "continued": False}


MODE_LABELS = {key: label for key, label, _ in access.MODES}
TASK_MODE_LABELS = {"auto": "Same as agent", "acceptEdits": "Edits only", "default": "Locked"}


def tool_labels(allowed_tools: str | None) -> list[dict]:
    """An allow-list as stickers: known ones by name, the rest as typed."""
    checked, custom = access.split(allowed_tools)
    out = [{"label": label, "connector": key.startswith("mcp:")}
           for key, label, _ in access.options() if key in checked]
    return out + [{"label": token, "connector": True} for token in access.tokens(custom)]


def icon_svg(key: str | None) -> Markup:
    """An agent icon as inline SVG; empty for no icon or an unknown one. The
    markup comes from `agents.ICONS`, never from user input."""
    inner = agents.ICON_MARKUP.get(key or "")
    if inner is None:
        return Markup("")
    return Markup(
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
        f"{inner}</svg>"
    )


FILTERS = {
    "process_name": process_name,
    "process_command": process_command,
    "icon_svg": icon_svg,
    "avatar": agents.avatar,
    "without_verdict": lambda text: runner.split_verdict(text)[1],
    "agent": claude_session,
    "run_agent": run_agent,
    "agent_face": agents.face,
    "person_face": actors.face,
    "assignee_face": lambda task: assignee_face(task),  # defined below
    "mode_label": lambda m: MODE_LABELS.get(m, m),
    "task_mode_label": lambda m: TASK_MODE_LABELS.get(m, m),
    "tool_labels": tool_labels,
    "tag_class": tag_class,
    "run_state": run_state,
    "markdown": markdown.render,
    "filesize": attachments.size_label,
    "abs_time": abs_time,
    "clock_time": clock_time,
    "rel_time": rel_time,
    "upcoming_time": upcoming_time,
    "duration": duration,
    "tilde": tilde,
    "repo_option": repo_option,
    "run_label": run_label,
    "trigger_label": trigger_label,
    "run_time": run_time,
    "run_duration": run_duration,
    "status_label": lambda s: STATUS_LABELS.get(s, s),
    "priority_label": store.priority_label,
    "due_label": store.due_label,
}


# ---------------------------------------------------------------- queries


def scheduler_state(conn) -> dict:
    heartbeat = int(db.get_meta(conn, "daemon_heartbeat") or 0)
    age = db.now() - heartbeat if heartbeat else None
    return {
        "alive": bool(heartbeat) and age < HEARTBEAT_STALE_SEC,
        "heartbeat": heartbeat or None,
        "usage": usage.load(conn),
    }


def projects(conn) -> list:
    return queries.projects(conn)


TABS = {
    "once": {
        "where": f"t.kind = 'once' AND t.status IN {queries.OPEN}",
        "page": "/tasks", "partial": "/partials/tasks", "sync": "#task-board", "noun": "open",
    },
    "recurring": {
        "where": "t.kind = 'recurring'",
        "page": "/recurring", "partial": "/partials/recurring", "sync": "#recurring", "noun": "recurring",
    },
}


def project_tabs(conn, kind: str) -> dict:
    """The project tab bar of a list page: every project with its task count."""
    spec = TABS[kind]
    rows = queries.project_tab_counts(conn, spec["where"])
    return {**spec, "projects": rows, "total": sum(row["n"] for row in rows)}


def repos(conn, project_id: int) -> list:
    return queries.repos(conn, project_id)


def recent_runs(conn, task_id: int, limit: int = STRIP_RUNS) -> list:
    return queries.recent_runs(conn, task_id, limit)


def worker(conn, task, runs) -> dict | None:
    """Who took or finished the task. Background runs record their session as
    the task's claimed session too, so look that session up among the task's
    runs first: then it is the run's agent ("Backend"). Only a session no run
    knows (an interactive Claude Code session via MCP) is shown as "Claude"."""
    session = agents.field(task, "claimed_session")
    if not session:
        return None
    run = next((r for r in runs if r["session_id"] == session), None)
    if run is None:
        run = queries.run_of_session(conn, task["id"], session)
    return run_agent(run) if run is not None else claude_session(session)


def overdue(task, now: int | None = None) -> bool:
    """A one-off task past its due date that is not closed yet."""
    due = agents.field(task, "due_at")
    return (bool(due) and task["kind"] == "once" and task["status"] not in CLOSED_STATUSES
            and due < (db.now() if now is None else now))


def with_runs(conn, task) -> dict:
    runs = recent_runs(conn, task["id"])
    active = next((r for r in runs if r["status"] in db.ACTIVE), None)
    last = runs[0] if runs else None
    # In progress, and the last run stopped on the usage limit: the task waits
    # for it to reset and the scheduler then continues it (see taskqueue.py).
    waits_for_limit = (task["kind"] == "once" and task["status"] == "in_progress" and active is None
                       and last is not None and last["status"] == "limited")
    return {
        "overdue": overdue(task),
        "limit_until": taskqueue.run_limit_until(conn, last) if waits_for_limit else None,
        # the refs it waits for: dependencies not closed yet
        "waits": store.open_dependencies(conn, task["id"]) if agents.field(task, "open_deps") else [],
        "task": task,
        "ref": task_ref(task),
        "runs": runs,
        "strip": list(reversed(runs)),
        "last": runs[0] if runs else None,
        "active": active,
        "worker": worker(conn, task, runs),
        "overlaps": [],
    }


def recurring(conn) -> list[dict]:
    return [with_runs(conn, row) for row in queries.recurring_tasks(conn)]


def recurring_one(conn, task_id: int) -> dict | None:
    row = queries.task_view(conn, task_id)
    return with_runs(conn, row) if row else None


def project_by_key(conn, key: str | None):
    if not key:
        return None
    return queries.project_by_key(conn, key)


def once_group(conn, status: str, project_id: int | None = None, top: bool = False,
               overlapping: dict | None = None) -> dict:
    """One lane of the board. `top`: only top-level tasks, no subtasks.
    `overlapping`: `runchanges.overlaps`, which asks git, when the caller has it."""
    count = queries.lane_count(conn, status, project_id, top)
    # To do is the queue: in the order agents take it, each card with its
    # place in the queue or what it waits for; see `queries.lane_tasks` for the rest.
    rows = queries.lane_tasks(conn, status, project_id, top, CLOSED_LIMIT)
    items = [with_runs(conn, row) for row in rows]
    if status in ("todo", "in_progress", "blocked", "review") and len(items) > 0:
        # files that other unmerged branches change too (worked out now, see runchanges.overlaps)
        overlapping = runchanges.overlaps(conn) if overlapping is None else overlapping
        for item in items:
            item["overlaps"] = overlapping.get(item["task"]["id"], [])
    if status in ("todo", "in_progress", "review") and items:
        # a task on its way into main says so, with the step and the attempt
        merging = queries.merging_items(conn)
        for item in items:
            row = merging.get(item["task"]["id"])
            item["merge"] = {"status": row["status"], "text": mergequeue.describe(conn, row)} if row else None
    if status in ("todo", "in_progress", "blocked", "review", "done") and items:
        # a task with a live or failed pull request, or a merged one's deploy, gets a small chip (one query for the lane)
        chips = delivery.chips(conn, [item["task"]["id"] for item in items])
        for item in items:
            item["pr"] = chips.get(item["task"]["id"])
    if status == "blocked":
        for item in items:
            item["blocked"] = blocked_info(conn, item["task"])
    pause = None
    if status == "todo" and items:
        planned = taskqueue.plan(conn, taskqueue.workers_now(conn))
        pause = planned["pause"]
        by_task = {e["task_id"]: e for e in planned["entries"]}
        for item in items:
            entry = by_task.get(item["task"]["id"])
            if entry is not None:
                item["queue"] = {**entry, "text": taskqueue.describe(entry)}
    return {
        "status": status,
        "label": STATUS_LABELS[status],
        "count": count,
        "tasks": items,
        "pause": pause,
    }


def blocked_info(conn, task) -> dict:
    """What a Blocked task shows: the agent's reason, and who it is escalated
    to (`actors.escalation`) as a name, a kind and an avatar."""
    who = actors.escalation(conn, task)
    if who is None:
        face = None
    elif who["kind"] == "human":
        face = actors.face(who)
    else:
        agent = actors.agent_of(conn, who["id"])
        face = {**agents.avatar(who["name"], agent["color"] if agent else 0,
                                agents.field(agent, "icon")), "human": False}
    return {"reason": agents.field(task, "blocked_reason"), "to": who, "face": face}


def refused_info(conn, detail: dict) -> dict | None:
    """What the task's last run was refused (the safety check of the Auto mode,
    or a tool nothing allows), for the Blocked panel: the run, the actions as
    readable lines (secrets hidden), and either the exact text Allow would add
    to the project's trusted actions or why trusted actions cannot help that
    run (`store.refusal_limit`). None when it was refused nothing."""
    last = detail.get("last")
    lines = trust.loads(agents.field(last, "refused")) if last is not None else []
    if not lines:
        return None
    task = detail["task"]
    limit = store.refusal_limit(conn, task, last)
    current = store.get_project(conn, task["project_id"])["trust"] if limit is None else None
    return {"run_id": last["id"], "agent_id": agents.field(last, "agent_id"),
            "lines": [trust.mask(line) for line in lines], "limit": limit,
            "adds": trust.addition(current, lines) if limit is None else ""}


def closed_list(conn, status: str, project_id: int | None = None, page: int = 1) -> dict:
    """Every Done (or Canceled) task, newest first, one page at a time."""
    count = queries.lane_count(conn, status, project_id, False)
    pages = max(1, -(-count // CLOSED_PAGE))
    page = min(max(page, 1), pages)
    rows = queries.closed_page(conn, status, project_id, CLOSED_PAGE, (page - 1) * CLOSED_PAGE)
    return {
        "status": status, "label": STATUS_LABELS[status], "count": count, "page": page, "pages": pages,
        "first": (page - 1) * CLOSED_PAGE + 1 if count else 0, "last": (page - 1) * CLOSED_PAGE + len(rows),
        "tasks": [{"task": row, "ref": task_ref(row)} for row in rows],
    }


def once_groups(conn, project_id: int | None = None, top: bool = False) -> list[dict]:
    # The scheduler can move a task while the board is rendered.
    with conn:
        queries.begin(conn)
        overlapping = runchanges.overlaps(conn)  # the same for every lane
        return [once_group(conn, status, project_id, top, overlapping) for status, _ in GROUPS]


def project_cards(conn) -> list[dict]:
    cards = []
    every_agent = agents.all_agents(conn)
    people = actors.people(conn)
    agent_actor = agent_choices(conn)["agent_actor"]
    choices = escalation_choices(conn)
    for project in projects(conn):
        counts = queries.project_counts(conn, project["id"])
        runs = queries.project_recent_runs(conn, project["id"], 4)
        working = queries.project_working_runs(conn, project["id"])
        cards.append({
            "todo": counts["todo"] or 0,
            "in_progress": counts["in_progress"] or 0,
            "blocked": counts["blocked"] or 0,
            "review": counts["review"] or 0,
            "done": counts["done"] or 0,
            "scheduled": counts["scheduled"] or 0,
            "recent": [{"run": r, "ref": store.ref_text(project["key"], r["tnum"])} for r in runs],
            "working": working,
            "project": project,
            "repos": [
                {"repo": r, "exists": Path(r["path"]).is_dir(), "git": is_git_repo(r["path"]),
                 "link": folders.web_url(r["url"])}
                for r in repos(conn, project["id"])
            ],
            "recurring": counts["recurring"] or 0,
            "open": counts["open"] or 0,
            "agent": agents.for_project(conn, project["id"]),
            "agents": every_agent,
            "reviewer": actors.get(conn, project["reviewer_id"]),
            "people": people,
            "agent_actor": agent_actor,
            "escalate_choices": choices,
            "escalate": actors.get(conn, project["escalate_to"]),
            "escalate_owner": actors.owner(conn),
            "guide": guide.view(conn, project),
        })
    return cards


def is_git_repo(path: str) -> bool:
    """For the warning on a project's card: runs need a git repository (they
    work in a worktree of it). A folder inside a repository counts. No git
    command here: the page is drawn often; `worktree.locate` decides at run time."""
    try:
        folder = Path(path).resolve()
        return any((p / ".git").exists() for p in (folder, *folder.parents))
    except OSError:
        return False


def delivery_view(conn, project_id: int, readiness: dict | None = None) -> dict:
    """The Delivery panel of a project: `delivery.readiness` (local git and the
    connections file, no network), what to call the request: "pull
    request", "merge request", or both when the folders are on different or
    unknown providers, and the check after a deploy (`verify`, `verify_how`)."""
    found = readiness or delivery.readiness(conn, project_id)
    kinds = {r["provider"] for r in found["repos"] if r["provider"]}
    word = prhost.WORDS[next(iter(kinds))] if len(kinds) == 1 else "pull or merge request"
    project = store.get_project(conn, project_id)
    # the look at the live system after a deploy (deploys.py)
    return {**found, "word": word, "verify": bool(project["verify_deploy"]), "verify_how": project["verify_how"] or "",
            "verify_max": store.VERIFY_HOW_MAX}


def project_way(conn, project_id: int) -> str:
    """"pr" or "local": how a project's tasks go unless a task says otherwise (for the task form)."""
    try:
        return delivery.project_delivery(store.get_project(conn, project_id))
    except store.NotFound:
        return "local"  # deleted in another tab: the form comes back with its error, and the typed text


def connections_ctx(conn) -> dict:
    """The Connections page: every host with its state (no network), and how to get a token."""
    saved = servers.listing(conn)
    return {"conns": connections.listing(delivery.project_hosts(conn)), "howto": connections.HOWTO,
            "token_page": connections.token_page,
            # servers agents may work on (servers.py): the saved ones, the hosts of the SSH config, the choices
            "servers": saved, "ssh_hosts": servers.ssh_hosts(), "server_may": servers.MAY,
            "ssh_keys": servers.ssh_keys(), "kube_configs": servers.kube_configs(), "server_kinds": servers.KINDS, "sources": servers.SOURCES, "databases": servers.databases(conn), "db_kinds": servers.DB_KINDS,
            "server_projects": servers.projects(conn)}


def project_card(conn, project_id: int) -> dict | None:
    return next((c for c in project_cards(conn) if c["project"]["id"] == project_id), None)


def task_files(conn, task_id: int) -> list[dict]:
    files = []
    for a in attachments.rows(conn, task_id):
        archived = bool(a["archived_at"])
        original = a["original_size"]
        files.append({
            "id": a["id"],
            "name": a["name"],
            "url": f"/attachments/{a['id']}/{quote(a['name'])}",
            # an archived file shows its preview, if it has one
            "image": a["mime"] in attachments.IMAGE_TYPES and (not archived or bool(a["thumb"])),
            "ext": (a["name"].rpartition(".")[2] if "." in a["name"] else "file")[:5].lower(),
            "size": attachments.size_label(a["size"]),
            # what was sent, when the stored file is smaller (an image made smaller)
            "was": attachments.size_label(original) if original and original > a["size"] else None,
            "archived": archived,
            "kept_days": a["kept_days"],
        })
    return files


def task_detail(conn, task_id: int) -> dict | None:
    row = queries.task_view(conn, task_id)
    if row is None:
        return None
    detail = with_runs(conn, row)
    project_repos = repos(conn, row["project_id"])
    run_repo = next((r for r in project_repos if r["id"] == row["repo_id"]), None)
    run_repo = run_repo or (project_repos[0] if project_repos else None)
    detail.update({
        "repo_count": len(project_repos),
        "agent": agents.get(conn, row["eff_agent_id"]),
        # a person the task is assigned to: they move it by hand, nothing runs it
        "person": actors.get(conn, row["assignee_id"]) if row["assignee_kind"] == "human" else None,
        **agent_choices(conn),
        "repos": project_repos,
        "run_repo": run_repo,
        "prompt_long": len(row["prompt"]) > 800 or row["prompt"].count("\n") > 14,
        "files": task_files(conn, task_id),
        "copy_command": (
            claude_line(run_repo["path"], row["prompt"] + attachments.prompt_note(conn, task_id))
            if run_repo else None
        ),
        # Hands the task to a session that has the VibeTrack MCP server: it
        # reads the prompt itself and marks the task done when finished.
        "claude_command": (
            claude_line(run_repo["path"], f"Take VibeTrack task {detail['ref']} and complete it.")
            if run_repo else None
        ),
    })
    detail.update(reviewer_info(conn, row))
    detail["review"] = review(conn, detail)
    detail["epic"] = plans.view(conn, row)
    detail["blocked"] = blocked_info(conn, row) if row["kind"] == "once" and row["status"] == "blocked" else None
    if detail["blocked"] is not None:
        detail["blocked"]["refused"] = refused_info(conn, detail)
    detail.update(task_plan(conn, row))
    # its agent may not change files: who may take it over (Hand over, in the composer)
    detail["handover"] = store.handover(conn, row)
    # a finished step can be continued in a new task for another agent (store.continue_task)
    detail["continue_agents"] = (agents.all_agents(conn) if row["kind"] == "once" and row["status"] in ("review", "done")
                                 else None)
    # the task's pull (or merge) request, see delivery.as_dict; None when it has none
    detail["pull_request"] = delivery.for_task(conn, task_id) if row["kind"] == "once" else None
    # which way its result goes and why ("pull request: project setting", ...), see delivery.way
    detail["delivery_way"] = delivery.way(conn, store.get_task(conn, task_id))
    # the merge requests that carry its unit's work in each repository, with where each one stands
    detail["merge_request_tasks"] = delivery.merge_request_tasks(conn, store.get_task(conn, task_id))
    return detail


def reviewer_info(conn, row) -> dict:
    """Who reviews the task (the effective reviewer and where that comes
    from), the verdicts so far, and what the reviewer picker needs."""
    explicit = reviews.explicit(conn, row)
    effective = explicit or actors.owner(conn)
    if row["reviewer_id"] is not None and explicit is not None:
        source = "task"
    elif explicit is not None:
        source = "project"
    else:
        source = "owner"
    verdicts = [{"review": r, "face": reviews.face(r), "label": reviews.VERDICT_LABELS[r["verdict"]]}
                for r in reviews.history(conn, row["id"])]
    return {
        "reviewer": effective,
        "reviewer_source": source,
        "reviewer_face": (reviews.face({"who": effective["name"], "who_kind": effective["kind"],
                                        **reviewer_look(conn, effective)}) if effective else None),
        "reviewer_selected": row["reviewer_id"] or "",
        "verdicts": verdicts,
    }


def reviewer_look(conn, actor) -> dict:
    agent = actors.agent_of(conn, actor["id"]) if actor is not None and actor["kind"] == "agent" else None
    return {"who_color": agent["color"] if agent else 0, "who_icon": agent["icon"] if agent else None}


def related(rows) -> list[dict]:
    return [{"task": r, "ref": task_ref(r), "overdue": overdue(r)} for r in rows]


def task_plan(conn, row) -> dict:
    """The parent, subtasks (with how many are done), dependencies and the
    tasks waiting for this one, for the task page."""
    parent = queries.task_with_key(conn, row["parent_id"]) if row["parent_id"] else None
    subs = related(store.subtasks(conn, row["id"]))
    done = sum(1 for s in subs if s["task"]["status"] == "done")
    return {
        "parent": {"task": parent, "ref": task_ref(parent)} if parent else None,
        "subtasks": subs,
        "progress": {"done": done, "total": len(subs),
                     "percent": round(100 * done / len(subs)) if subs else 0},
        "deps": [{**d, "open": d["task"]["status"] not in CLOSED_STATUSES}
                 for d in related(store.dependencies(conn, row["id"]))],
        "dependents": related(store.dependents(conn, row["id"])),
        # what "Task it waits for" offers: open one-off tasks of the project, newest first
        "dep_choices": related(store.dependency_choices(conn, row)),
    }


def claude_line(folder: str, prompt: str) -> str:
    """A shell line that starts Claude in `folder` with `prompt`. The `--`
    ends the options, so a prompt such as `--dangerously-skip-permissions`
    (task text can come from an MCP session) stays a prompt, never a flag."""
    return f"cd {shlex.quote(folder)} && claude -- {shlex.quote(prompt)}"


VIBETRACK = {"name": "VibeTrack", "agent": "VibeTrack", "initial": "V", "cls": "tag-0", "short": None,
             "session": None, "continued": False}
CLAUDE = {"name": "Claude", "agent": "Claude", "initial": "C", "cls": "tag-0", "short": None,
          "session": None, "continued": False}


def diff_lines(text: str) -> list[tuple[str, str]]:
    """A unified diff as (css class, line) pairs, for the template to escape
    and colour. Inside a hunk a line is an addition or a removal by its first
    character, whatever follows (a removed line `-- x` is not a file header)."""
    lines, in_hunk = [], False
    for line in text.removesuffix("\n").split("\n"):
        if line.startswith("diff --git"):
            in_hunk, kind = False, "d-head"
        elif line.startswith("@@"):
            in_hunk, kind = True, "d-hunk"
        elif in_hunk and line[:1] == "+":
            kind = "d-add"
        elif in_hunk and line[:1] == "-":
            kind = "d-del"
        elif in_hunk:
            kind = "d-ctx"
        elif line.startswith("+++") or line.startswith("---"):
            kind = "d-file"
        else:
            kind = "d-meta"
        lines.append((kind, line))
    return lines


def run_changes(conn, task_id: int) -> dict | None:
    """What the latest run with a worktree changed: the files with their
    +/- counts and the diff as classified lines. None if no run of the task
    has a worktree."""
    run = runchanges.latest_run(conn, task_id)
    if run is None:
        return None
    found = runchanges.inspect(conn, run)
    changes = found["changes"]
    found["lines"] = diff_lines(changes.diff) if changes is not None and changes.diff else []
    found["hidden"] = max(0, changes.count - len(changes.files)) if changes is not None else 0
    found["overlaps"] = runchanges.overlaps(conn).get(task_id, [])
    return found


def review(conn, detail: dict) -> dict | None:
    """What a task in Review shows at the top of its page: the latest run
    (its state, agent and result), or the summary an interactive Claude Code
    session handed in through MCP, whichever came last; and, if the agent
    worked in a git worktree, what it changed there."""
    task = detail["task"]
    if task["kind"] == "once" and task["status"] == "done" and not detail["active"]:
        return closed_unmerged(conn, detail)
    if task["kind"] != "once" or task["status"] != "review":
        return None
    found = review_summary(conn, detail)
    # a queued or running run is still at work in its worktree
    found["changes"] = None if detail["active"] else run_changes(conn, task["id"])
    found["merge"] = merge_state(conn, task["id"], found["changes"])
    # Approve would be refused while the changes sit on the run's branch: the panel offers Accept there
    found["must_accept"] = bool(found["changes"]) and runchanges.must_accept(conn, task["id"])
    return found


def closed_unmerged(conn, detail: dict) -> dict | None:
    """A Done task whose latest run has changes that were never merged (closed
    by hand before Accept was asked for, see runchanges.before_done): the
    Review panel's changes with Accept and Discard, the way back. Git is read
    only when the database cannot tell that nothing is left (`unmerged_run`);
    once Accept is pressed the panel follows the merge queue until it lands."""
    task = detail["task"]
    run = runchanges.unmerged_run(conn, task["id"])
    if run is None or runchanges.carried_by_pull_request(conn, task):
        return None
    changes = run_changes(conn, task["id"])
    if changes is None or changes["changes"] is None or changes["changes"].empty:
        return None
    if runchanges.landed_by_another_way(conn, run):
        return None
    found = review_summary(conn, detail)
    found.update(changes=changes, merge=merge_state(conn, task["id"], changes), unmerged=True,
                 kept=bool(run["kept_at"]))  # closed without merging on purpose: said plainly, not as a problem
    return found


def merge_state(conn, task_id: int, changes: dict | None) -> dict | None:
    """Where the latest run's changes are in the merge queue, for the Review
    panel: the newest entry of the task if it belongs to the latest run (or is
    still open), with the sentence to show and the buttons that make sense."""
    item = mergequeue.latest_item(conn, task_id)
    if item is None:
        return None
    run = changes["run"] if changes else runchanges.latest_run(conn, task_id)
    open_item = item["status"] in mergequeue.ACTIVE
    if not open_item and (run is None or item["run_id"] != run["id"]):
        return None  # an older run's entry: the new changes are accepted afresh
    failed = item["status"] == "failed"
    files, total = mergequeue.problem_files(item) if failed else ([], 0)
    return {"item": item, "text": mergequeue.describe(conn, item), "active": open_item,
            "failed": failed, "merged": item["status"] == "merged",
            "reverted": item["status"] == "reverted" or (item["kind"] == "revert" and item["status"] == "merged"),
            "can_revert": item["kind"] == "merge" and item["status"] == "merged" and bool(item["merge_sha"]),
            "queued": item["status"] == "queued", "sha": item["merge_sha"], "into": item["into_branch"],
            # why it failed, for the merge problem panel (partials/merge_problem.html)
            "problem": (item["problem"] or "other") if failed else None, "files": files, "total": total,
            "ref": store.ref_of(conn, task_id)}


def review_summary(conn, detail: dict) -> dict:
    task = detail["task"]
    run = None if detail["active"] else detail["last"]
    # An epic whose subtasks are all closed: its final report, not the plan its last run made
    report = queries.epic_report(conn, task["id"]) if task["status"] == "review" else None
    if report is not None and (run is None or report["created_at"] >= (run_time(run) or 0)):
        return {"run": None, "state": "ok", "who": VIBETRACK, "text": report["body"], "at": report["created_at"],
                "epic_done": True}
    note = queries.last_agent_comment(conn, task["id"])
    if note is not None and (run is None or note["created_at"] >= (run_time(run) or 0)):
        return {"run": None, "state": "ok", "who": claude_session(note["session_id"]) or CLAUDE,
                "text": note["body"], "at": note["created_at"]}
    if run is None:
        return {"run": None, "state": None, "who": None, "text": "", "at": task["updated_at"]}
    state = run_state(run)
    text = (run["error"] or run["summary"]) if state in ("failed", "timeout") else (run["summary"] or run["error"])
    return {"run": run, "state": state, "who": run_agent(run), "text": text or "", "at": run_time(run)}


def resume_command(session_id: str | None) -> str | None:
    return f"claude --resume {shlex.quote(session_id)}" if session_id else None


def feed(conn, task_id: int, limit: int = FEED_PAGE) -> dict:
    """Runs and comments of a task, newest first."""
    runs = queries.recent_runs(conn, task_id, limit + 1)
    comments = queries.feed_comments(conn, task_id, limit + 1)
    items = [{"type": "run", "at": r["queued_at"], "run": r, "text": short(r["summary"] or r["error"])}
             for r in runs]
    items += [{"type": "review", "at": v["review"]["created_at"], **v}
              for v in review_entries(conn, task_id, limit + 1)]
    items += [{"type": "comment", "at": c["created_at"], "comment": c,
               "resume": resume_command(c["session_id"])} for c in comments]
    items.sort(key=lambda item: (item["at"] or 0, item["type"] == "run"), reverse=True)
    return {"entries": items[:limit], "more": len(items) > limit, "limit": limit,
            "files": runfiles.linker(conn, task_id)}


def review_entries(conn, task_id: int, limit: int) -> list[dict]:
    return [{"review": r, "face": reviews.face(r), "label": reviews.VERDICT_LABELS[r["verdict"]]}
            for r in reviews.history(conn, task_id)[:limit]]


def run_detail(conn, run_id: int) -> dict | None:
    run = queries.run_view(conn, run_id)
    if run is None:
        return None
    task = queries.task_view(conn, run["task_id"])
    project_repos = repos(conn, task["project_id"])
    repo = next((r for r in project_repos if r["id"] == task["repo_id"]), None)
    repo = repo or (project_repos[0] if project_repos else None)
    resume = None
    if run["session_id"] and repo:
        resume = f"cd {shlex.quote(repo['path'])} && claude --resume {shlex.quote(run['session_id'])}"
    return {
        "run": run,
        "task": task,
        "ref": task_ref(task),
        "repo": repo,
        "active": run["status"] in db.ACTIVE,
        "resume": resume,
        "max_attempts": runner.MAX_ATTEMPTS,
        # a queued run that waits for another run's repository says whose
        "waits": repolock.describe(repolock.waiting(conn).get(run_id)) if run["status"] == "queued" else None,
    }


# ----------------------------------------------------------------- agents

WEEK_SEC = 7 * 86400


def agent_choices(conn) -> dict:
    """For the agent and assignee pickers: every agent, every person, the
    default agent, and each agent's actor id (the assignee picker's values;
    projects name their agent, so the picker can follow the chosen project)."""
    every = agents.all_agents(conn)
    if any(a["actor_id"] is None for a in every):
        # an agent inserted without store.create_agent: give it its actor once
        with db.tx(conn):
            for agent in every:
                actors.of_agent(conn, agent["id"])
        every = agents.all_agents(conn)
    fallback = agents.default(conn)
    return {
        "agents": every,
        "people": actors.people(conn),
        "agent_actor": {a["id"]: a["actor_id"] for a in every},
        "default_agent_id": fallback["id"] if fallback else None,
    }


def escalation_choices(conn, agent=None) -> list[dict]:
    """The actors a blocked task can be escalated to: every person, then every
    agent (but the agent being edited: it cannot escalate to itself)."""
    own = agents.field(agent, "actor_id")
    # `agent_choices` gives an agent inserted without store.create_agent its actor,
    # writing only then (a read-only dashboard draws this too)
    every = agent_choices(conn)["agents"]
    choices = [{"id": p["id"], "name": p["name"], "kind": "human"} for p in actors.people(conn)]
    for a in every:
        if a["actor_id"] is not None and a["actor_id"] != own:
            choices.append({"id": a["actor_id"], "name": a["name"], "kind": "agent"})
    return choices


def assignee_face(task) -> dict | None:
    """The avatar of who a task row (from `task_query`) is assigned to: a
    person, else the agent that runs it. `human` tells them apart."""
    if agents.field(task, "assignee_kind") == "human":
        return {"name": task["assignee_name"], "initial": (task["assignee_name"] or "?")[:1].upper(),
                "cls": actors.HUMAN_CLS, "human": True}
    name = agents.field(task, "eff_agent_name")
    if not name:
        return None
    return {**agents.avatar(name, task["eff_agent_color"], agents.field(task, "eff_agent_icon")), "human": False}


def people_cards(conn) -> list[dict]:
    """People tasks can be assigned to, with their open one-off tasks."""
    owner = actors.owner(conn)
    return [{
        "person": person,
        "face": actors.face(person),
        "owner": owner is not None and owner["id"] == person["id"],
        "open": queries.person_open_count(conn, person["id"]),
    } for person in actors.people(conn)]


def agent_cards(conn) -> list[dict]:
    fallback = agents.default(conn)
    default_id = fallback["id"] if fallback else None
    since = db.now() - WEEK_SEC
    cards = []
    for agent in agents.all_agents(conn):
        open_tasks = queries.agent_open_count(conn, agent["id"], default_id)
        week = queries.agent_runs_since(conn, agent["id"], since)
        working = queries.agent_working_runs(conn, agent["id"])
        recent = queries.agent_recent_runs(conn, agent["id"], 3)
        cards.append({
            "agent": agent,
            "open": open_tasks,
            "week": week,
            "working": working,
            "recent": [{"run": r, "ref": store.ref_text(r["key"], r["tnum"])} for r in recent],
            "tools": tool_labels(agent["allowed_tools"]),
        })
    return cards
