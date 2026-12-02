"""`vibetrack mcp`: a stdio MCP server, so a Claude Code session can read
VibeTrack tasks, take a one-off task and hand it in for review.

The tool set is deliberately small. It cannot run a task, create or change a
recurring task, its schedule, model, allowed tools or prompt, enable or
disable anything, or delete anything: a prompt-injected session must not be
able to plant an unattended scheduled agent or widen its permissions.

The tool functions below take a connection and plain values so they can be
tested directly; `build_server()` wraps them for the MCP SDK. Nothing may be
printed to stdout: it carries the protocol.
"""

import os
from datetime import datetime
from pathlib import Path

from vibetrack import actors, agents, attachments, db, delivery, guide, store

NAME = "vibetrack"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
ACTIVITY_LIMIT = 10
TEXT_PREVIEW = 1000
TOOL_NAMES = frozenset({
    "list_projects", "list_tasks", "get_task", "start_task",
    "complete_task", "block_task", "add_comment", "create_task", "review_task",
})
REF_RE = store.REF_RE

INSTRUCTIONS = """\
VibeTrack is the user's local task tracker. Task ids look like LAND-12: the project key and the task's
number inside that project (LAND-1, LAND-2, ...).
- To work on a one-off task: call start_task first (it marks the task in
  progress and returns its full prompt), do the work, then call complete_task
  with a 1-3 line summary of the outcome. That moves the task to Review: the
  user reviews it and closes it (or replies to you).
- If you cannot go on (you need a decision, access or information that only
  someone else can give), call block_task with the reason instead of
  complete_task: the task moves to Blocked, is shown to the person it is
  escalated to, and the reason is recorded. Say exactly what you need. The
  user's reply (or moving the task back) brings it back to In progress.
- Use add_comment for notes along the way that do not stop the work.
- Recurring tasks are executed by the VibeTrack scheduler on their schedule;
  you can only read them and comment on them.
- create_task saves a new one-off task in Backlog; it does not run anything.
  Agents take a task only once the user moves it to To do. To break work
  down, pass parent (a subtask), depends_on (tasks that must be closed
  first), assignee (an agent or a person), priority (P0 most urgent .. P3)
  and due.
- get_task and start_task return the task's agent (name, role and the
  user's working rules for it): follow that role and those rules while you
  work on the task. They also return the project's guide when it has one
  (project.guide: what the system is, which folder does what, the rules),
  or the owner's notes (project.notes): work by it. When the task has
  only_main_repository, change files only in the repository marked main;
  the others are for reading, and a change needed there is reported.
- review_task is only for a session VibeTrack started to review a task (you
  were asked to review LAND-12): give the verdict once, "approve" or
  "request_changes" with a text. It does not work for any other task.
- list_tasks without arguments shows the project of the current working
  directory when it is a registered repository."""


# ---------------------------------------------------------------- helpers


def fmt_time(epoch: int | None) -> str | None:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M") if epoch else None


def short(text: str | None, limit: int = TEXT_PREVIEW) -> str | None:
    text = (text or "").strip()
    if not text:
        return None
    return text if len(text) <= limit else text[:limit].rstrip() + " [cut]"


def session_id() -> str | None:
    value = os.environ.get(SESSION_ENV)
    return value if value and store.SESSION_RE.fullmatch(value) else None


def project_by_key(conn, key: str):
    key = (key or "").strip().upper()
    row = conn.execute("SELECT * FROM projects WHERE key = ?", (key,)).fetchone()
    if row is None:
        known = ", ".join(r["key"] for r in conn.execute("SELECT key FROM projects ORDER BY key"))
        raise store.NotFound(f"no project {key!r}" + (f"; projects: {known}" if known else ""))
    return row


def find_task(conn, ref, cwd: str | None = None) -> dict:
    """A task by `LAND-12` or `12`, joined with its project key and name.

    `LAND-12` is the task numbered 12 in project LAND; an old reference (the
    task's global id, or its number before it moved to another project) still
    finds the task, and a number wins over an old id (see `store.resolve_ref`).
    A bare `12` is the number 12 in the project of `cwd` when that is a
    registered repository, else the global id."""
    project = project_for_dir(conn, cwd) if cwd else None
    task_id, _ = store.resolve_ref(conn, ref, project["id"] if project else None)
    return conn.execute(
        "SELECT t.*, p.key, p.name AS project_name FROM tasks t "
        "JOIN projects p ON p.id = t.project_id WHERE t.id = ?",
        (task_id,),
    ).fetchone()


def ref(row) -> str:
    return store.ref_text(row["key"], row["number"])


def repo_list(conn, project_id: int, run_repo_id: int | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM repos WHERE project_id = ? ORDER BY id", (project_id,)
    ).fetchall()
    run_repo = next((r["id"] for r in rows if r["id"] == run_repo_id), rows[0]["id"] if rows else None)
    out = []
    for r in rows:
        item = {"path": r["path"], "label": r["label"]}
        if r["note"]:
            item["note"] = r["note"]  # what the folder holds, in the owner's words
        if run_repo_id is not None or len(rows) > 1:
            item["main"] = r["id"] == run_repo
        out.append(item)
    return out


def assignee_of(conn, t, full: bool) -> dict | None:
    """Who does the task, as {"kind": "agent" | "human", "name"}. A person's
    task is never run by an agent: they move it by hand. `full` (get_task)
    also names the agent a task without its own assignee follows (its
    project's, else the default); otherwise only one picked for this task."""
    person = actors.task_human(conn, t)
    if person is not None:
        return {"kind": "human", "name": person["name"]}
    agent = agents.for_task(conn, t) if full else (agents.get(conn, t["agent_id"]) if t["agent_id"] else None)
    return {"kind": "agent", "name": agent["name"]} if agent is not None else None


def plan_fields(conn, t, full: bool) -> dict:
    """Priority, due date, parent, assignee, dependencies and subtasks of a
    one-off task. `full` (get_task) gives every key with titles and statuses;
    otherwise (list_tasks) only the keys that are set, as refs."""
    deps = store.dependencies(conn, t["id"])
    subs = store.subtasks(conn, t["id"])
    waiting = store.open_dependencies(conn, t["id"])
    parent = store.ref_of(conn, t["parent_id"]) if t["parent_id"] else None
    if full:
        # who does it: a person, the task's own agent, else its project's, else the default
        assignee = assignee_of(conn, t, full=True)
        brief = [{"id": ref(r), "title": r["title"], "status": r["status"]} for r in deps]
        return {
            "priority": store.priority_label(t["priority"]), "due": store.due_label(t["due_at"]),
            "parent": parent, "assignee": assignee, "depends_on": brief, "waiting_for": waiting,
            "subtasks": [{"id": ref(r), "title": r["title"], "status": r["status"]} for r in subs],
        }
    # only a person or an agent picked for this very task; the rest follow their project
    assignee = assignee_of(conn, t, full=False)
    out = {"priority": store.priority_label(t["priority"])}
    extra = {"due": store.due_label(t["due_at"]), "parent": parent, "assignee": assignee,
             "depends_on": [ref(r) for r in deps], "waiting_for": waiting, "subtasks": [ref(r) for r in subs]}
    out.update({k: v for k, v in extra.items() if v})
    return out


def blocked_info(conn, t) -> dict:
    """Why a Blocked task waits and who it is escalated to (see actors.escalation)."""
    who = actors.escalation(conn, t)
    return {"reason": t["blocked_reason"],
            "escalated_to": {"kind": who["kind"], "name": who["name"]} if who is not None else None}


def last_run(conn, task_id: int):
    return conn.execute(
        "SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()


def project_for_dir(conn, cwd: str | None):
    """The project whose repository contains `cwd`, the deepest match first."""
    if not cwd:
        return None
    try:
        here = Path(cwd).resolve()
    except OSError:
        return None
    best = None
    for repo in conn.execute("SELECT r.path, p.* FROM repos r JOIN projects p ON p.id = r.project_id"):
        path = Path(repo["path"])
        if (here == path or path in here.parents) and (best is None or len(repo["path"]) > best[0]):
            best = (len(repo["path"]), repo)
    return best[1] if best else None


# ------------------------------------------------------------------ tools


def list_projects(conn) -> dict:
    projects = []
    for p in conn.execute("SELECT * FROM projects ORDER BY key"):
        projects.append({"key": p["key"], "name": p["name"], "repositories": repo_list(conn, p["id"])})
    return {"projects": projects}


def list_tasks(
    conn,
    cwd: str | None = None,
    project: str | None = None,
    kind: str | None = None,
    include_closed: bool = False,
    all_projects: bool = False,
) -> dict:
    if kind not in (None, "", "once", "recurring"):
        raise store.Invalid("kind must be 'once' or 'recurring'")
    note = None
    if project:
        chosen = project_by_key(conn, project)
    elif not all_projects:
        chosen = project_for_dir(conn, cwd)
        if chosen is not None:
            note = (
                f"Only project {chosen['key']} is shown: the working directory is inside its "
                "repository. Pass all_projects=true to see every project."
            )
    else:
        chosen = None
    where, params = ["1"], []
    if chosen is not None:
        where.append("t.project_id = ?")
        params.append(chosen["id"])
    if kind:
        where.append("t.kind = ?")
        params.append(kind)
    if not include_closed:
        where.append("NOT (t.kind = 'once' AND t.status IN ('done', 'canceled'))")
    rows = conn.execute(
        "SELECT t.*, p.key FROM tasks t JOIN projects p ON p.id = t.project_id "
        f"WHERE {' AND '.join(where)} ORDER BY p.key, t.kind, t.id",
        params,
    ).fetchall()
    tasks = []
    for t in rows:
        item = {"id": ref(t), "kind": t["kind"], "title": t["title"]}
        if t["kind"] == "once":
            item["status"] = t["status"]
            item.update(plan_fields(conn, t, full=False))
        else:
            run = last_run(conn, t["id"])
            item.update({
                "status": "enabled" if t["enabled"] else "disabled",
                "schedule": t["schedule"],
                "next_run": fmt_time(t["next_run_at"]) if t["enabled"] else None,
                "last_run": run["status"] if run else None,
            })
        tasks.append(item)
    out = {"tasks": tasks}
    if note:
        out["scope"] = note
    if not include_closed:
        out["hidden"] = "done and canceled one-off tasks are hidden; pass include_closed=true to see them"
    return out


def get_task(conn, task_ref, cwd: str | None = None) -> dict:
    t = find_task(conn, task_ref, cwd)
    out = {
        "id": ref(t),
        "kind": t["kind"],
        "title": t["title"],
        "prompt": t["prompt"],
        "project": {"key": t["key"], "name": t["project_name"]},
        "repositories": repo_list(conn, t["project_id"], t["repo_id"] or -1),
        # the task is limited to its main repository: the others are for reading
        **({"only_main_repository": True} if t["repo_only"] else {}),
        "attachments": [
            # an archived file has no path: its original was deleted after the task closed
            {"name": a["name"], "path": None if a["archived_at"] else str(attachments.file_path(a)),
             "image": bool(a["mime"]), "archived": bool(a["archived_at"])}
            for a in attachments.rows(conn, t["id"])
        ],
    }
    about = guide.for_session(conn, t["project_id"])
    if about is not None:
        # the project guide its owner approved (or their notes until there is one)
        out["project"].update(about)
    agent = agents.for_task(conn, t)
    if agent is not None:
        out["agent"] = {"name": agent["name"], "role": agent["role"], "instructions": agent["instructions"]}
    out["assignee"] = assignee_of(conn, t, full=True)
    person = actors.task_human(conn, t)
    if person is not None:
        out["note"] = (f"Assigned to {person['name']}, a person: no VibeTrack agent runs it. "
                       "Work on it only if the user asks you to.")
    if t["kind"] == "once":
        out["status"] = t["status"]
        if t["status"] == "blocked":
            out["blocked"] = blocked_info(conn, t)
        out.update(plan_fields(conn, t, full=True))
        pr = delivery.for_task(conn, t["id"])
        if pr is not None:
            # where the task's pull (or merge) request is: its address and stage
            out["pull_request"] = {k: pr[k] for k in ("kind", "number", "url", "state", "stage", "label")}
            if pr["deploy_state"]:
                # after the merge: what the host ran for the merge commit (its state and address, never the
                # host's log text), and the check of the live system
                out["pull_request"].update({k: pr[k] for k in ("merge_sha", "deploy_state", "deploy_url",
                                                               "verify_state")})
    else:
        out.update({
            "status": "enabled" if t["enabled"] else "disabled",
            "schedule": t["schedule"],
            "next_run": fmt_time(t["next_run_at"]) if t["enabled"] else None,
            "note": "Recurring: the VibeTrack scheduler runs this task. You can read it and add comments.",
        })
    runs = conn.execute(
        "SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT ?", (t["id"], ACTIVITY_LIMIT)
    ).fetchall()
    comments = conn.execute(
        "SELECT c.*, a.name AS actor_name, a.kind AS actor_kind FROM comments c "
        "LEFT JOIN actors a ON a.id = c.actor_id WHERE c.task_id = ? ORDER BY c.id DESC LIMIT ?",
        (t["id"], ACTIVITY_LIMIT)
    ).fetchall()
    activity = [
        {"at": r["queued_at"], "type": "run", "run": r["id"], "status": r["status"],
         "summary": short(r["summary"]), "error": short(r["error"])}
        for r in runs
    ] + [
        {"at": c["created_at"], "type": "comment", "author": c["actor_name"] or c["author"],
         "author_kind": c["actor_kind"], "body": c["body"]}
        for c in comments
    ]
    activity.sort(key=lambda a: (a["at"] or 0, a["type"] == "run"), reverse=True)
    for item in activity:
        item["at"] = fmt_time(item["at"])
        for key in ("summary", "error"):
            if key in item and item[key] is None:
                del item[key]
    out["activity"] = activity[:ACTIVITY_LIMIT]
    return out


def one_off(conn, task_ref, verb: str, cwd: str | None = None):
    t = find_task(conn, task_ref, cwd)
    if t["kind"] != "once":
        raise store.Invalid(
            f"{ref(t)} is a recurring task: the VibeTrack scheduler runs it, so it cannot be {verb}. "
            "You can read it and add comments."
        )
    return t


def start_task(conn, task_ref, sid: str | None = None, cwd: str | None = None) -> dict:
    t = one_off(conn, task_ref, "started", cwd)
    store.start_task(conn, t["id"], sid, "Started working on this task.", store.agent_actor_id(conn, t))
    return get_task(conn, ref(t))


def complete_task(conn, task_ref, summary: str, sid: str | None = None, cwd: str | None = None) -> dict:
    t = one_off(conn, task_ref, "completed", cwd)
    body = store.clean_comment(summary, "summary")
    store.finish_task(conn, t["id"], sid, body, store.agent_actor_id(conn, t))
    return {"id": ref(t), "status": "review", "summary": body,
            "note": "The task is in Review: the user reviews it and closes it."}


def review_task(conn, task_ref, verdict: str, body: str | None = None, sid: str | None = None,
                cwd: str | None = None) -> dict:
    """The verdict of an agent reviewer, from its review run: the same
    `store.submit_review` a person's verdict on the board goes through. Only
    the session of the task's running review run may give it."""
    t = one_off(conn, task_ref, "reviewed", cwd)
    run = conn.execute(
        "SELECT r.id, a.actor_id FROM runs r JOIN agents a ON a.id = r.agent_id "
        "WHERE r.task_id = ? AND r.trigger = 'review' AND r.status = 'running' AND r.session_id = ?",
        (t["id"], sid or ""),
    ).fetchone() if sid else None
    if run is None:
        raise store.Invalid(
            f"{ref(t)} is not being reviewed by this session. review_task works only inside the review run "
            "VibeTrack started for the task's reviewer; a person gives their verdict on the task page.")
    store.submit_review(conn, t["id"], verdict, body, reviewer_id=run["actor_id"], run_id=run["id"])
    new = store.get_task(conn, t["id"])["status"]
    return {"id": ref(t), "verdict": verdict, "status": new,
            "note": ("The task is Done." if verdict == "approve" and new == "done"
                     else "Its changes were put in the merge queue: the task closes once they land in its "
                          "epic's branch." if verdict == "approve"
                     else "The text goes to the agent that works on the task, which continues it.")}


def block_task(conn, task_ref, reason: str, sid: str | None = None, cwd: str | None = None) -> dict:
    t = one_off(conn, task_ref, "blocked", cwd)
    body = store.clean_comment(reason, "reason")
    store.block_task(conn, t["id"], sid, body, store.agent_actor_id(conn, t))
    who = actors.escalation(conn, store.get_task(conn, t["id"]))
    return {"id": ref(t), "status": "blocked", "reason": body,
            "escalated_to": {"kind": who["kind"], "name": who["name"]} if who is not None else None,
            "note": "The task is Blocked: the person it is escalated to sees it with your reason. "
                    "Stop working on it; a reply from the user brings it back to In progress."}


def add_comment(conn, task_ref, body: str, sid: str | None = None, cwd: str | None = None) -> dict:
    t = find_task(conn, task_ref, cwd)
    store.add_comment(conn, t["id"], body, store.agent_actor_id(conn, t), sid)
    return {"id": ref(t), "comment": store.clean_comment(body)}


def create_task(conn, project: str, title: str, prompt: str, sid: str | None = None, *,
                parent: str | None = None, assignee: str | None = None, priority=None,
                due: str | None = None, depends_on: list[str] | None = None) -> dict:
    """`parent` and `depends_on` are task refs; `assignee` the name of an
    agent or a person; `priority` 0-3 or P0-P3; `due` an ISO date."""
    p = project_by_key(conn, project)
    with db.tx(conn):
        # a bare number in `parent` or `depends_on` is a number in this project
        parent_id = (store.task_id_by_ref(conn, parent, "parent_id", p["id"])
                     if (parent or "").strip() else None)
        assignee_id = store.find_actor(conn, assignee)["id"] if (assignee or "").strip() else None
        deps = store.task_ids_by_refs(conn, depends_on, "depends_on", p["id"])
        # Backlog: a session never queues work for agents; the user moves
        # the task to To do when it should run.
        task_id = store.create_task(conn, p["id"], title, prompt, status="backlog", parent_id=parent_id,
                                    assignee_id=assignee_id, priority=priority, due_at=due, depends_on=deps)
        store.add_comment(conn, task_id, store.CREATED_NOTE,
                          store.agent_actor_id(conn, store.get_task(conn, task_id)), sid)
    out = {"id": store.ref_of(conn, task_id), "status": "backlog", "kind": "once",
           "note": "Saved in Backlog. Agents start it only after the user moves it to To do."}
    if parent_id or assignee_id or deps or priority not in (None, "") or (due or "").strip():
        t = find_task(conn, out["id"])
        out.update({k: v for k, v in plan_fields(conn, t, full=True).items() if k not in ("subtasks",)})
    return out


# ----------------------------------------------------------------- server


def build_server():
    import sys
    from typing import Annotated

    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from pydantic import Field

    tools = sys.modules[__name__]  # the plain functions; the wrappers below reuse their names
    server = MCPServer(NAME, instructions=INSTRUCTIONS, log_level="WARNING")
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    writes = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    TaskId = Annotated[str, Field(
        description="Task id, like LAND-12 (12 is the number inside project LAND). "
                    "A bare 12 is a number in the project of the working directory")]

    def call(fn, *args, **kwargs):
        conn = db.connect()
        try:
            return fn(conn, *args, **kwargs)
        except store.Invalid as exc:
            raise ToolError(str(exc)) from None
        finally:
            conn.close()

    @server.tool(annotations=read_only)
    def list_projects() -> dict:
        """VibeTrack projects: key, name and repository folders (with role labels)."""
        return call(tools.list_projects)

    @server.tool(annotations=read_only)
    def list_tasks(
        project: Annotated[str | None, Field(description="Project key, like LAND")] = None,
        kind: Annotated[str | None, Field(description="'once' or 'recurring'")] = None,
        include_closed: Annotated[bool, Field(description="Also show done and canceled one-off tasks")] = False,
        all_projects: Annotated[bool, Field(description="Ignore the working directory and list every project")] = False,
    ) -> dict:
        """Tasks with id, kind, title and status; one-off ones also with priority
        and, when set, due date, parent, assignee, dependencies and subtasks;
        recurring ones with schedule,
        next run and last run status. Without a project, only the project of the
        current working directory is listed when it is a registered repository."""
        return call(tools.list_tasks, os.getcwd(), project, kind, include_closed, all_projects)

    @server.tool(annotations=read_only)
    def get_task(id: TaskId) -> dict:
        """One task in full: prompt, status, project, repositories, priority, due
        date, parent, assignee, dependencies (and which still hold it back),
        subtasks and the last 10 activity entries (runs and comments)."""
        return call(tools.get_task, id, os.getcwd())

    @server.tool(annotations=writes)
    def start_task(id: TaskId) -> dict:
        """Mark a one-off task as in progress before working on it. Returns the full task."""
        return call(tools.start_task, id, session_id(), os.getcwd())

    @server.tool(annotations=writes)
    def complete_task(
        id: TaskId,
        summary: Annotated[str, Field(description="1-3 lines: what was done", min_length=1, max_length=store.COMMENT_MAX)],
    ) -> dict:
        """Hand in a one-off task when the work is finished: it moves to Review
        (the user reviews it and closes it) and the summary of the outcome is recorded."""
        return call(tools.complete_task, id, summary, session_id(), os.getcwd())

    @server.tool(annotations=writes)
    def review_task(
        id: TaskId,
        verdict: Annotated[str, Field(description="'approve' (the task is done) or 'request_changes'")],
        body: Annotated[str | None, Field(
            description="Your review. Required for request_changes: what has to change, it goes to the assignee",
            max_length=store.COMMENT_MAX)] = None,
    ) -> dict:
        """Give your verdict on a task you were asked to review, once. Works only
        inside the review run VibeTrack started for you; approve closes the task,
        request_changes sends the text back to its assignee."""
        return call(tools.review_task, id, verdict, body, session_id(), os.getcwd())

    @server.tool(annotations=writes)
    def block_task(
        id: TaskId,
        reason: Annotated[str, Field(description="Why you cannot go on and exactly what you need, in 1-3 lines",
                                     min_length=1, max_length=store.COMMENT_MAX)],
    ) -> dict:
        """Say you are blocked on a one-off task: it moves to Blocked with the reason, and the
        person it is escalated to sees it. Use it when you need a decision, access or information
        from someone else; not for finished work (complete_task)."""
        return call(tools.block_task, id, reason, session_id(), os.getcwd())

    @server.tool(annotations=writes)
    def add_comment(
        id: TaskId,
        body: Annotated[str, Field(description="The comment", min_length=1, max_length=store.COMMENT_MAX)],
    ) -> dict:
        """Add a comment to any task: a note, a question, or why you are blocked."""
        return call(tools.add_comment, id, body, session_id(), os.getcwd())

    @server.tool(annotations=writes)
    def create_task(
        project: Annotated[str, Field(description="Project key, like LAND")],
        title: Annotated[str, Field(description="Short title", max_length=store.TITLE_MAX)],
        prompt: Annotated[str, Field(description="What should be done, in full", max_length=store.PROMPT_MAX)],
        parent: Annotated[str | None, Field(
            description="Make it a subtask of this task (same project), like LAND-12")] = None,
        assignee: Annotated[str | None, Field(
            description="Name of the agent or person who should do it; empty uses the project's agent. "
                        "A person's task is never run by an agent")] = None,
        priority: Annotated[str | int | None, Field(
            description="P0 (most urgent), P1, P2 (default) or P3; or 0-3")] = None,
        due: Annotated[str | None, Field(description="Due date, ISO: 2026-12-31 or 2026-12-31T18:00")] = None,
        depends_on: Annotated[list[str] | None, Field(
            description="Tasks that must be closed before this one starts, like [\"LAND-3\", \"LAND-4\"]")] = None,
    ) -> dict:
        """Save a new one-off task in Backlog for later. It does not run anything:
        agents take a task only after the user moves it to To do. Optional:
        a parent task, an assignee, a priority, a due date and dependencies."""
        return call(tools.create_task, project, title, prompt, session_id(), parent=parent,
                    assignee=assignee, priority=priority, due=due, depends_on=depends_on)

    return server


def serve() -> None:
    build_server().run("stdio")
