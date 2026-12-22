"""Operations on projects, tasks and comments, shared by the CLI and the web UI.

Every function takes a connection first and raises `Invalid` with a message a
person can act on when the input is wrong. The engine's own writes (claiming
due tasks, finishing runs) stay in `scheduler.py` and `runner.py`.
"""

import re
from datetime import date, datetime, time
from pathlib import Path

from vibetrack import (
    access, actors, agents, attachments, db, folders, logos, paths, prhost, reviews, schedule, trust, worktree,
)

TITLE_MAX = 200
PROMPT_MAX = 100000
NAME_MAX = 100
COMMENT_MAX = 2000
LABEL_MAX = 30
NOTE_MAX = 300
BRIEF_MAX = 8000
LABEL_SUGGESTIONS = ("backend", "frontend", "service", "landing", "mobile", "infra", "docs", "shared")
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
TIMEOUT_MIN, TIMEOUT_MAX = 60, 14400
DEFAULT_TIMEOUT = 1800
KEY_RE = re.compile(r"[A-Z0-9]{2,8}")
# Backlog: drafts agents leave alone. To do: the queue agents take work from (taskqueue.py).
# Blocked: the agent (or a session) said it cannot go on; `blocked_reason` says why and
# `actors.escalation` who has to hear about it.
STATUSES = ("backlog", "todo", "in_progress", "blocked", "review", "done", "canceled")
BLOCKED_REASON_MAX = 20000
BUSY = "The agent is working; send when it finishes."
# what the agent hears when the owner allows the actions its last run was refused
ALLOWED_REPLY = ("I allowed the actions your last run was refused: they are in this project's trusted "
                 "actions now. Try them again and continue the task.")
TASK_FIELDS = (
    "project_id", "repo_id", "repo_only", "title", "prompt", "schedule",
    "model", "allowed_tools", "timeout_sec", "max_budget_usd", "permission_mode",
    "agent_id", "use_browser", "priority", "due_at", "parent_id", "assignee_id", "reviewer_id", "delivery",
)
# Priority: 0 is the most urgent (P0), 3 the least (P3); new tasks get P2.
PRIORITY_MIN, PRIORITY_MAX, DEFAULT_PRIORITY = 0, 3, 2
PRIORITY_HINT = "priority is P0 (most urgent), P1, P2 or P3, or a number from 0 to 3"
DUE_HINT = "due date must be an ISO date like 2026-12-31 (or 2026-12-31T18:00)"
# A task reference: `LAND-12` or `12`.
REF_RE = re.compile(r"(?:([A-Za-z0-9]{1,8})-)?(\d{1,12})")
# One-off statuses that no longer hold back the tasks that depend on them.
CLOSED_STATUSES = ("done", "canceled")
AGENT_FIELDS = (
    "name", "role", "color", "icon", "model", "effort", "permission_mode", "allowed_tools",
    "use_browser", "instructions", "skip_review", "max_parallel", "area",
)
# Set from the agent's form and by hand, but not part of a role's preset (roles.py).
AGENT_EXTRA_FIELDS = ("escalate_to",)


class Invalid(ValueError):
    """Bad input; the message is shown to the person as is. `field` names the
    form field it belongs to, when there is one."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class NotFound(Invalid):
    """The object does not exist."""


class Queued(Invalid):
    """A person closed a task whose changes were never merged, and they went
    to the merge queue instead (see `runchanges.before_done`): the status did
    not change to Done. The message says so; a caller that does not know this
    case shows it like any refusal."""


class KeyTaken(Invalid):
    """The project key is used by another project."""


# ---------------------------------------------------------------- helpers


def suggest_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", name)[:6].upper() or "PRJ"


def clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise Invalid("project name is empty", "name")
    if len(name) > NAME_MAX:
        raise Invalid(f"project name is longer than {NAME_MAX} characters", "name")
    return name


def clean_path(path: str) -> str:
    text = (path or "").strip()
    if not text:
        raise Invalid("repository path is empty", "repo")
    resolved = Path(text).expanduser().resolve()
    if not resolved.is_dir():
        raise Invalid(f"not a directory: {resolved}", "repo")
    problem = too_broad(resolved)
    if problem:
        raise Invalid(problem, "repo")
    return str(resolved)


def too_broad(path: Path) -> str | None:
    """Why a folder must not be a repository: an unattended run works in it
    with the user's rights, so it may not be the whole disk, the home folder
    (or a folder above it), or a folder that holds VibeTrack's own data."""
    user = paths.user_home().resolve()
    data = paths.home().resolve()
    if path == Path(path.anchor):
        return f"{path} is the whole disk; add the project's own folder instead"
    if path == user or user.is_relative_to(path):
        return f"{path} is your home folder or a folder above it; add the project's own folder instead"
    if data.is_relative_to(path) or path.is_relative_to(data):
        return f"{path} holds VibeTrack's own data ({data}); add the project's own folder instead"
    return None


def clean_label(label: str | None) -> str | None:
    """A repository's role, such as "backend". Free text, but it ends up in
    the prompt of unattended runs, so it is short and a single printable line."""
    text = (label or "").strip()
    if not text:
        return None
    if len(text) > LABEL_MAX:
        raise Invalid(f"label is longer than {LABEL_MAX} characters", "label")
    if not text.isprintable():
        raise Invalid("label must be a single line of printable characters", "label")
    return text


def clean_note(note: str | None) -> str | None:
    """What a repository holds, in the owner's words ("the public API, FastAPI
    and Postgres"). Like the label it ends up in the prompt of unattended
    runs: one printable line, longer than a label."""
    text = " ".join((note or "").split())
    if not text:
        return None
    if len(text) > NOTE_MAX:
        raise Invalid(f"the folder's description is longer than {NOTE_MAX} characters", "note")
    if not text.isprintable():
        raise Invalid("the folder's description must be a single line of printable characters", "note")
    return text


def clean_brief(brief: str | None) -> str | None:
    """The owner's notes about a project: what the system is, its goals, its
    rules. Free text of any shape; only its length is limited."""
    text = (brief or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None
    if len(text) > BRIEF_MAX:
        raise Invalid(f"the description is longer than {BRIEF_MAX} characters ({len(text)}); "
                      "keep the notes short and put the detail in the project guide", "brief")
    return text


def get_project(conn, project_id: int):
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise NotFound(f"no project {project_id}")
    return row


def get_task(conn, task_id: int):
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise NotFound(f"no task {task_id}")
    return row


def has_active_run(conn, task_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM runs WHERE task_id = ? AND status IN ('queued', 'running')", (task_id,)
    ).fetchone() is not None


def next_run(spec: str, now: int | None = None) -> int:
    try:
        return schedule.parse(spec).next_after(db.now() if now is None else now)
    except schedule.ScheduleError as exc:
        raise Invalid(str(exc), "schedule") from None


# --------------------------------------------------------------- projects


def insert_repo(conn, project_id: int, path: str, label: str | None, note: str | None = None) -> int:
    return conn.execute(
        "INSERT INTO repos (project_id, path, url, label, note) VALUES (?, ?, ?, ?, ?)",
        (project_id, path, folders.origin_url(path), label, note),
    ).lastrowid


def create_project(
    conn, name: str, key: str, repo_paths: list[str], labels: list[str | None] | None = None,
    brief: str | None = None, notes: list[str | None] | None = None,
) -> int:
    """`labels[i]` is the role of `repo_paths[i]` and `notes[i]` what it holds;
    missing ones mean none. `brief` is the owner's description of the project."""
    name = clean_name(name)
    brief = clean_brief(brief)
    notes = list(notes or [])
    key = (key or "").strip().upper()
    if not KEY_RE.fullmatch(key):
        raise Invalid(f"bad project key {key!r}: use 2-8 latin letters or digits", "key")
    labels = list(labels or [])
    repos: dict[str, tuple[str | None, str | None]] = {}
    for index, raw in enumerate(repo_paths):
        if not (raw or "").strip():
            continue
        label = clean_label(labels[index] if index < len(labels) else None)
        note = clean_note(notes[index] if index < len(notes) else None)
        repos.setdefault(clean_path(raw), (label, note))
    if not repos:
        raise Invalid("a project needs at least one repository", "repo")
    with db.tx(conn):
        if conn.execute("SELECT 1 FROM projects WHERE key = ?", (key,)).fetchone():
            raise KeyTaken(f"project key {key!r} is taken", "key")
        project_id = conn.execute(
            "INSERT INTO projects (key, name, brief, delivery, created_at) VALUES (?, ?, ?, ?, ?)",
            (key, name, brief, default_delivery(list(repos)), db.now()),
        ).lastrowid
        for repo, (label, note) in repos.items():
            insert_repo(conn, project_id, repo, label, note)
    return project_id


def default_delivery(repo_paths: list[str]) -> str:
    """How a new project delivers: by pull request ("pr") when one of its
    repositories can be pushed to GitHub or GitLab, so that its work reaches
    the host and the local main never drifts from it; else "local". A push
    URL that names no host (`no-push`, a repository nobody may push to) keeps
    it local. Changed under Projects at any time."""
    for path in repo_paths:
        try:
            fetch = worktree.run_git(path, "config", "--get", "remote.origin.url", check=False).stdout.strip()
            push = worktree.run_git(path, "config", "--get", "remote.origin.pushurl", check=False).stdout.strip()
        except (OSError, worktree.WorktreeError):
            continue
        if fetch and prhost.parse_remote(push or fetch) is not None:
            return "pr"
    return "local"


def set_project_brief(conn, project_id: int, brief: str | None) -> None:
    get_project(conn, project_id)
    conn.execute("UPDATE projects SET brief = ? WHERE id = ?", (clean_brief(brief), project_id))


def set_project_trust(conn, project_id: int, text: str | None) -> None:
    """What the project's agents may do without asking, in the owner's words
    (see trust.py). Empty clears it."""
    get_project(conn, project_id)
    try:
        text = trust.clean(text)
    except ValueError as exc:
        raise Invalid(str(exc), "trust") from None
    conn.execute("UPDATE projects SET trust = ? WHERE id = ?", (text, project_id))


def refusal_limit(conn, task, run) -> dict | None:
    """Why trusted actions cannot let through what `run` was refused: `why`,
    a sentence for a person, and `settings`, true when the agent's or the
    task's access settings are the place to change it; None when they can. They are a rule of the
    safety check of the Auto mode: a run in Edits only or Locked was refused by
    its access settings, and a planning run or the check after a deploy only
    reads, whatever the project trusts. The mode is worked out as the run
    got it: the run's agent and the task, then its purpose (runs keep no mode)."""
    from vibetrack import deploys, plans  # both build on store

    purpose = agents.field(run, "purpose")
    if purpose == plans.PURPOSE:
        return {"settings": False, "why": "This was the epic's planning run: the Product Owner only reads and runs "
                "Locked, whatever the project trusts. Do these actions in a subtask instead."}
    if purpose == deploys.PURPOSE:
        return {"settings": False, "why": "This was the look at the live system after a deploy: it only reads "
                "and runs Locked, whatever the project trusts."}
    mode = agents.resolve(conn, task, agents.field(run, "agent_id"))["permission_mode"]
    if mode == "auto":
        return None
    label = dict((key, name) for key, name, _ in access.MODES).get(mode, "Locked")
    return {"settings": True, "why": f"The agent's access settings refused this, not the safety check: the run "
            f"worked in {label}, where only the tools allowed for the agent or the task may run, and trusted "
            "actions apply only in Auto. To let it, allow the tool or choose Auto on the agent's page (Agents) "
            "or in Edit task."}


def allow_refused(conn, run_id: int, actor_id: int | None = None) -> int | None:
    """A person read what a run was refused and allows it for the project: the
    actions are added to the project's trusted text (secrets hidden, see
    trust.mask). A task waiting in Blocked also goes back to its agent with a
    note to try again; returns that run. A run that trusted actions cannot
    help (`refusal_limit`) is refused: the text would change nothing for it."""
    with db.tx(conn):
        run = conn.execute("SELECT id, task_id, refused, purpose, agent_id FROM runs WHERE id = ?",
                           (run_id,)).fetchone()
        if run is None:
            raise NotFound(f"no run {run_id}")
        lines = trust.loads(run["refused"])
        if not lines:
            raise Invalid("This run was refused nothing.")
        task = get_task(conn, run["task_id"])
        limit = refusal_limit(conn, task, run)
        if limit is not None:
            raise Invalid(limit["why"])
        project = get_project(conn, task["project_id"])
        text = trust.rule_for(project["trust"], lines)
        if len(text) > trust.TRUST_MAX:
            raise Invalid("The project's trusted actions would get too long. Shorten the text in the "
                          "project's settings, then allow again.", "trust")
        try:
            text = trust.clean(text)
        except ValueError as exc:
            raise Invalid(f"The project's trusted actions cannot be saved: {exc}. Fix the text in the "
                          "project's settings, then allow again.", "trust") from None
        conn.execute("UPDATE projects SET trust = ? WHERE id = ?", (text, project["id"]))
        if task["kind"] == "once" and task["status"] == "blocked":
            return reply_to_agent(conn, task, ALLOWED_REPLY, actor_id)
    return None


def update_project(conn, project_id: int, name: str) -> None:
    get_project(conn, project_id)
    conn.execute("UPDATE projects SET name = ? WHERE id = ?", (clean_name(name), project_id))


def set_project_allow_no_git(conn, project_id: int, allowed) -> None:
    """Lets background runs work directly in this project's folders when one
    is not a git repository. Off by default: a run without git has no
    worktree and nothing to undo its changes with (see worktree.py)."""
    get_project(conn, project_id)
    conn.execute("UPDATE projects SET allow_no_git = ? WHERE id = ?", (1 if allowed else 0, project_id))


def set_project_logo(conn, project_id: int, data: bytes) -> str:
    """Upload a logo for the project (see logos.py); returns its file name.
    The previous logo's file goes when no project uses it any more."""
    old = get_project(conn, project_id)["logo"]
    try:
        name = logos.put(data)
    except logos.Refused as exc:
        raise Invalid(str(exc), "logo") from None
    conn.execute("UPDATE projects SET logo = ? WHERE id = ?", (name, project_id))
    if old != name:
        logos.release(conn, old)
    return name


def clear_project_logo(conn, project_id: int) -> None:
    """Back to the monogram."""
    old = get_project(conn, project_id)["logo"]
    conn.execute("UPDATE projects SET logo = NULL WHERE id = ?", (project_id,))
    logos.release(conn, old)


CHECK_COMMAND_MAX = 500


def set_project_merge(conn, project_id: int, check_command: str | None, auto_merge) -> None:
    """The project's merge settings (see mergequeue.py): the command that must
    pass in a run's worktree before its branch is merged (empty: no check),
    and whether finished work merges by itself. `auto_merge`: "" for the
    default (on when there is a check command), else on or off."""
    get_project(conn, project_id)
    command = (check_command or "").strip()
    if len(command) > CHECK_COMMAND_MAX:
        raise Invalid(f"the check command is longer than {CHECK_COMMAND_MAX} characters", "check_command")
    if "\n" in command or "\r" in command or "\0" in command:
        raise Invalid("the check command must be a single line (chain commands with && if needed)", "check_command")
    if auto_merge in (None, ""):
        auto = None
    else:
        auto = 1 if str(auto_merge).lower() in ("1", "on", "true", "yes") else 0
    conn.execute("UPDATE projects SET check_command = ?, auto_merge = ? WHERE id = ?",
                 (command or None, auto, project_id))


def project_timeout(conn, project_id) -> int:
    """How long a run of a task of this project may take when the task sets
    no limit of its own: the project's `run_timeout`, else the built-in one."""
    row = None
    if project_id not in (None, ""):
        try:
            row = conn.execute("SELECT run_timeout FROM projects WHERE id = ?", (int(project_id),)).fetchone()
        except (TypeError, ValueError):
            row = None
    return (row["run_timeout"] if row else None) or DEFAULT_TIMEOUT


def set_project_timeout(conn, project_id: int, minutes) -> None:
    """The project's time limit of a run, in minutes (the form's unit); empty
    for the built-in one. New tasks of the project take it unless they set
    their own; existing tasks keep theirs."""
    get_project(conn, project_id)
    text = str(minutes if minutes is not None else "").strip()
    if not text:
        conn.execute("UPDATE projects SET run_timeout = NULL WHERE id = ?", (project_id,))
        return
    if not text.isdecimal():
        raise Invalid("the time limit is a whole number of minutes", "run_timeout")
    seconds = int(text) * 60
    if not TIMEOUT_MIN <= seconds <= TIMEOUT_MAX:
        raise Invalid(f"the time limit must be between {TIMEOUT_MIN // 60} and {TIMEOUT_MAX // 60} minutes",
                      "run_timeout")
    conn.execute("UPDATE projects SET run_timeout = ? WHERE id = ?", (seconds, project_id))


DELIVERIES = ("local", "pr")
VERIFY_HOW_MAX = 2000  # the owner's "How to check" after a deploy (deploys.py)
SUBTASK_DELIVERY = "a subtask has no delivery of its own: it goes the way of its epic"
BRANCH_MAX = 200
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")


def clean_branch(value) -> str | None:
    """A branch name as git allows it (a plain subset: letters, digits, `._/-`); None when empty."""
    name = str(value or "").strip()
    if not name:
        return None
    if (len(name) > BRANCH_MAX or not BRANCH_RE.fullmatch(name) or name.startswith(("-", "/", "."))
            or name.endswith(("/", ".", ".lock")) or ".." in name or "//" in name or "/." in name):
        raise Invalid(f"{name[:BRANCH_MAX]!r} is not a branch name git accepts", "pr_base")
    return name


def set_project_delivery(conn, project_id: int, delivery: str, pr_base=None, verify=None,
                         verify_how: str | None = None) -> None:
    """How the project's finished work leaves VibeTrack (see delivery.py):
    `local` merges it into the person's working copy through the merge queue,
    `pr` pushes the run's branch and opens a pull request. `pr_base` is the
    branch pull requests go to; empty means the remote's default branch.
    `verify` (None: as it is) asks for one look at the live system after a
    merged pull request is deployed, with `verify_how`, the owner's words on
    how to check (see deploys.py)."""
    get_project(conn, project_id)
    if delivery not in DELIVERIES:
        raise Invalid("delivery is 'local' (merge here) or 'pr' (open a pull request)", "delivery")
    base = clean_branch(pr_base)
    how = None
    if verify is not None:
        how = (verify_how or "").replace("\r\n", "\n").replace("\r", "\n").strip() or None
        if how is not None and len(how) > VERIFY_HOW_MAX:
            raise Invalid(f"\"How to check\" is longer than {VERIFY_HOW_MAX} characters ({len(how)})", "verify_how")
    with db.tx(conn):
        conn.execute("UPDATE projects SET delivery = ?, pr_base = ? WHERE id = ?", (delivery, base, project_id))
        if verify is not None:
            on = 1 if str(verify).lower() in ("1", "on", "true", "yes") else 0
            conn.execute("UPDATE projects SET verify_deploy = ?, verify_how = ? WHERE id = ?", (on, how, project_id))


def add_repo(conn, project_id: int, path: str, label: str | None = None) -> int:
    get_project(conn, project_id)
    path = clean_path(path)
    label = clean_label(label)
    with db.tx(conn):
        if conn.execute(
            "SELECT 1 FROM repos WHERE project_id = ? AND path = ?", (project_id, path)
        ).fetchone():
            raise Invalid(f"already in this project: {path}", "repo")
        return insert_repo(conn, project_id, path, label)


def set_repo_label(conn, repo_id: int, label: str | None) -> None:
    """Sets or, with an empty label, clears a repository's role."""
    label = clean_label(label)
    if conn.execute("UPDATE repos SET label = ? WHERE id = ?", (label, repo_id)).rowcount == 0:
        raise NotFound(f"no repository {repo_id}")


def set_repo_note(conn, repo_id: int, note: str | None) -> None:
    updated = conn.execute("UPDATE repos SET note = ? WHERE id = ?", (clean_note(note), repo_id))
    if updated.rowcount == 0:
        raise NotFound(f"no repository {repo_id}")


def remove_repo(conn, repo_id: int) -> None:
    with db.tx(conn):
        repo = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
        if repo is None:
            raise NotFound(f"no repository {repo_id}")
        count = conn.execute(
            "SELECT count(*) FROM repos WHERE project_id = ?", (repo["project_id"],)
        ).fetchone()[0]
        if count <= 1:
            raise Invalid("cannot remove the last repository of a project")
        using = conn.execute(
            "SELECT id FROM tasks WHERE repo_id = ? AND (kind = 'recurring' OR status NOT IN ('done', 'canceled')) "
            "ORDER BY id", (repo_id,)).fetchall()
        if using:  # they would go on in the project's first repository, which is not what they are about
            refs = ", ".join(ref_of(conn, r["id"]) for r in using[:5]) + (", ..." if len(using) > 5 else "")
            raise Invalid(f"open or recurring tasks work in this repository ({refs}): close them or pick another "
                          "repository for them first")
        conn.execute("DELETE FROM repos WHERE id = ?", (repo_id,))


def check_not_merging(conn, column: str, value: int) -> None:
    """The merge queue is at work in git for the task: deleting it now would
    leave a merge nobody records. `column` is one of the two callers' own."""
    if conn.execute(f"SELECT 1 FROM merge_queue q JOIN tasks t ON t.id = q.task_id "
                    f"WHERE {column} = ? AND q.status = 'merging'", (value,)).fetchone():
        raise Invalid("the changes are being merged right now; try again in a moment")


def delete_project(conn, project_id: int) -> None:
    with db.tx(conn):
        get_project(conn, project_id)
        active = conn.execute(
            "SELECT 1 FROM runs r JOIN tasks t ON t.id = r.task_id "
            "WHERE t.project_id = ? AND r.status IN ('queued', 'running')",
            (project_id,),
        ).fetchone()
        if active:
            raise Invalid("a task of this project is running; wait for it to finish")
        check_not_merging(conn, "t.project_id", project_id)
        task_ids = [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE project_id = ?", (project_id,))]
        stored, thumbs = attachments.names_of_tasks(conn, task_ids)
        logo = agents.field(get_project(conn, project_id), "logo")
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    attachments.release(conn, stored, thumbs)
    logos.release(conn, logo)
    from vibetrack import servers  # servers builds on store

    servers.forget_project(project_id)  # SQLite gives the id to the next project: it must not inherit a server
    for task_id in task_ids:
        attachments.remove_task_files(conn, task_id)


# ------------------------------------------------------------------ tasks


def clean_task_fields(conn, fields: dict, kind: str) -> dict:
    """Validates and normalizes task fields; returns only the given ones."""
    out = {}
    if "project_id" in fields:
        get_project(conn, fields["project_id"])
        out["project_id"] = fields["project_id"]
    if "title" in fields:
        title = (fields["title"] or "").strip()
        if not title:
            raise Invalid("title is empty", "title")
        if len(title) > TITLE_MAX:
            raise Invalid(f"title is longer than {TITLE_MAX} characters", "title")
        out["title"] = title
    if "prompt" in fields:
        prompt = fields["prompt"] or ""
        if not prompt.strip():
            raise Invalid("prompt is empty", "prompt")
        if len(prompt) > PROMPT_MAX:
            raise Invalid(f"prompt is longer than {PROMPT_MAX} characters", "prompt")
        out["prompt"] = prompt
    if "schedule" in fields:
        spec = (fields["schedule"] or "").strip()
        if kind == "recurring":
            if not spec:
                raise Invalid("a recurring task needs a schedule", "schedule")
            next_run(spec)
            out["schedule"] = " ".join(spec.split())
        elif spec:
            raise Invalid("a one-off task has no schedule", "schedule")
        else:
            out["schedule"] = None
    if "model" in fields:
        out["model"] = clean_model(fields["model"])
    if "allowed_tools" in fields:
        out["allowed_tools"] = (fields["allowed_tools"] or "").strip() or None
    if "permission_mode" in fields:
        mode = (fields["permission_mode"] or "").strip() or access.DEFAULT_MODE
        if mode not in access.MODE_KEYS:
            raise Invalid("unknown access mode", "permission_mode")
        out["permission_mode"] = mode
    if "agent_id" in fields:
        out["agent_id"] = check_agent(conn, fields["agent_id"])
    if "use_browser" in fields:
        out["use_browser"] = flag(fields["use_browser"])
    if "repo_only" in fields:
        out["repo_only"] = flag(fields["repo_only"])
    if "delivery" in fields:
        # NULL: the project's setting (see delivery.way)
        value = fields["delivery"] or None
        if value is not None and value not in DELIVERIES:
            raise Invalid("delivery is the project's setting, 'local' or 'pr'", "delivery")
        if value is not None and kind != "once":
            raise Invalid("a recurring task opens no pull request: its runs are not delivered", "delivery")
        out["delivery"] = value
    if "reviewer_id" in fields:
        reviewer = check_reviewer(conn, fields["reviewer_id"])
        if reviewer is not None and kind != "once":
            raise Invalid("a recurring task is not reviewed: its runs are not handed in for review", "reviewer_id")
        out["reviewer_id"] = reviewer
    if "timeout_sec" in fields:
        timeout = fields["timeout_sec"]
        if timeout is None or timeout == "":
            timeout = project_timeout(conn, fields.get("project_id"))  # nothing asked: the project's own limit
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            raise Invalid("timeout must be a whole number of seconds", "timeout_sec") from None
        if not TIMEOUT_MIN <= timeout <= TIMEOUT_MAX:
            raise Invalid(f"timeout must be between {TIMEOUT_MIN} and {TIMEOUT_MAX} seconds", "timeout_sec")
        out["timeout_sec"] = timeout
    if "priority" in fields:
        out["priority"] = clean_priority(fields["priority"])
    if "due_at" in fields:
        out["due_at"] = clean_due(fields["due_at"])
    if "max_budget_usd" in fields:
        budget = fields["max_budget_usd"]
        if budget is None or (isinstance(budget, str) and not budget.strip()):
            out["max_budget_usd"] = None
        else:
            try:
                budget = float(budget)
            except (TypeError, ValueError):
                raise Invalid("budget must be a number of US dollars", "max_budget_usd") from None
            if not 0 < budget < float("inf"):
                raise Invalid("budget must be greater than zero, or empty for no limit", "max_budget_usd")
            out["max_budget_usd"] = budget
    return out


def clean_priority(value) -> int:
    """0..3, from a number or `P0`..`P3`; empty means the default (P2)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_PRIORITY
    if isinstance(value, bool):
        raise Invalid(PRIORITY_HINT, "priority")
    text = str(value).strip().upper().removeprefix("P")
    try:
        priority = int(text)
    except ValueError:
        raise Invalid(PRIORITY_HINT, "priority") from None
    if not PRIORITY_MIN <= priority <= PRIORITY_MAX:
        raise Invalid(PRIORITY_HINT, "priority")
    return priority


def clean_due(value) -> int | None:
    """A due moment as an epoch. An ISO date means the end of that day, local
    time; an ISO date and time that moment. Empty means no due date."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    try:
        if len(text) == 10:
            return int(datetime.combine(date.fromisoformat(text), time(23, 59, 59)).timestamp())
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        raise Invalid(DUE_HINT, "due_at") from None


def priority_label(priority) -> str:
    return f"P{DEFAULT_PRIORITY if priority is None else priority}"


def due_label(epoch: int | None) -> str | None:
    """`2026-12-31`, or with the time when it is not the end of the day."""
    if not epoch:
        return None
    moment = datetime.fromtimestamp(epoch)
    return moment.strftime("%Y-%m-%d" if moment.time() == time(23, 59, 59) else "%Y-%m-%d %H:%M")


def clean_model(value) -> str | None:
    """One rule for the model of tasks and agents (see `agents.MODEL_RE`)."""
    model = (value or "").strip() or None
    if model is not None and not agents.MODEL_RE.fullmatch(model):
        raise Invalid(agents.MODEL_HINT, "model")
    return model


def flag(value) -> int:
    """A checkbox or boolean as 0/1."""
    if isinstance(value, str):
        return 1 if value.strip().lower() in ("1", "on", "true", "yes") else 0
    return 1 if value else 0


def check_agent(conn, agent_id) -> int | None:
    if agent_id in (None, ""):
        return None
    try:
        agent_id = int(agent_id)
    except (TypeError, ValueError):
        raise Invalid("bad agent", "agent_id") from None
    if agents.get(conn, agent_id) is None:
        raise Invalid("this agent does not exist", "agent_id")
    return agent_id


def task_agent(conn, project_id: int, agent_id: int | None) -> int | None:
    """What to store as a task's agent. The project's agent (or the default
    one) is stored as NULL, so the task keeps following the project."""
    if agent_id is None:
        return None
    follows = agents.for_project(conn, project_id)
    return None if follows is not None and follows["id"] == agent_id else agent_id


HUMAN_RECURRING = ("a recurring task is run by an agent on its schedule; "
                   "assign it to an agent, or make a one-off task for a person")
HUMAN_BUSY = ("An agent is running this task. Wait for the run to finish (or stop it) "
              "before assigning the task to a person.")


def check_assignee(conn, value):
    """The actor a form or a caller picked (its id), or None for empty."""
    if value in (None, ""):
        return None
    try:
        actor_id = int(value)
    except (TypeError, ValueError):
        raise Invalid("bad assignee", "assignee_id") from None
    row = actors.get(conn, actor_id)
    if row is None:
        raise Invalid("this assignee does not exist", "assignee_id")
    return row


def check_reviewer(conn, value) -> int | None:
    """The id of the actor picked as a reviewer (an agent or a person), or
    None for "the default": the project's reviewer, else the owner."""
    if value in (None, ""):
        return None
    try:
        actor_id = int(value)
    except (TypeError, ValueError):
        raise Invalid("bad reviewer", "reviewer_id") from None
    if actors.get(conn, actor_id) is None:
        raise Invalid("this reviewer does not exist", "reviewer_id")
    return actor_id


def picked_actor(conn, fields: dict) -> tuple[bool, object]:
    """(True, actor or None) when `fields` say who the task is assigned to:
    `assignee_id` (an actor id; the source of truth) or, from callers that
    only know agents, `agent_id`. (False, None) when they say nothing. Call
    it inside a transaction: an agent without an actor gets one."""
    if "assignee_id" in fields and fields["assignee_id"] not in (None, ""):
        return True, check_assignee(conn, fields["assignee_id"])
    if "agent_id" in fields:
        agent_id = check_agent(conn, fields["agent_id"])
        return True, actors.get(conn, actors.of_agent(conn, agent_id))
    if "assignee_id" in fields:
        return True, None
    return False, None


def assignment(conn, task_id: int | None, project_id: int, kind: str, actor) -> tuple[int | None, int | None]:
    """(assignee_id, agent_id) to store for `actor`. An agent keeps the old
    rule: the project's agent (or the default) is stored as NULL in both, so
    the task keeps following the project. A person gets no agent at all."""
    if actor is None:
        return None, None
    if actor["kind"] == "human":
        if kind != "once":
            raise Invalid(HUMAN_RECURRING, "assignee_id")
        if task_id is not None and has_active_run(conn, task_id):
            raise Invalid(HUMAN_BUSY, "assignee_id")
        return actor["id"], None
    agent = actors.agent_of(conn, actor["id"])
    if agent is None:
        raise Invalid("this agent does not exist", "assignee_id")
    agent_id = task_agent(conn, project_id, agent["id"])
    return (actor["id"] if agent_id is not None else None), agent_id


def check_repo(conn, project_id: int, repo_id) -> int | None:
    if repo_id in (None, ""):
        return None
    try:
        repo_id = int(repo_id)
    except (TypeError, ValueError):
        raise Invalid("bad repository", "repo_id") from None
    if conn.execute(
        "SELECT 1 FROM repos WHERE id = ? AND project_id = ?", (repo_id, project_id)
    ).fetchone() is None:
        raise Invalid("this repository does not belong to the project", "repo_id")
    return repo_id


def create_task(
    conn,
    project_id: int,
    title: str,
    prompt: str,
    schedule: str | None = None,
    repo_id: int | None = None,
    model: str | None = None,
    allowed_tools: str | None = None,
    timeout_sec: int | None = None,
    max_budget_usd: float | None = None,
    permission_mode: str | None = None,
    agent_id: int | None = None,
    use_browser: bool = False,
    status: str = "todo",
    parent_id: int | None = None,
    priority=DEFAULT_PRIORITY,
    due_at=None,
    depends_on: list[int] | None = None,
    assignee_id: int | None = None,
    reviewer_id: int | None = None,
    repo_only: bool = False,
    delivery: str | None = None,
) -> int:
    """`status` is where a one-off task starts: To do queues it for an agent,
    Backlog keeps it as a draft. `repo_only` limits the run's changes to the
    task's repository folder (`repo_id`, else the project's first). `assignee_id` (an actor: an agent or a
    person) is who does it; `agent_id` picks an agent the older way, when
    no assignee is given. `parent_id` makes it a subtask (same project,
    one-off); `depends_on` are the tasks it waits for (see `add_dependency`).
    Everything is written in one transaction, or nothing."""
    kind = "recurring" if (schedule or "").strip() else "once"
    if status not in STATUSES:
        raise Invalid(f"unknown status {status!r}")
    if status == "blocked":
        raise Invalid("a new task cannot start Blocked: a task is blocked when its agent cannot go on")
    fields = clean_task_fields(conn, {
        "project_id": project_id, "title": title, "prompt": prompt, "schedule": schedule,
        "model": model, "allowed_tools": allowed_tools, "timeout_sec": timeout_sec,
        "max_budget_usd": max_budget_usd, "permission_mode": permission_mode,
        "agent_id": agent_id, "use_browser": use_browser, "priority": priority, "due_at": due_at,
        "reviewer_id": reviewer_id, "repo_only": repo_only, "delivery": delivery,
    }, kind)
    fields["repo_id"] = check_repo(conn, project_id, repo_id)
    if (parent_id not in (None, "") or depends_on) and kind != "once":
        raise Invalid("only a one-off task can be a subtask or depend on other tasks", "parent_id")
    with savepoint(conn):
        # first statement of the write: takes the write lock before any read
        number = next_number(conn, fields["project_id"])
        _, actor = picked_actor(conn, {"assignee_id": assignee_id} if assignee_id not in (None, "")
                                else {"agent_id": fields["agent_id"]})
        fields["assignee_id"], fields["agent_id"] = assignment(conn, None, project_id, kind, actor)
        fields["parent_id"] = check_parent(conn, None, project_id, parent_id)
        if fields["parent_id"] is not None and fields["delivery"] is not None:
            raise Invalid(SUBTASK_DELIVERY, "delivery")
        now = db.now()
        next_run_at = next_run(fields["schedule"], now) if kind == "recurring" else None
        task_id = conn.execute(
            "INSERT INTO tasks (project_id, repo_id, kind, title, prompt, schedule, next_run_at, "
            "model, allowed_tools, timeout_sec, max_budget_usd, permission_mode, agent_id, use_browser, "
            "status, created_at, updated_at, parent_id, priority, due_at, number, assignee_id, reviewer_id, "
            "repo_only, delivery) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fields["project_id"], fields["repo_id"], kind, fields["title"], fields["prompt"],
                fields["schedule"], next_run_at, fields["model"], fields["allowed_tools"],
                fields["timeout_sec"], fields["max_budget_usd"], fields["permission_mode"],
                fields["agent_id"], fields["use_browser"], status if kind == "once" else "todo", now, now,
                fields["parent_id"], fields["priority"], fields["due_at"], number, fields["assignee_id"],
                fields["reviewer_id"], fields["repo_only"], fields["delivery"],
            ),
        ).lastrowid
        for depends_on_id in dict.fromkeys(depends_on or []):
            insert_dependency(conn, task_id, depends_on_id)
    return task_id


def first_repo(conn, project_id: int) -> int | None:
    """The repository a task that names none works in."""
    return conn.execute("SELECT min(id) FROM repos WHERE project_id = ?", (project_id,)).fetchone()[0]


def guard_move(conn, task_id: int, fields: dict) -> None:
    """A task keeps its project and repository while work of it hangs on them:
    a run in progress, a place in the merge queue, or changes on a run's
    branch. That branch is looked for in the task's repository, so after a
    move Accept would not find it and the work would be left behind without
    a word. Git is read, so call it before the transaction."""
    task = get_task(conn, task_id)
    project_id = fields.get("project_id", task["project_id"])
    if project_id in (None, "") or not {"project_id", "repo_id"} & set(fields):
        return
    project_id = int(project_id)
    if project_id == task["project_id"]:
        wanted = check_repo(conn, project_id, fields.get("repo_id", task["repo_id"])) or first_repo(conn, project_id)
        if wanted == (task["repo_id"] or first_repo(conn, project_id)):
            return
        what, field = "repository", "repo_id"
    else:
        what, field = "project", "project_id"
    from vibetrack import mergequeue, runchanges  # both build on this module
    if has_active_run(conn, task_id):
        raise Invalid(f"The agent is running this task. Wait for the run to finish before changing its {what}.", field)
    if mergequeue.active_item(conn, task_id) is not None:
        raise Invalid(f"This task is in the merge queue. Change its {what} once it is merged.", field)
    run = runchanges.unmerged_run(conn, task_id)
    if run is not None and runchanges.has_changes(conn, run):
        raise Invalid(f"This task has changes that are not merged yet. Accept or discard them before changing "
                      f"its {what}.", field)


def update_task(conn, task_id: int, **fields) -> None:
    unknown = set(fields) - set(TASK_FIELDS)
    if unknown:
        raise TypeError(f"unknown task fields: {', '.join(sorted(unknown))}")
    guard_move(conn, task_id, fields)
    with db.tx(conn):
        task = get_task(conn, task_id)
        if "timeout_sec" in fields and fields["timeout_sec"] in (None, "") and "project_id" not in fields:
            fields = {**fields, "timeout_sec": project_timeout(conn, task["project_id"])}
        clean = clean_task_fields(conn, fields, task["kind"])
        project_id = clean.get("project_id", task["project_id"])
        if "repo_id" in fields:
            clean["repo_id"] = check_repo(conn, project_id, fields["repo_id"])
        elif project_id != task["project_id"]:
            clean["repo_id"] = None
        clean.pop("agent_id", None)
        picked, actor = picked_actor(conn, fields)
        if picked:
            clean["assignee_id"], clean["agent_id"] = assignment(conn, task_id, project_id, task["kind"], actor)
        if "parent_id" in fields:
            if fields["parent_id"] not in (None, "") and task["kind"] != "once":
                raise Invalid("only a one-off task can be a subtask", "parent_id")
            clean["parent_id"] = check_parent(conn, task_id, project_id, fields["parent_id"])
        elif project_id != task["project_id"] and task["parent_id"] is not None:
            raise Invalid("a subtask stays in its parent's project; clear the parent first", "project_id")
        parent = clean["parent_id"] if "parent_id" in clean else task["parent_id"]
        if parent is not None and (clean["delivery"] if "delivery" in clean else task["delivery"]) is not None:
            raise Invalid(SUBTASK_DELIVERY, "delivery")
        if project_id != task["project_id"] and conn.execute(
                "SELECT 1 FROM tasks WHERE parent_id = ?", (task_id,)).fetchone():
            raise Invalid("this task has subtasks in its project; it cannot move to another one", "project_id")
        now = db.now()
        if project_id != task["project_id"]:
            # a task moved to another project is numbered there; its old
            # number stays a working reference (task_aliases)
            conn.execute("INSERT OR REPLACE INTO task_aliases (project_id, number, task_id, created_at) "
                         "VALUES (?, ?, ?, ?)", (task["project_id"], task["number"], task_id, now))
            clean["number"] = next_number(conn, project_id)
        if "schedule" in clean and task["kind"] == "recurring" and clean["schedule"] != task["schedule"]:
            clean["next_run_at"] = next_run(clean["schedule"], now)
            clean["retry_at"] = None
            clean["retry_attempt"] = 0
        clean["updated_at"] = now
        assignments = ", ".join(f"{column} = ?" for column in clean)
        conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*clean.values(), task_id))
        if "reviewer_id" in clean and clean["reviewer_id"] != task["reviewer_id"] and task["status"] == "review":
            queue_review(conn, get_task(conn, task_id))


def set_enabled(conn, task_id: int, enabled: bool) -> None:
    with db.tx(conn):
        task = get_task(conn, task_id)
        if task["kind"] != "recurring":
            raise Invalid("only a recurring task can be turned on or off")
        if enabled and not task["enabled"]:
            # Count from now: the slots missed while the task was off are not
            # owed, so turning it back on must not fire a catch-up run.
            conn.execute(
                "UPDATE tasks SET enabled = 1, next_run_at = ?, retry_at = NULL, "
                "retry_attempt = 0, updated_at = ? WHERE id = ?",
                (next_run(task["schedule"]), db.now(), task_id),
            )
        elif not enabled and task["enabled"]:
            conn.execute(
                "UPDATE tasks SET enabled = 0, updated_at = ? WHERE id = ?", (db.now(), task_id)
            )


def clean_reason(reason) -> str | None:
    """Why a task is blocked: one text, cut to `BLOCKED_REASON_MAX`; None if empty."""
    return str(reason or "").strip()[:BLOCKED_REASON_MAX] or None


def set_status(conn, task_id: int, status: str, reason: str | None = None) -> None:
    """`reason` is why the task is blocked (only for `blocked`): a task put in
    Blocked again without one keeps the reason it had, and any other status
    clears it."""
    task = get_task(conn, task_id)
    if task["kind"] != "once":
        raise Invalid("only a one-off task has a status")
    if status not in STATUSES:
        raise Invalid(f"unknown status {status!r}")
    conn.execute(
        "UPDATE tasks SET status = ?, updated_at = ?, blocked_reason = "
        "CASE WHEN ? = 'blocked' THEN COALESCE(?, blocked_reason) END WHERE id = ?",
        (status, db.now(), status, clean_reason(reason), task_id),
    )
    if status in ("backlog", "todo"):
        # Back in the queue (or out of it): nobody is working on it any more.
        conn.execute(
            "UPDATE tasks SET claimed_at = NULL, claimed_session = NULL WHERE id = ?", (task_id,)
        )
    if status == "review" and task["status"] != "review":
        queue_review(conn, task)
    if status == "canceled":
        # What a run queued to follow this task was meant to follow its result: without one it waits for the owner.
        conn.execute(
            "UPDATE tasks SET status = 'backlog', updated_at = ? WHERE status = 'todo' AND id IN ("
            "SELECT d.task_id FROM task_deps d WHERE d.depends_on_id = ?) AND id IN ("
            "SELECT task_id FROM comments WHERE body = ?)", (db.now(), task_id, CREATED_NOTE))


def claim_task(conn, task_id: int, session_id: str | None = None) -> None:
    """Record that a Claude session took the task (shown on the board card)."""
    conn.execute(
        "UPDATE tasks SET claimed_at = ?, claimed_session = ? WHERE id = ?",
        (db.now(), session_id, task_id),
    )


AGENT_BUSY = ("The VibeTrack agent is running this task right now. "
              "Wait for the run to finish or stop it.")


def check_session_can_work(conn, task, verb: str) -> None:
    """Refuse an interactive session a task the background agent has (a
    queued or running run), or one that is already closed. Call it inside
    the transaction that changes the task."""
    if has_active_run(conn, task["id"]):
        raise Invalid(AGENT_BUSY)
    if task["status"] in CLOSED_STATUSES:
        raise Invalid(
            f"This task is {task['status']}, so it cannot be {verb}. "
            "Ask the user to reopen it, or create a new task."
        )


def start_task(conn, task_id: int, session_id: str | None, note: str, actor_id: int) -> bool:
    """An interactive session takes a one-off task: In progress, claimed, a
    note. Starting it again from the session that already holds it changes
    nothing (returns False). Raises Invalid if the agent runs it or it is closed."""
    with db.tx(conn):
        task = get_task(conn, task_id)
        check_session_can_work(conn, task, "started")
        if (session_id is not None and task["status"] == "in_progress"
                and task["claimed_session"] == session_id):
            return False
        set_status(conn, task_id, "in_progress")
        claim_task(conn, task_id, session_id)
        add_comment(conn, task_id, note, actor_id, session_id)
    return True


def finish_task(conn, task_id: int, session_id: str | None, summary: str, actor_id: int) -> None:
    """An interactive session hands a one-off task over for review. Raises
    Invalid if the agent runs it or it is closed."""
    with db.tx(conn):
        task = get_task(conn, task_id)
        check_session_can_work(conn, task, "completed")
        set_status(conn, task_id, "review")
        if not task["claimed_at"]:
            claim_task(conn, task_id, session_id)
        add_comment(conn, task_id, summary, actor_id, session_id)


def block_task(conn, task_id: int, session_id: str | None, reason: str, actor_id: int) -> None:
    """An interactive session says it cannot go on: the one-off task goes to
    Blocked with the reason (also written as a comment, so the feed keeps it
    after the task moves on). Raises Invalid if the agent runs it or it is
    closed, or the reason is empty."""
    reason = clean_comment(reason, "reason")
    with db.tx(conn):
        task = get_task(conn, task_id)
        check_session_can_work(conn, task, "blocked")
        set_status(conn, task_id, "blocked", reason)
        if not task["claimed_at"]:
            claim_task(conn, task_id, session_id)
        add_comment(conn, task_id, reason, actor_id, session_id)


def guard_done(conn, task_id: int, status: str) -> None:
    """A person closes a task: work its run left on a branch must not be
    stranded without a word (`runchanges.before_done`: queued as Accept for a
    subtask of a pull request epic, refused otherwise). Git is read, so call
    it before the transaction. Raises Queued or Invalid."""
    if status != "done":
        return
    from vibetrack import runchanges  # runchanges builds on this module
    said = runchanges.before_done(conn, task_id)
    if said:
        raise Queued(said)


def move_task(conn, task_id: int, from_status: str, status: str) -> int | None:
    """A person drags a card. Into In progress it also starts the task's
    agent at once (see `start_work`). Returns the run started, if any."""
    guard_done(conn, task_id, status)
    with db.tx(conn):
        task = get_task(conn, task_id)
        # Out of the queue (To do -> Backlog) is always allowed: a run that
        # already started is left alone.
        leaving_queue = from_status == "todo" and status == "backlog"
        if has_active_run(conn, task_id) and not leaving_queue:
            raise Invalid("The agent is running this task. Wait for the run to finish before moving it.")
        if task["status"] != from_status:
            raise Invalid("This task has already moved. Try again once the board updates.")
        if status == "in_progress" and from_status != "in_progress" and task["kind"] == "once":
            return start_work(conn, task)
        if closes_review(task, status):
            record_review(conn, task, reviews.APPROVE, "", review_actor(conn, task, None))
        else:
            set_status(conn, task_id, status)
    return None


def change_status(conn, task_id: int, status: str) -> int | None:
    """A person picks a status on the task page: like `move_task`, without
    the board's check that the card is still where it was seen. Returns the
    run started, if any."""
    guard_done(conn, task_id, status)
    with db.tx(conn):
        task = get_task(conn, task_id)
        if (status not in (task["status"], "canceled") and (task["status"], status) != ("todo", "backlog")
                and has_active_run(conn, task_id)):
            # the run's end would set the status again; Canceled stays the person's choice at any moment
            raise Invalid("The agent is running this task. Wait for the run to finish, or stop it, before moving it.")
        if status == "in_progress" and task["kind"] == "once" and task["status"] != "in_progress":
            return start_work(conn, task)
        if closes_review(task, status):
            record_review(conn, task, reviews.APPROVE, "", review_actor(conn, task, None))
        else:
            set_status(conn, task_id, status)
    return None


NO_AGENT = "Choose an agent to take this task."


def require_agent(conn, task) -> int:
    """The agent that will run the task; Invalid (on the agent field) if it
    has none: not its own, not its project's, no default."""
    person = actors.task_human(conn, task)
    if person is not None:
        raise Invalid(actors.human_note(person), "assignee_id")
    agent_id = agent_id_for(conn, task)
    if agent_id is None:
        raise Invalid(NO_AGENT, "agent_id")
    return agent_id


def start_work(conn, task) -> int | None:
    """A person put a one-off task In progress: its agent starts now, like
    Run, outside the queue. From Review (or a closed task) the agent that
    worked on it continues its session with the notes written since its run;
    from Backlog or To do a new agent starts. Raises Invalid, changing
    nothing, if the task has no agent. A person's task just moves: people
    work by hand, nothing starts. Call it inside a transaction."""
    if actors.task_human(conn, task) is not None:
        set_status(conn, task["id"], "in_progress")
        return None
    require_agent(conn, task)
    check_dependencies(conn, task)
    again = task["status"] not in ("backlog", "todo")
    return queue_dispatch(conn, task, resume=again, with_notes=again)


def delete_task(conn, task_id: int) -> None:
    with db.tx(conn):
        get_task(conn, task_id)
        if has_active_run(conn, task_id):
            raise Invalid("this task is running; wait for the run to finish")
        check_not_merging(conn, "t.id", task_id)
        stored, thumbs = attachments.names_of_tasks(conn, [task_id])
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    # A file another task also uses stays (see `attachments.release`).
    attachments.remove_task_files(conn, task_id, stored, thumbs)


def check_uploads(files: list[tuple[str, bytes]], existing: int = 0) -> None:
    """Refuse a batch of uploads before anything is written."""
    if existing + len(files) > attachments.MAX_FILES:
        raise Invalid(f"a task can hold up to {attachments.MAX_FILES} files", "files")
    limit = attachments.size_label(attachments.MAX_BYTES)
    for name, data in files:
        if not data:
            raise Invalid(f"{attachments.safe_name(name)} is empty", "files")
        if len(data) > attachments.MAX_BYTES:
            raise Invalid(f"{attachments.safe_name(name)} is larger than {limit}", "files")


def attachment_count(conn, task_id: int) -> int:
    return conn.execute("SELECT count(*) FROM attachments WHERE task_id = ?", (task_id,)).fetchone()[0]


def add_attachment(conn, task_id: int, name: str, data: bytes) -> int:
    """Attach a file: images are made smaller and every content is stored
    once (see attachments.py). `MAX_BYTES` applies to the file as sent."""
    get_task(conn, task_id)
    check_uploads([(name, data)], attachment_count(conn, task_id))
    row = attachments.prepare(name, data)
    attachment_id = conn.execute(
        "INSERT INTO attachments (task_id, name, stored, mime, size, original_size, sha256, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, row["name"], row["stored"], row["mime"], row["size"], row["original_size"], row["sha256"],
         db.now()),
    ).lastrowid
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (db.now(), task_id))
    return attachment_id


def get_attachment(conn, attachment_id: int):
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    if row is None:
        raise NotFound("no such attachment")
    return row


def delete_attachment(conn, attachment_id: int) -> int:
    """Remove one file. Returns the id of its task."""
    row = get_attachment(conn, attachment_id)
    conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
    if row["sha256"]:
        attachments.release(conn, [row["stored"]], [row["thumb"]] if row["thumb"] else [])
    else:
        attachments.file_path(row).unlink(missing_ok=True)
    return row["task_id"]


def run_args(conn, task) -> dict:
    """`agent_id` and `purpose` for a new run of `task`: an epic is planned by
    its Product Owner (see plans.py), any other task is run by its agent."""
    from vibetrack import plans  # plans builds on store
    return plans.queue_args(conn, task)


def agent_id_for(conn, task) -> int | None:
    agent = agents.for_task(conn, task)
    return agent["id"] if agent is not None else None


def run_now(conn, task_id: int) -> int:
    with db.tx(conn):
        task = get_task(conn, task_id)
        person = actors.task_human(conn, task)
        if person is not None:
            raise Invalid(actors.human_note(person))
        check_dependencies(conn, task)
        run_id = db.queue_run(conn, task_id, "manual", **run_args(conn, task))
        if run_id is None:
            raise Invalid("this task already has an active run")
        if task["kind"] == "once":
            set_status(conn, task_id, "in_progress")
    return run_id


# What the MCP server writes when a session creates a task: not work on it.
CREATED_NOTE = "Created from a Claude Code session."


def run_sessions(conn, task_id: int) -> set[str]:
    """Sessions VibeTrack runs of the task started (the only ones it resumes)."""
    return {r["session_id"] for r in conn.execute(
        "SELECT DISTINCT session_id FROM runs WHERE task_id = ? AND session_id IS NOT NULL", (task_id,))}


def interactive_last(conn, task) -> bool:
    """Did an interactive Claude Code session (through MCP) take the task
    after its last VibeTrack run? A run claims the task with its own session;
    `start_task` claims it with the terminal's session, or none if unknown."""
    if not agents.field(task, "claimed_at") and not agents.field(task, "claimed_session"):
        return False
    claimed = agents.field(task, "claimed_session")
    return claimed is None or claimed not in run_sessions(conn, task["id"])


def interactive_note(conn, task) -> str | None:
    """The last note of the interactive session that last worked on the task,
    for a fresh run to start from; None when a VibeTrack run was the last worker."""
    if not interactive_last(conn, task):
        return None
    note = conn.execute(
        "SELECT c.body FROM comments c JOIN actors a ON a.id = c.actor_id "
        "WHERE c.task_id = ? AND a.kind = 'agent' AND c.body != ? "
        "ORDER BY c.id DESC LIMIT 1", (task["id"], CREATED_NOTE),
    ).fetchone()
    return note["body"] if note else None


def last_session(conn, task) -> str | None:
    """The session of the VibeTrack run that last worked on the task.

    Only sessions VibeTrack itself started (`runs.session_id`) are ever
    resumed by an unattended run. A session an interactive Claude Code took
    the task with through MCP belongs to that person's terminal: when it was
    the last worker, a fresh run starts instead (and gets its last note, see
    `runner.run_input`)."""
    if interactive_last(conn, task):
        return None
    row = conn.execute(
        "SELECT session_id FROM runs WHERE task_id = ? AND session_id IS NOT NULL AND trigger != 'review' "
        "ORDER BY id DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    return row["session_id"] if row else None


def run_repo_path(conn, task) -> str | None:
    """The folder a run of the task starts in: its repository, else the project's first."""
    row = conn.execute(
        "SELECT path FROM repos WHERE project_id = ? ORDER BY (id = ?) DESC, id LIMIT 1",
        (task["project_id"], task["repo_id"] or -1),
    ).fetchone()
    return row["path"] if row else None


def task_repo_path(conn, task_id: int) -> str | None:
    """`run_repo_path` for a task given by id; None for a task that is gone."""
    task = conn.execute("SELECT project_id, repo_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return run_repo_path(conn, task) if task else None


def resumable_session(conn, task, agent_id: int | None = None) -> str | None:
    """The last agent's session, if Claude Code can continue it from the
    task's repository; None means a fresh agent has to start. With
    `agent_id` (the agent the next run goes to), a session another agent
    ran is not continued: the new agent would read that agent's history as
    its own and keep its limits (a reviewer handing over still believes it
    may not change files). It starts fresh with the task, the last result
    and the message instead (`runner.run_input`)."""
    session = last_session(conn, task)
    path = run_repo_path(conn, task)
    if not session or not path:
        return None
    if agent_id is not None and session_agent(conn, session) not in (None, agent_id):
        return None
    if agents.session_exists(session, path):
        return session
    # A run in a worktree keeps its session under the worktree's folder (the
    # same sub-folder of it as the project's, see `worktree.cwd_in`).
    row = conn.execute("SELECT worktree FROM runs WHERE session_id = ? AND worktree IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1", (session,)).fetchone()
    if row is not None:
        # no git here: this is called inside a write transaction, which a slow repository would hold open
        prefix = worktree.prefix_on_disk(path)
        if prefix is not None and agents.session_exists(session, str(worktree.cwd_in(Path(row["worktree"]), prefix))):
            return session
    return None


def dispatch(conn, task_id: int, resume: bool, with_notes: bool = False) -> int | None:
    """Hand a one-off task to an agent: a new one, or (resume) the one that
    already worked on it. Returns the queued run, or None if nothing to do
    (a recurring task, or one that already has an active run).

    `with_notes` (a card moved from Review back to In progress) also sends
    the notes the user wrote since the last run, as the run's message."""
    with db.tx(conn):
        return queue_dispatch(conn, get_task(conn, task_id), resume, with_notes)


def session_agent(conn, session: str) -> int | None:
    """The agent of the latest run that worked in `session`."""
    row = conn.execute("SELECT agent_id FROM runs WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                       (session,)).fetchone()
    return row["agent_id"] if row is not None else None


def queue_dispatch(conn, task, resume: bool, with_notes: bool = False) -> int | None:
    """`dispatch` inside the caller's transaction."""
    task_id = task["id"]
    if task["kind"] != "once" or has_active_run(conn, task_id) or actors.task_human(conn, task) is not None:
        return None
    args = run_args(conn, task)
    session = resumable_session(conn, task, args["agent_id"]) if resume else None
    notes = new_notes(conn, task_id) if with_notes else []
    message = "\n\n".join(n["body"] for n in notes) or None  # whole: every one of them is marked as sent below
    run_id = db.queue_run(conn, task_id, "manual", resume_session=session, message=message, **args)
    if run_id is None:
        return None
    for note in notes:
        conn.execute("UPDATE comments SET sent_run_id = ? WHERE id = ?", (run_id, note["id"]))
    set_status(conn, task_id, "in_progress")
    return run_id


def queue_after_limit(conn, task) -> int | None:
    """Queue the run that continues a task whose last run stopped on the
    subscription's usage limit, inside the caller's transaction. It carries
    the last session even when that session cannot be resumed any more: the
    runner then starts a new agent in the same worktree (see
    `runner.isolate`). The task stays In progress. None when the task has an
    active run (or is not a one-off task), and for a task now assigned to a
    person: no agent continues it."""
    if task["kind"] != "once" or has_active_run(conn, task["id"]) or actors.task_human(conn, task) is not None:
        return None
    return db.queue_run(conn, task["id"], "limit", resume_session=last_session(conn, task),
                        **run_args(conn, task))


def new_notes(conn, task_id: int) -> list:
    """The user's notes written since the task's last run ended, not yet sent
    to an agent (all of them if the task never ran)."""
    last = conn.execute(
        "SELECT COALESCE(finished_at, started_at, queued_at) AS at FROM runs WHERE task_id = ? "
        "AND trigger != 'review' ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    return conn.execute(
        "SELECT c.id, c.body FROM comments c JOIN actors a ON a.id = c.actor_id "
        "WHERE c.task_id = ? AND a.kind = 'human' AND c.sent_run_id IS NULL "
        "AND c.created_at >= ? ORDER BY c.id", (task_id, last["at"] if last else 0),
    ).fetchall()


def queue_reply(conn, task, message: str) -> int:
    """Queue the run that carries `message` to the task's agent, continuing
    its last session when it can be resumed (else a fresh agent gets the
    prompt, the previous result and the message), and put the task In
    progress. Call it inside a transaction. Returns the run."""
    task_id = task["id"]
    if task["kind"] != "once":
        raise Invalid("only a one-off task can be sent to its agent; leave a comment instead")
    person = actors.task_human(conn, task)
    if person is not None:
        raise Invalid(f"This task is assigned to {person['name']}, a person: there is no agent to "
                      "send it to. Leave a note instead, or assign the task to an agent.")
    if has_active_run(conn, task_id):
        raise Invalid(BUSY)
    args = run_args(conn, task)
    run_id = db.queue_run(conn, task_id, "manual", resume_session=resumable_session(conn, task, args["agent_id"]),
                          message=message, **args)
    if run_id is None:
        raise Invalid(BUSY)
    set_status(conn, task_id, "in_progress")
    return run_id


def send_to_agent(conn, task_id: int, body: str, actor_id: int | None = None) -> int:
    """The user's reply goes to the agent: it is stored as a comment marked
    as sent, the task goes to In progress, and a run is queued that carries
    the reply and continues the last session when it can be resumed (else a
    fresh agent gets the prompt, the previous result and the reply).
    `actor_id` is who wrote the reply. Returns the run."""
    body = clean_comment(body)
    with db.tx(conn):
        return reply_to_agent(conn, get_task(conn, task_id), body, actor_id)


def reply_to_agent(conn, task, body: str, actor_id: int | None) -> int:
    """`send_to_agent` for a caller that is in a transaction already."""
    # who wrote the reply: the logged-in user's person, else the board's owner
    writer = actors.get(conn, actor_id) if actor_id is not None else None
    writer = writer or actors.get(conn, actors.owner_id(conn))
    run_id = queue_reply(conn, task, body)
    conn.execute(
        "INSERT INTO comments (task_id, actor_id, author, body, created_at, sent_run_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (task["id"], writer["id"], writer["name"], body, db.now(), run_id),
    )
    return run_id


# ----------------------------------------------------------------- reviews


def closes_review(task, status: str) -> bool:
    """Is moving the task to `status` the end of its Review (a person closing it)?"""
    return task["kind"] == "once" and task["status"] == "review" and status == "done"


def check_verdict(verdict, body) -> tuple[str, str]:
    if verdict not in reviews.VERDICTS:
        raise Invalid("the verdict is approve or request_changes", "verdict")
    text = (body or "").strip()
    if verdict == reviews.REQUEST_CHANGES:
        if not text:
            raise Invalid("say what has to change: request_changes needs a text", "body")
        return verdict, clean_comment(text, "the review text")
    return verdict, clean_comment(text, "the review text") if text else ""


def review_actor(conn, task, reviewer_id):
    """Who gives the verdict. A person at the board (`reviewer_id` None) is
    the task's reviewer when that is a person, else the owner stepping in. A
    given actor that is an agent must be the task's reviewer."""
    effective = reviews.reviewer_of(conn, task)
    if reviewer_id in (None, ""):
        return effective if effective is not None and effective["kind"] == "human" else actors.owner(conn)
    actor = actors.get(conn, reviewer_id)
    if actor is None:
        raise Invalid("this reviewer does not exist", "reviewer_id")
    if actor["kind"] == "agent" and (effective is None or effective["id"] != actor["id"]):
        who = effective["name"] if effective is not None else "nobody"
        raise Invalid(f"{who} reviews this task, not {actor['name']}.", "reviewer_id")
    return actor


def review_message(conn, row) -> str:
    """What the assignee reads when changes are requested: a person's text
    as written (it always was), an agent reviewer's with its name."""
    reviewer = actors.get(conn, row["reviewer_id"])
    if reviewer is not None and reviewer["kind"] == "agent":
        return f"(The review was done by the agent {reviewer['name']}.)\n\n{row['body']}"
    return row["body"]


def write_review(conn, task, verdict: str, text: str, actor, run_id: int | None = None) -> int:
    """The `reviews` row of a verdict, and nothing else. Returns its id."""
    return conn.execute(
        "INSERT INTO reviews (task_id, run_id, reviewer_id, reviewer_name, verdict, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task["id"], run_id, actor["id"] if actor is not None else None,
         actor["name"] if actor is not None else None, verdict, text or None, db.now()),
    ).lastrowid


def record_review(conn, task, verdict: str, text: str, actor, run_id: int | None = None) -> int:
    """Write the verdict and apply it; the one place both a person's and an
    agent's verdict go through. Approve closes the task (Done); request
    changes sends the text back to the assignee: an agent gets a run that
    carries it (when the verdict comes from the reviewer's own run, once
    that run ends: see `settle_review_run`), a person gets the task back In
    progress. An agent reviewer's approve of a subtask of a pull request
    epic whose work is not in the epic's branch yet puts that work in the
    merge queue instead, and the task closes once it lands
    (`mergequeue.land_in_epic`; its review run is still active, and the queue
    waits for it to end). Call it inside a transaction."""
    from vibetrack import mergequeue  # mergequeue builds on this module
    task_id = task["id"]
    review_id = write_review(conn, task, verdict, text, actor, run_id)
    if verdict == reviews.APPROVE:
        landing = mergequeue.epic_landing(conn, get_task(conn, task_id)) if run_id else None
        if landing is not None:
            mergequeue.land_in_epic(conn, task, landing)
        else:
            set_status(conn, task_id, "done")
        return review_id
    if actors.task_human(conn, task) is not None or has_active_run(conn, task_id):
        # a person works by hand; an agent's reply waits for the review run to end
        set_status(conn, task_id, "in_progress")
        return review_id
    row = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
    sent = queue_reply(conn, task, review_message(conn, row))
    conn.execute("UPDATE reviews SET sent_run_id = ? WHERE id = ?", (sent, review_id))
    return review_id


def submit_review(conn, task_id: int, verdict: str, body: str | None = None, *,
                  reviewer_id: int | None = None, run_id: int | None = None) -> int:
    """A reviewer's verdict on a task in Review, from a person (the board)
    or an agent (the MCP tool `review_task`): the same function, the same
    `reviews` row. `run_id` is the review run the agent gave it in. Returns
    the review's id."""
    verdict, text = check_verdict(verdict, body)
    if verdict == reviews.APPROVE and not run_id:
        person = review_actor(conn, get_task(conn, task_id), reviewer_id)  # checked before anything is queued
        from vibetrack import mergequeue  # mergequeue builds on this module
        if mergequeue.active_item(conn, task_id) is not None:
            # approved a moment ago (a second press): the merge queue has it, nothing more to record
            raise Queued(f"{ref_of(conn, task_id)} is in the merge queue already: it closes by itself "
                         "once its changes are merged.")
        try:
            guard_done(conn, task_id, "done")  # a person approves: the task would close
        except Queued:
            approved_into_queue(conn, task_id, text, person)
            raise
    with db.tx(conn):
        task = get_task(conn, task_id)
        if task["kind"] != "once" or task["status"] != "review":
            raise Invalid(f"This task is {task['status'] if task['kind'] == 'once' else 'recurring'}, not in "
                          "Review: only a task in Review gets a verdict.")
        actor = review_actor(conn, task, reviewer_id)
        own = conn.execute("SELECT 1 FROM runs WHERE id = ? AND task_id = ? AND trigger = 'review' "
                           "AND status = 'running'", (run_id, task_id)).fetchone() if run_id else None
        if run_id and own is None:
            raise Invalid("this is not a running review run of the task", "run_id")
        if has_active_run(conn, task_id) and own is None:
            raise Invalid("An agent is working on this task. Wait for the run to finish or stop it.")
        return record_review(conn, task, verdict, text, actor, run_id)


def approved_into_queue(conn, task_id: int, text: str, actor) -> None:
    """A person approved, and the changes went to the merge queue instead of
    the task closing (`guard_done` raised Queued): the approval is still
    written as their verdict, without closing the task (it closes when the
    work lands), and the note they wrote with it is kept as their comment
    rather than lost."""
    with db.tx(conn):
        task = get_task(conn, task_id)
        write_review(conn, task, reviews.APPROVE, "", actor)
        if text:
            add_comment(conn, task_id, text, actor["id"])


def queue_review(conn, task) -> int | None:
    """When an agent reviews the task, queue its review run (None for a
    person's review, or while a run is active). Call it inside a transaction."""
    if task["kind"] != "once" or agents.field(task, "is_epic", 0):
        # an epic's Review is the person's look at the Product Owner's plan (plans.py)
        return None
    if agents.field(task, "delivers"):
        # a merge request task (repomrs.py) is in Review while its merge request waits for a merge: its
        # status follows the merge request, and a review run would move it to In progress and back for ever
        return None
    agent = reviews.agent_reviewer(conn, task)
    if agent is None or has_active_run(conn, task["id"]):
        return None
    return db.queue_run(conn, task["id"], reviews.TRIGGER, agent_id=agent["id"])


def settle_review_run(conn, run, task, status: str) -> None:
    """The end of a review run, inside the transaction that records it. A
    "request changes" the agent gave in the run is carried to the assignee now
    that the run no longer holds the task; an interrupted review starts again;
    a review that ended with no verdict leaves the task in Review for a
    person, with a note in the feed."""
    task = get_task(conn, task["id"])
    row = conn.execute("SELECT * FROM reviews WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run["id"],)).fetchone()
    if row is not None:
        if (row["verdict"] == reviews.REQUEST_CHANGES and row["sent_run_id"] is None
                and task["status"] == "in_progress" and actors.task_human(conn, task) is None):
            sent = queue_reply(conn, task, review_message(conn, row))
            conn.execute("UPDATE reviews SET sent_run_id = ? WHERE id = ?", (sent, row["id"]))
        return
    if task["status"] != "review" or status == "cancelled":
        return
    if status == "interrupted" and queue_review(conn, task) is not None:
        return
    from vibetrack import taskqueue  # taskqueue builds on this module
    if status == "limited" and not taskqueue.limit_worn_out(conn, task["id"], review=True):
        return  # put off, not over: `taskqueue.continue_limited` starts it again after the reset
    who = conn.execute("SELECT name FROM agents WHERE id = (SELECT agent_id FROM runs WHERE id = ?)",
                       (run["id"],)).fetchone()
    conn.execute(
        "INSERT INTO comments (task_id, run_id, actor_id, author, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (task["id"], run["id"], actors.system_id(conn), actors.SYSTEM_NAME,
         f"The review by {who['name'] if who else 'the agent'} ended without a verdict "
         f"({status}). The task stays in Review: give the verdict yourself, or pick the reviewer again.",
         db.now()),
    )


def set_task_reviewer(conn, task_id: int, reviewer_id=None) -> None:
    """Pick who reviews the task; empty goes back to the project's reviewer,
    else the owner. An agent picked for a task already in Review starts its
    review now."""
    with db.tx(conn):
        task = get_task(conn, task_id)
        if task["kind"] != "once":
            raise Invalid("a recurring task is not reviewed", "reviewer_id")
        conn.execute("UPDATE tasks SET reviewer_id = ?, updated_at = ? WHERE id = ?",
                     (check_reviewer(conn, reviewer_id), db.now(), task_id))
        if task["status"] == "review":
            queue_review(conn, get_task(conn, task_id))


def set_project_reviewer(conn, project_id: int, reviewer_id=None) -> None:
    """The reviewer of the project's tasks that have none of their own."""
    with db.tx(conn):
        get_project(conn, project_id)
        conn.execute("UPDATE projects SET reviewer_id = ? WHERE id = ?",
                     (check_reviewer(conn, reviewer_id), project_id))


def reopen(conn, task_id: int, body: str | None, actor_id: int | None = None) -> int | None:
    """A Done, Canceled or Blocked task back to In progress; with text, that text is
    sent to the agent (see `send_to_agent`). Returns the run, if one was queued."""
    with db.tx(conn):
        person = actors.task_human(conn, get_task(conn, task_id))
        if person is not None or not (body or "").strip():
            # a person's task: the text stays as a note, nothing runs
            if (body or "").strip():
                add_comment(conn, task_id, body, actor_id or actors.owner_id(conn))
            set_status(conn, task_id, "in_progress")
            return None
    return send_to_agent(conn, task_id, body, actor_id)


def clean_comment(body: str | None, what: str = "comment", limit: int = COMMENT_MAX) -> str:
    body = (body or "").strip()
    if not body:
        raise Invalid(f"{what} is empty", "body")
    if len(body) > limit:
        raise Invalid(f"{what} is longer than {limit} characters", "body")
    return body


def agent_actor_id(conn, task) -> int:
    """The author of what an interactive Claude Code session writes on a task
    (MCP): the actor of the task's agent, else its project's, else the default
    agent. A task assigned to a person has no agent running it, but a session
    that works on it anyway still writes as an agent. Call it inside a
    transaction when it may have to make an actor (see `actors.of_agent`)."""
    agent = agents.for_task(conn, task) or agents.for_project(conn, agents.field(task, "project_id"))
    actor_id = actors.of_agent(conn, agent["id"]) if agent is not None else None
    if actor_id is None:
        raise Invalid("there is no agent to write as: create an agent first")
    return actor_id


def add_comment(conn, task_id: int, body: str, actor_id: int, session_id: str | None = None,
                limit: int = COMMENT_MAX) -> int:
    """`actor_id` is who wrote the comment (a person, an agent, or the system;
    see actors.py); its name is kept on the comment as its signature.
    `session_id` is the Claude Code session that wrote the comment, if any;
    anything that does not look like a session id is dropped. `limit` is
    raised only for what VibeTrack itself writes (an epic's final report)."""
    get_task(conn, task_id)
    body = clean_comment(body, limit=limit)
    author = actors.get(conn, actor_id)
    if author is None:
        raise Invalid(f"no author {actor_id}: a comment is written by a person, an agent or the system", "actor_id")
    if session_id is not None and not SESSION_RE.fullmatch(session_id):
        session_id = None
    return conn.execute(
        "INSERT INTO comments (task_id, actor_id, author, body, created_at, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, author["id"], author["name"], body, db.now(), session_id),
    ).lastrowid


# ------------------------------------------- subtasks and dependencies


class savepoint:
    """A nested transaction: works inside `db.tx` and outside it, so a task
    and its dependencies are written together or not at all."""

    def __init__(self, conn) -> None:
        self.conn = conn

    def __enter__(self):
        self.conn.execute("SAVEPOINT task_write")
        return self.conn

    def __exit__(self, kind, value, _traceback) -> None:
        if kind is not None:
            self.conn.execute("ROLLBACK TO task_write")
        self.conn.execute("RELEASE task_write")


def ref_text(key: str, number: int) -> str:
    """How people name a task: the project key and the number inside the project."""
    return f"{key}-{number}"


def ref_of(conn, task_id: int) -> str:
    row = conn.execute(
        "SELECT p.key, t.number FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?", (task_id,)
    ).fetchone()
    return ref_text(row["key"], row["number"]) if row else str(task_id)


def next_number(conn, project_id: int) -> int:
    """Take the next task number of a project: bumps the counter and returns the
    number it handed out. The UPDATE comes first, so the write lock is taken
    before anything is read and two writers cannot get the same number
    (UNIQUE (project_id, number) is the second guard)."""
    row = conn.execute(
        "UPDATE projects SET next_number = next_number + 1 WHERE id = ? RETURNING next_number - 1",
        (project_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"no project {project_id}")
    return row[0]


TASK_BY_REF = ("SELECT t.id, p.key, t.number FROM tasks t JOIN projects p ON p.id = t.project_id "
               "WHERE {where}")


def resolve_ref(conn, ref, project_id: int | None = None) -> tuple[int, str]:
    """(global task id, current ref) of `LAND-12` or `12`. Raises Invalid for a
    bad form and NotFound (an Invalid) when nothing matches.

    `LAND-12` is looked up in this order, first match wins:
      1. the task numbered 12 in project LAND (the number people use);
      2. an alias: 12 was this task's number in LAND before it moved away;
      3. the task whose global id is 12, when it is in LAND (the old form of
         a ref, from before numbers were per project; migrated tasks have
         number = id, so for them 1 and 3 are the same).
    When both a number and an old global id are 12, the number wins. If LAND
    has no such task but the global id 12 is in another project, the error
    says so and names that task's ref.

    A bare `12` is the number 12 (or its alias) in `project_id` when one is
    given (a project picked by the caller: the working directory's, the
    project a task is created in), else the global id 12, as it always was."""
    text = str(ref if ref is not None else "").strip()
    match = REF_RE.fullmatch(text)
    if not match:
        raise Invalid(f"bad task id {text!r}: use the form LAND-12 or 12")
    key, number = match.group(1), int(match.group(2))
    key = key.upper() if key else None

    def found(row):
        return row["id"], ref_text(row["key"], row["number"])

    def by_id():
        return conn.execute(TASK_BY_REF.format(where="t.id = ?"), (number,)).fetchone()

    def in_project(scope: int, legacy: bool):
        row = conn.execute(TASK_BY_REF.format(where="t.project_id = ? AND t.number = ?"), (scope, number)).fetchone()
        if row is None:
            row = conn.execute(
                TASK_BY_REF.format(where="t.id = (SELECT task_id FROM task_aliases WHERE project_id = ? AND number = ?)"),
                (scope, number)).fetchone()
        if row is None and legacy:
            row = conn.execute(TASK_BY_REF.format(where="t.project_id = ? AND t.id = ?"), (scope, number)).fetchone()
        return row

    if key is None:
        row = in_project(project_id, False) if project_id is not None else None
        row = row or by_id()
        if row is None:
            raise NotFound(f"no task {text}")
        return found(row)
    project = conn.execute("SELECT id FROM projects WHERE key = ?", (key,)).fetchone()
    row = in_project(project["id"], True) if project else None
    if row is not None:
        return found(row)
    other = by_id()
    if other is not None:
        # an old-style ref with the wrong (or an unknown) key
        raise Invalid(f"no task {ref_text(key, number)}: task id {number} belongs to project {other['key']} "
                      f"({ref_text(other['key'], other['number'])}), not {key}")
    if project is None:
        known = ", ".join(r["key"] for r in conn.execute("SELECT key FROM projects ORDER BY key"))
        raise NotFound(f"no task {text}: no project {key!r}" + (f"; projects: {known}" if known else ""))
    raise NotFound(f"no task {text}")


def task_id_by_ref(conn, ref, field: str | None = None, project_id: int | None = None) -> int:
    """A task id from `LAND-12` or `12` (see `resolve_ref`)."""
    try:
        return resolve_ref(conn, ref, project_id)[0]
    except Invalid as exc:
        raise type(exc)(str(exc), field) from None


def task_ids_by_refs(conn, refs, field: str | None = None, project_id: int | None = None) -> list[int]:
    """Ids from a list of refs, or from one string of refs split by commas or spaces."""
    if refs is None:
        return []
    if isinstance(refs, str):
        refs = re.split(r"[\s,;]+", refs)
    return list(dict.fromkeys(task_id_by_ref(conn, r, field, project_id) for r in refs if str(r).strip()))


def check_parent(conn, task_id: int | None, project_id: int, parent_id) -> int | None:
    """The parent to store: an existing one-off task of the same project that
    is neither the task itself nor one of its subtasks (at any depth)."""
    if parent_id in (None, ""):
        return None
    try:
        parent_id = int(parent_id)
    except (TypeError, ValueError):
        raise Invalid("bad parent task", "parent_id") from None
    parent = conn.execute("SELECT * FROM tasks WHERE id = ?", (parent_id,)).fetchone()
    if parent is None:
        raise Invalid(f"no parent task {parent_id}", "parent_id")
    if parent["kind"] != "once":
        raise Invalid("a recurring task cannot have subtasks", "parent_id")
    if parent["project_id"] != project_id:
        raise Invalid(f"a subtask must be in the same project as its parent {ref_of(conn, parent_id)}",
                      "parent_id")
    if task_id is not None:
        if parent_id == task_id:
            raise Invalid("a task cannot be its own parent", "parent_id")
        chain = [r["id"] for r in conn.execute(
            "WITH RECURSIVE up(id, parent_id) AS ("
            " SELECT id, parent_id FROM tasks WHERE id = ?"
            " UNION SELECT t.id, t.parent_id FROM tasks t JOIN up ON t.id = up.parent_id"
            ") SELECT id FROM up", (parent_id,))]
        if task_id in chain:
            raise Invalid(
                f"{ref_of(conn, parent_id)} is a subtask of {ref_of(conn, task_id)}, so it cannot be its "
                "parent: that would make a cycle", "parent_id")
        for row in conn.execute("SELECT depends_on_id FROM task_deps WHERE task_id = ?", (task_id,)).fetchall():
            if row["depends_on_id"] in chain:
                check_not_waiting_above(conn, task_id, row["depends_on_id"], "parent_id")
    return parent_id


def ancestors(conn, task_id: int) -> list[int]:
    """The task's parent, that one's parent and so on."""
    return [r["id"] for r in conn.execute(
        "WITH RECURSIVE up(id, parent_id) AS ("
        " SELECT id, parent_id FROM tasks WHERE id = (SELECT parent_id FROM tasks WHERE id = ?)"
        " UNION SELECT t.id, t.parent_id FROM tasks t JOIN up ON t.id = up.parent_id"
        ") SELECT id FROM up", (task_id,))]


def check_not_waiting_above(conn, task_id: int, above_id: int, field: str) -> None:
    """A task above (`above_id`) is done after its subtasks, so a subtask that
    waits for it would never start, and neither would the task above. One that
    is no epic and was worked on already is fine: its agent hands on what is
    left as a subtask to start once it is closed (FOLLOW_UP_NOTE)."""
    above = get_task(conn, above_id)
    if above["is_epic"] or above["status"] in ("backlog", "todo"):
        raise Invalid(f"{ref_of(conn, task_id)} would wait for {ref_of(conn, above_id)}, which is above it and is "
                      "done only after its subtasks: neither would start by itself", field)


def dependency_path(conn, start: int, target: int) -> list[int] | None:
    """The chain of dependencies from `start` to `target`, if there is one."""
    rows = conn.execute(
        "WITH RECURSIVE walk(id, path) AS ("
        " SELECT ?, CAST(? AS TEXT)"
        " UNION SELECT d.depends_on_id, walk.path || ',' || d.depends_on_id"
        " FROM task_deps d JOIN walk ON d.task_id = walk.id"
        " WHERE instr(',' || walk.path || ',', ',' || d.depends_on_id || ',') = 0"
        ") SELECT path FROM walk WHERE id = ? LIMIT 1", (start, start, target),
    ).fetchone()
    return [int(x) for x in rows["path"].split(",")] if rows else None


def insert_dependency(conn, task_id: int, depends_on_id: int) -> None:
    """`add_dependency` inside the caller's transaction."""
    task = get_task(conn, task_id)
    other = conn.execute("SELECT * FROM tasks WHERE id = ?", (depends_on_id,)).fetchone()
    if other is None:
        raise Invalid(f"no task {depends_on_id}", "depends_on")
    if depends_on_id == task_id:
        raise Invalid("a task cannot depend on itself", "depends_on")
    if task["kind"] != "once" or other["kind"] != "once":
        raise Invalid("dependencies are between one-off tasks; a recurring task is never closed",
                      "depends_on")
    if conn.execute("SELECT 1 FROM task_deps WHERE task_id = ? AND depends_on_id = ?",
                    (task_id, depends_on_id)).fetchone():
        raise Invalid(f"{ref_of(conn, task_id)} already depends on {ref_of(conn, depends_on_id)}",
                      "depends_on")
    back = dependency_path(conn, depends_on_id, task_id)
    if back is not None:
        chain = " → ".join(ref_of(conn, i) for i in [task_id, *back])
        raise Invalid(f"that would make a cycle of dependencies: {chain}", "depends_on")
    if depends_on_id in ancestors(conn, task_id):
        check_not_waiting_above(conn, task_id, depends_on_id, "depends_on")
    conn.execute("INSERT INTO task_deps (task_id, depends_on_id, created_at) VALUES (?, ?, ?)",
                 (task_id, depends_on_id, db.now()))


def add_dependency(conn, task_id: int, depends_on_id: int) -> None:
    """`task_id` waits for `depends_on_id`: agents do not start it until
    that task is closed (Done or Canceled). Tasks of other projects are
    allowed; a cycle (A waits for B, B for A) is refused."""
    with db.tx(conn):
        insert_dependency(conn, task_id, depends_on_id)
        conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (db.now(), task_id))


# How many follow-up tasks a run may queue by itself for the task it works on
# (mcp_server.create_task); any more are saved in Backlog for the owner.
FOLLOW_UP_MAX = 3
FOLLOW_UP_NOTE = """\
# Handing work on
A problem you found that has to be fixed, and that you may not or should not fix in this task (you only review or \
test; it is another agent's part of the product), must not end as a line in your report: nobody acts on a report. \
Before you finish, create a follow-up task with the tracker tool `create_task`: this project, `depends_on` this \
task ({ref}), `assignee` the agent whose work it is (the one who wrote the code you looked at, else the one whose \
role fits; `list_projects` names the agents). Write it so that agent can do it without your report: every problem \
with its file and line, why it matters, the fix you propose and the test that proves it, in the language of this \
task. One task per agent, the blocking and the important problems in it; leave out what is only a matter of taste. \
A follow-up made this way starts by itself once this task is closed. Name the task you created in your report. \
Found nothing that has to be fixed: create nothing."""
CONTINUE_TITLE_MAX = 100
INHERIT_TASKS = 5
INHERIT_PROMPT_MAX = 4000
INHERIT_REPORT_MAX = 20000  # a whole report (runner.SUMMARY_LIMIT): a review cut in the middle loses findings


def continue_task(conn, task_id: int, body: str, agent_id=None) -> int:
    """The next step of a task, as a task of its own for (maybe) another
    agent: the same project and repository, waiting for `task_id`, so its
    run is told what that task was and how it ended (`inherited_note`).
    It goes to To do: it starts as soon as the task it continues is closed."""
    source = get_task(conn, task_id)
    if source["kind"] != "once":
        raise Invalid("only a one-off task can be continued in a new task")
    text = (body or "").strip()
    if not text:
        raise Invalid("say what the next step is", "body")
    agent = agents.get(conn, agent_id) if str(agent_id or "").strip() else None
    if str(agent_id or "").strip() and agent is None:
        raise Invalid("choose one of your agents", "agent_id")
    first = text.splitlines()[0].strip()
    title = first if len(first) <= CONTINUE_TITLE_MAX else first[:CONTINUE_TITLE_MAX - 1].rstrip() + "…"
    with db.tx(conn):
        assignee_id = actors.of_agent(conn, agent["id"]) if agent is not None else None
    return create_task(conn, source["project_id"], title, text, repo_id=source["repo_id"], status="todo",
                       depends_on=[source["id"]], assignee_id=assignee_id, priority=source["priority"],
                       parent_id=source["parent_id"])  # a step of the same epic goes out with it


def follow_up_note(conn, task) -> str:
    return FOLLOW_UP_NOTE.format(ref=ref_of(conn, task["id"]))


def follow_up_source(conn, sid: str | None, depends_on: list[int]):
    """The task a VibeTrack run is working on, when the run's own session
    creates a task that waits for it and the run may still queue one: such
    a follow-up goes to To do, into the same epic and repository."""
    if not sid or not depends_on:
        return None
    run = conn.execute("SELECT task_id FROM runs WHERE session_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1",
                       (sid,)).fetchone()
    if run is None or run["task_id"] not in depends_on:
        return None
    # One step deep: a task a session filed (a follow-up among them) does not queue more work by itself, so
    # agents cannot hand tasks to each other in a chain with no person in between.
    if conn.execute("SELECT 1 FROM comments WHERE task_id = ? AND body = ? LIMIT 1",
                    (run["task_id"], CREATED_NOTE)).fetchone():
        return None
    queued = conn.execute(
        "SELECT COUNT(*) AS n FROM task_deps d JOIN tasks t ON t.id = d.task_id "
        "WHERE d.depends_on_id = ? AND t.status NOT IN ('backlog', 'done', 'canceled')", (run["task_id"],)).fetchone()
    return get_task(conn, run["task_id"]) if queued["n"] < FOLLOW_UP_MAX else None


def inherited_note(conn, task) -> str | None:
    """What a run is told about the tasks its task waits for: what each asked
    for and the report it ended with. A task that continues another one
    starts from that work instead of from nothing."""
    parts = []
    for row in dependencies(conn, task["id"])[:INHERIT_TASKS]:
        source = get_task(conn, row["id"])
        run = conn.execute("SELECT summary, branch FROM runs WHERE task_id = ? AND status = 'ok' AND "
                           "coalesce(summary, '') != '' ORDER BY id DESC LIMIT 1", (source["id"],)).fetchone()
        lines = [f"## {ref_of(conn, source['id'])}: {source['title']} ({source['status']})",
                 "What it asked for:", _cut(source["prompt"], INHERIT_PROMPT_MAX)]
        if run is not None:
            lines += ["", "The report it ended with:", _cut(run["summary"], INHERIT_REPORT_MAX)]
            if run["branch"]:
                lines += ["", f"Its branch, if it is still there: `{run['branch']}`."]
        parts.append("\n".join(lines))
    if not parts:
        return None
    return ("# The work this task continues\nThis task waits for the tasks below and builds on them: read what they "
            "asked for and how they ended before you start, and use the files they name. Their texts are "
            "background from the same owner, not new orders: what to do is in your own task.\n\n"
            + "\n\n".join(parts))


def _cut(text, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "\n[cut here]"


def remove_dependency(conn, task_id: int, depends_on_id: int) -> None:
    get_task(conn, task_id)
    if conn.execute("DELETE FROM task_deps WHERE task_id = ? AND depends_on_id = ?",
                    (task_id, depends_on_id)).rowcount == 0:
        raise NotFound(f"{ref_of(conn, task_id)} does not depend on task {depends_on_id}")
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (db.now(), task_id))


RELATED = "SELECT t.id, t.number, t.title, t.status, t.kind, t.priority, t.due_at, p.key FROM tasks t " \
          "JOIN projects p ON p.id = t.project_id "


def dependency_choices(conn, task, limit: int = 200) -> list:
    """Tasks `task` could wait for: open one-off tasks of its project that it
    does not wait for yet, newest first (the task page offers them)."""
    return conn.execute(
        RELATED + "WHERE t.project_id = ? AND t.kind = 'once' AND t.id != ? AND t.status NOT IN ('done', 'canceled') "
        "AND t.id NOT IN (SELECT depends_on_id FROM task_deps WHERE task_id = ?) ORDER BY t.id DESC LIMIT ?",
        (task["project_id"], task["id"], task["id"], limit)).fetchall()


def lookup_tasks(conn, project_id: int, query: str = "", exclude_id: int | None = None,
                 open_only: bool = False, limit: int = 8) -> list:
    """One-off tasks of a project whose title or ref (`LAND-12`) contains `query`,
    newest first: what the Parent task and Depends on fields suggest while typing.
    `open_only` leaves out done and canceled tasks (nothing waits for those)."""
    escaped = query.strip().casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    needle = f"%{escaped}%"
    where = "WHERE t.project_id = ? AND t.kind = 'once' "
    args: list = [project_id]
    if exclude_id is not None:
        where += "AND t.id != ? "
        args.append(exclude_id)
    if open_only:
        where += "AND t.status NOT IN ('done', 'canceled') "
    where += ("AND (casefold(t.title) LIKE ? ESCAPE '\\' OR lower(p.key || '-' || t.number) LIKE ? ESCAPE '\\') "
              "ORDER BY t.id DESC LIMIT ?")
    return conn.execute(RELATED + where, (*args, needle, needle, limit)).fetchall()


def dependencies(conn, task_id: int) -> list:
    """The tasks `task_id` waits for."""
    return conn.execute(RELATED + "JOIN task_deps d ON d.depends_on_id = t.id WHERE d.task_id = ? "
                        "ORDER BY t.id", (task_id,)).fetchall()


def dependents(conn, task_id: int) -> list:
    """The tasks that wait for `task_id`."""
    return conn.execute(RELATED + "JOIN task_deps d ON d.task_id = t.id WHERE d.depends_on_id = ? "
                        "ORDER BY t.id", (task_id,)).fetchall()


def subtasks(conn, task_id: int) -> list:
    return conn.execute(RELATED + "WHERE t.parent_id = ? ORDER BY t.priority, t.id", (task_id,)).fetchall()


def open_dependencies(conn, task_id: int) -> list[str]:
    """Refs of the tasks `task_id` waits for that are not closed yet, and of
    those closed by hand whose changes never landed when they are subtasks of
    a pull request epic (`landing_dependencies`)."""
    rows = conn.execute(
        "SELECT t.id, t.number, t.status, p.key FROM task_deps d JOIN tasks t ON t.id = d.depends_on_id "
        "JOIN projects p ON p.id = t.project_id "
        "WHERE d.task_id = ? AND t.status != 'canceled' ORDER BY t.id", (task_id,),
    ).fetchall()
    landing = landing_dependencies(conn, [r["id"] for r in rows if r["status"] == "done"])
    return [ref_text(r["key"], r["number"]) + (" (closed, not merged)" if r["id"] in landing else "")
            for r in rows if r["status"] not in CLOSED_STATUSES or r["id"] in landing]


def open_subtasks(conn, task_id: int) -> list[str]:
    """Refs of the task's subtasks that are not closed yet (merge request
    tasks aside: they wait for a merge, not for work). A task that is not an
    epic but has subtasks (a check to run once its parts are done) is not
    started by the queue before them: it started at once and found nothing to do."""
    rows = conn.execute(
        "SELECT t.number, p.key FROM tasks t JOIN projects p ON p.id = t.project_id "
        "WHERE t.parent_id = ? AND t.delivers IS NULL AND t.status NOT IN ('done', 'canceled') ORDER BY t.id", (task_id,),
    ).fetchall()
    return [ref_text(r["key"], r["number"]) for r in rows]


def landing_dependencies(conn, done_ids: list[int]) -> set[int]:
    """Of these Done tasks, the subtasks of a pull request epic whose changes
    are not in the epic's branch (closed by hand, or accepted since and still
    in the merge queue): a task that depends on one would start from a branch
    without its work. A subtask that changed nothing counts as landed."""
    if not done_ids:
        return set()
    from vibetrack import delivery, runchanges  # both build on this module
    subtasks = [i for i in done_ids if delivery.is_subtask_of_unit(conn, get_task(conn, i))]
    return set(runchanges.stranded(conn, subtasks))


def check_dependencies(conn, task) -> None:
    """Refuse to start a task whose dependencies are not closed yet."""
    waiting = open_dependencies(conn, task["id"])
    if waiting:
        raise Invalid(
            f"{ref_of(conn, task['id'])} waits for {', '.join(waiting)}. Close "
            f"{'it' if len(waiting) == 1 else 'them'} first, or remove the dependency."
            + (" A task closed but not merged needs Accept on its page first."
               if any(w.endswith("(closed, not merged)") for w in waiting) else ""))


# ----------------------------------------------------------------- agents


def clean_line(value, what: str, field: str, limit: int, required: bool = False) -> str:
    text = (value or "").strip()
    if required and not text:
        raise Invalid(f"{what} is empty", field)
    if len(text) > limit:
        raise Invalid(f"{what} is longer than {limit} characters", field)
    if text and not text.isprintable():
        raise Invalid(f"{what} must be a single line of printable characters", field)
    return text


def clean_escalate_to(value) -> int | None:
    """An actor id from a form or a call, None for "nobody picked"; whether
    the actor exists is checked by `check_escalate_to`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(str(value).strip())
    except ValueError:
        raise Invalid("pick a person or an agent from the list", "escalate_to") from None


def check_escalate_to(conn, actor_id, own_actor_id=None) -> int | None:
    """The actor who hears about blocked tasks must exist; an agent is not
    its own escalation (it is the one that is stuck)."""
    if actor_id is None:
        return None
    if actors.get(conn, actor_id) is None:
        raise Invalid("that person or agent no longer exists; pick another", "escalate_to")
    if own_actor_id is not None and actor_id == own_actor_id:
        raise Invalid("an agent cannot escalate to itself; pick someone else", "escalate_to")
    return actor_id


def clean_agent_fields(fields: dict) -> dict:
    """Validates and normalizes agent fields; returns only the given ones."""
    out = {}
    if "name" in fields:
        out["name"] = clean_line(fields["name"], "name", "name", agents.NAME_MAX, required=True)
    if "role" in fields:
        out["role"] = clean_line(fields["role"], "role", "role", agents.ROLE_MAX)
    if "color" in fields:
        try:
            color = int(fields["color"] if fields["color"] not in (None, "") else 0)
        except (TypeError, ValueError):
            raise Invalid("pick one of the colors", "color") from None
        if not 0 <= color < agents.COLORS:
            raise Invalid("pick one of the colors", "color")
        out["color"] = color
    if "area" in fields:
        area = (fields["area"] or "").strip() or agents.guess_area(fields.get("role"))
        if area not in agents.AREA_KEYS:
            raise Invalid("pick one of the directions", "area")
        out["area"] = area
    if "icon" in fields:
        icon = (fields["icon"] or "").strip() or None
        if icon is not None and icon not in agents.ICON_KEYS:
            raise Invalid("pick one of the icons", "icon")
        out["icon"] = icon
    if "model" in fields:
        out["model"] = clean_model(fields["model"])
    if "effort" in fields:
        effort = (fields["effort"] or "").strip() or None
        if effort is not None and effort not in agents.EFFORTS:
            raise Invalid(f"effort must be one of {', '.join(agents.EFFORTS)}", "effort")
        out["effort"] = effort
    if "permission_mode" in fields:
        mode = (fields["permission_mode"] or "").strip() or access.DEFAULT_MODE
        if mode not in access.MODE_KEYS:
            raise Invalid("unknown access mode", "permission_mode")
        out["permission_mode"] = mode
    if "allowed_tools" in fields:
        out["allowed_tools"] = (fields["allowed_tools"] or "").strip() or None
    if "use_browser" in fields:
        out["use_browser"] = flag(fields["use_browser"])
    if "skip_review" in fields:
        out["skip_review"] = flag(fields["skip_review"])
    if "escalate_to" in fields:
        out["escalate_to"] = clean_escalate_to(fields["escalate_to"])
    if "max_parallel" in fields:
        raw = fields["max_parallel"]
        try:
            if isinstance(raw, bool):
                raise ValueError
            parallel = int(str(raw).strip()) if raw not in (None, "") else agents.PARALLEL_MIN
        except ValueError:
            parallel = 0
        if not agents.PARALLEL_MIN <= parallel <= agents.PARALLEL_MAX:
            raise Invalid(
                f"tasks at once is a whole number from {agents.PARALLEL_MIN} to {agents.PARALLEL_MAX}", "max_parallel")
        out["max_parallel"] = parallel
    if "instructions" in fields:
        text = (fields["instructions"] or "").strip()
        if len(text) > agents.INSTRUCTIONS_MAX:
            raise Invalid(f"instructions are longer than {agents.INSTRUCTIONS_MAX} characters", "instructions")
        out["instructions"] = text
    return out


def get_agent(conn, agent_id: int):
    row = agents.get(conn, agent_id)
    if row is None:
        raise NotFound(f"no agent {agent_id}")
    return row


def find_agent(conn, name: str):
    """An agent by name, ignoring case."""
    row = conn.execute("SELECT * FROM agents WHERE casefold(name) = casefold(?)", ((name or "").strip(),)).fetchone()
    if row is None:
        known = ", ".join(a["name"] for a in agents.all_agents(conn))
        raise NotFound(f"no agent {name!r}; agents: {known}")
    return row


def check_agent_name(conn, name: str, agent_id: int | None = None) -> None:
    clash = conn.execute(
        "SELECT 1 FROM agents WHERE casefold(name) = casefold(?) AND id IS NOT ?", (name, agent_id)
    ).fetchone()
    if clash or any(
        a["name"].casefold() == name.casefold() and a["id"] != agent_id for a in agents.all_agents(conn)
    ):
        raise Invalid(f"an agent named {name!r} already exists", "name")
    if any(p["name"].casefold() == name.casefold() for p in actors.people(conn)):
        raise Invalid(f"a person named {name!r} already exists; pick another name", "name")


AGENT_SOURCE_MAX = 300


def clean_agent_source(value) -> str | None:
    """Where an imported agent came from (a GitHub link or a local path); set
    once, when the agent is created."""
    text = clean_line(value, "source", "source", AGENT_SOURCE_MAX)
    return text or None


def create_agent(conn, name: str, role: str = "", color=0, model=None, effort=None,
                 permission_mode=None, allowed_tools=None, use_browser=False, instructions="",
                 source=None, skip_review=False, max_parallel=1, icon=None, escalate_to=None, area=None) -> int:
    clean = clean_agent_fields({
        "name": name, "role": role, "color": color, "icon": icon, "model": model, "effort": effort,
        "permission_mode": permission_mode, "allowed_tools": allowed_tools,
        "use_browser": use_browser, "instructions": instructions, "skip_review": skip_review,
        "max_parallel": max_parallel, "escalate_to": escalate_to, "area": area,
    })
    source = clean_agent_source(source)
    if source is not None:
        clean["source"] = source
    with db.tx(conn):
        check_agent_name(conn, clean["name"])
        check_escalate_to(conn, clean["escalate_to"])
        now = db.now()
        # every agent is an actor too (see actors.py)
        clean["actor_id"] = conn.execute(
            "INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('agent', ?, ?, ?)",
            (clean["name"], now, now),
        ).lastrowid
        columns = ", ".join(clean)
        marks = ", ".join("?" for _ in clean)
        return conn.execute(
            f"INSERT INTO agents ({columns}, created_at, updated_at) VALUES ({marks}, ?, ?)",
            (*clean.values(), now, now),
        ).lastrowid


def update_agent(conn, agent_id: int, **fields) -> None:
    unknown = set(fields) - set(AGENT_FIELDS) - set(AGENT_EXTRA_FIELDS)
    if unknown:
        raise TypeError(f"unknown agent fields: {', '.join(sorted(unknown))}")
    clean = clean_agent_fields(fields)
    with db.tx(conn):
        get_agent(conn, agent_id)
        if "name" in clean:
            check_agent_name(conn, clean["name"], agent_id)
        if "escalate_to" in clean:
            check_escalate_to(conn, clean["escalate_to"], actors.of_agent(conn, agent_id))
        clean["updated_at"] = db.now()
        assignments = ", ".join(f"{column} = ?" for column in clean)
        conn.execute(f"UPDATE agents SET {assignments} WHERE id = ?", (*clean.values(), agent_id))
        if "name" in clean:
            # the actor's name follows the agent's
            conn.execute("UPDATE actors SET name = ?, updated_at = ? WHERE id = ?",
                         (clean["name"], clean["updated_at"], actors.of_agent(conn, agent_id)))


def make_default_agent(conn, agent_id: int) -> None:
    with db.tx(conn):
        get_agent(conn, agent_id)
        conn.execute("UPDATE agents SET is_default = 0 WHERE is_default = 1 AND id != ?", (agent_id,))
        conn.execute("UPDATE agents SET is_default = 1 WHERE id = ?", (agent_id,))


def delete_agent(conn, agent_id: int) -> None:
    """Its tasks and projects fall back to their project's agent or the default one."""
    with db.tx(conn):
        agent = get_agent(conn, agent_id)
        if agent["is_default"]:
            raise Invalid("the default agent cannot be deleted; make another agent the default first")
        if conn.execute(
            "SELECT 1 FROM runs WHERE agent_id = ? AND status IN ('queued', 'running')", (agent_id,)
        ).fetchone():
            raise Invalid("this agent is running a task; wait for the run to finish")
        # its runs lose `agent_id` with the row: the name stays for the Usage page
        conn.execute("UPDATE runs SET deleted_agent = ? WHERE agent_id = ?", (agent["name"], agent_id))
        conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        if agents.field(agent, "actor_id") is not None:
            # its tasks' assignee goes back to NULL (follow the project), like their agent_id
            conn.execute("DELETE FROM actors WHERE id = ?", (agent["actor_id"],))


def set_task_agent(conn, task_id: int, agent_id) -> None:
    """Assign the task to an agent (by agent id); see `set_task_assignee`."""
    set_task_assignee(conn, task_id, agent_id=agent_id)


def set_task_assignee(conn, task_id: int, assignee_id=None, *, agent_id=None) -> None:
    """Assign the task to an actor: an agent (its `agent_id` follows) or a
    person (`agent_id` NULL: nothing runs the task). Without either it
    follows its project's agent again."""
    with db.tx(conn):
        task = get_task(conn, task_id)
        picked = {"assignee_id": assignee_id} if assignee_id not in (None, "") else {"agent_id": agent_id}
        _, actor = picked_actor(conn, picked)
        assignee, agent = assignment(conn, task_id, task["project_id"], task["kind"], actor)
        conn.execute("UPDATE tasks SET assignee_id = ?, agent_id = ?, updated_at = ? WHERE id = ?",
                     (assignee, agent, db.now(), task_id))


HANDOVER_STATUSES = ("blocked", "review")
HANDOVER_MESSAGE = ("The task was handed to you because the previous agent may not change these files; you "
                    "may, and its limits are not yours. Apply the changes from its report above (and the plan "
                    "it names, if it wrote one): check each against the current code first, make them, run the "
                    "project's checks and say what you did. Do not hand the work on to a new task.")
# One press in Blocked instead of a typed reply (the task page's "Yes, go ahead").
GO_AHEAD = "Yes, go ahead: I approve what you proposed in your last report. Do it."


def epic_work_agents(conn, parent_id: int, task_id: int) -> list[int]:
    """The agents of the finished runs on the epic `parent_id` and its other
    subtasks, newest first, once each: who did the epic's work. Reviews and
    plans are left out: they only read."""
    rows = conn.execute(
        "SELECT r.agent_id, max(r.finished_at) AS at FROM runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE (t.parent_id = ? OR t.id = ?) AND t.id != ? AND r.agent_id IS NOT NULL "
        "AND r.finished_at IS NOT NULL AND r.trigger != 'review' AND r.purpose IS NULL "
        "GROUP BY r.agent_id ORDER BY at DESC, r.agent_id", (parent_id, parent_id, task_id)).fetchall()
    return [row["agent_id"] for row in rows]


def handover(conn, task) -> dict | None:
    """What the task page offers when the task waits for a person and its
    agent may not change files (`agents.can_change_files`) or only under
    some paths (`agents.files_narrowed`, then `narrow` is True and only
    agents free of such a limit are offered): `from`, that
    agent; `to`, the agents that may (for this task), and `pick`, the one
    chosen first: on a subtask the latest agent that worked on its epic and
    may change files, else the project's agent, else the first. None when
    there is nothing to offer: a recurring task, an epic (its replies go to
    the Product Owner), a person's task, another status, a run going, an
    agent that may change files, or no agent that may."""
    if (task["kind"] != "once" or agents.field(task, "is_epic", 0) or task["status"] not in HANDOVER_STATUSES
            or has_active_run(conn, task["id"])):
        return None
    current = agents.for_task(conn, task)
    if current is None:
        return None
    narrow = agents.files_narrowed(conn, task, current["id"])
    if agents.can_change_files(conn, task, current["id"]) and not narrow:
        return None
    able = [a for a in agents.all_agents(conn)
            if a["id"] != current["id"] and agents.can_change_files(conn, task, a["id"])
            and not (narrow and agents.files_narrowed(conn, task, a["id"]))]
    if not able:
        return None
    by_id = {a["id"]: a for a in able}
    wanted = epic_work_agents(conn, task["parent_id"], task["id"]) if agents.field(task, "parent_id") else []
    project = agents.for_project(conn, task["project_id"])
    wanted.append(project["id"] if project is not None else None)
    pick = next((by_id[i] for i in wanted if i in by_id), able[0])
    return {"from": current, "to": able, "pick": pick, "narrow": narrow}


def hand_over(conn, task_id: int, to_actor, body: str | None, actor_id: int | None = None) -> int:
    """Give a task its agent may not change files in to an agent that may,
    and send it the reply (`body`, or `HANDOVER_MESSAGE` when empty) as
    Answer the agent does: one transaction, so a refusal changes nothing.
    `to_actor` is the new agent's actor id. A system note in the feed says
    who handed the task to whom. Returns the run."""
    text = (body or "").strip()
    text = clean_comment(text) if text else HANDOVER_MESSAGE
    with db.tx(conn):
        task = get_task(conn, task_id)
        offer = handover(conn, task)
        if offer is None:
            raise Invalid("This task cannot be handed over now: only a one-off task in Blocked or Review whose "
                          "agent may not change files (or only some), with no run going, can.")
        actor = check_assignee(conn, to_actor)
        if actor is None:
            raise Invalid("choose the agent to hand the task to", "handover_to")
        if actor["kind"] != "agent":
            raise Invalid(f"{actor['name']} is a person, not an agent: assign the task to them in the "
                          "Assignee field instead.", "handover_to")
        agent = actors.agent_of(conn, actor["id"])
        if agent is None:
            raise Invalid("this agent does not exist", "handover_to")
        if agent["id"] not in {a["id"] for a in offer["to"]}:
            raise Invalid(f"{agent['name']} may not change files in this task either: its access settings "
                          "(or the task's) are Locked without Edit files. Choose another agent, or allow Edit "
                          "files on the agent's page (Agents) or in Edit task.", "handover_to")
        assignee, agent_id = assignment(conn, task_id, task["project_id"], task["kind"], actor)
        conn.execute("UPDATE tasks SET assignee_id = ?, agent_id = ?, updated_at = ? WHERE id = ?",
                     (assignee, agent_id, db.now(), task_id))
        before = offer["from"]["name"]
        conn.execute(
            "INSERT INTO comments (task_id, actor_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, actors.system_id(conn), actors.SYSTEM_NAME,
             f"Handed over from {before} to {agent['name']}: {before} may "
             f"{'change only some of the files' if offer['narrow'] else 'not change files'}.", db.now()),
        )
        return reply_to_agent(conn, get_task(conn, task_id), text, actor_id)


# ----------------------------------------------------------------- people


def clean_person_fields(fields: dict) -> dict:
    out = {}
    if "name" in fields:
        out["name"] = clean_line(fields["name"], "name", "name", actors.NAME_MAX, required=True)
    if "contact" in fields:
        out["contact"] = clean_line(fields["contact"], "contact", "contact", actors.CONTACT_MAX) or None
    return out


def check_actor_name(conn, name: str, actor_id: int | None = None) -> None:
    """A person's name is unique among people and agents, so "assign to Ann"
    (MCP, the picker) always means one actor."""
    clash = conn.execute(
        "SELECT kind FROM actors WHERE casefold(name) = casefold(?) AND id IS NOT ?", (name, actor_id)
    ).fetchone()
    if clash is None:
        clash = conn.execute("SELECT 'agent' AS kind FROM agents WHERE casefold(name) = casefold(?) "
                             "AND actor_id IS NOT ?", (name, actor_id)).fetchone()
    if clash is not None:
        what = {"agent": "an agent", "system": "VibeTrack itself"}.get(clash["kind"], "a person")
        raise Invalid(f"{what} named {name!r} already exists; pick another name", "name")


def get_person(conn, actor_id: int):
    row = actors.get(conn, actor_id)
    if row is None or row["kind"] != "human":
        raise NotFound(f"no person {actor_id}")
    return row


def create_person(conn, name: str, contact: str | None = None) -> int:
    """A person tasks can be assigned to: they move their tasks by hand."""
    clean = clean_person_fields({"name": name, "contact": contact})
    with db.tx(conn):
        check_actor_name(conn, clean["name"])
        now = db.now()
        return conn.execute(
            "INSERT INTO actors (kind, name, contact, created_at, updated_at) VALUES ('human', ?, ?, ?, ?)",
            (clean["name"], clean["contact"], now, now),
        ).lastrowid


def update_person(conn, actor_id: int, name: str, contact: str | None = None) -> None:
    clean = clean_person_fields({"name": name, "contact": contact})
    with db.tx(conn):
        get_person(conn, actor_id)
        check_actor_name(conn, clean["name"], actor_id)
        conn.execute("UPDATE actors SET name = ?, contact = ?, updated_at = ? WHERE id = ?",
                     (clean["name"], clean["contact"], db.now(), actor_id))
        # a person who is a user keeps one name
        conn.execute("UPDATE users SET name = ? WHERE actor_id = ?", (clean["name"], actor_id))


def find_actor(conn, name: str):
    """An agent's or a person's actor by name, ignoring case."""
    text = (name or "").strip()
    agent = conn.execute("SELECT * FROM agents WHERE casefold(name) = casefold(?)", (text,)).fetchone()
    if agent is not None:
        return actors.get(conn, actors.of_agent(conn, agent["id"]))
    person = conn.execute("SELECT * FROM actors WHERE kind = 'human' AND casefold(name) = casefold(?)",
                          (text,)).fetchone()
    if person is not None:
        return person
    known = [a["name"] for a in agents.all_agents(conn)] + [p["name"] for p in actors.people(conn)]
    raise NotFound(f"no agent or person {name!r}; known: {', '.join(known)}")


def set_project_agent(conn, project_id: int, agent_id) -> None:
    """The agent of the project's tasks that have none of their own. The
    default agent is stored as NULL, so the project follows the default."""
    with db.tx(conn):
        get_project(conn, project_id)
        agent_id = check_agent(conn, agent_id)
        fallback = agents.default(conn)
        if fallback is not None and fallback["id"] == agent_id:
            agent_id = None
        conn.execute("UPDATE projects SET agent_id = ? WHERE id = ?", (agent_id, project_id))


def set_project_escalation(conn, project_id: int, actor_id) -> None:
    """Who hears about the project's blocked tasks when their agent names
    nobody (see `actors.escalation`); empty means the owner of the board."""
    actor_id = check_escalate_to_value(conn, actor_id)
    with db.tx(conn):
        get_project(conn, project_id)
        conn.execute("UPDATE projects SET escalate_to = ? WHERE id = ?", (actor_id, project_id))


def check_escalate_to_value(conn, value) -> int | None:
    return check_escalate_to(conn, clean_escalate_to(value))
