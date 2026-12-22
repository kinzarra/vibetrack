"""To do is a queue: the scheduler hands its one-off tasks to agents.

Backlog holds drafts and ideas that agents leave alone; a person moves a task
to To do to queue it (Run, or moving a card to In progress, still starts a
task at once, outside the queue: see `store.start_work`).
On every tick `claim` takes queued tasks in order (priority, then age,
then id) and starts a run for each, while:

  * the scheduler has a free worker (queued and running runs count; the
    `workers` setting, 4 by default);
  * the task's agent has fewer active runs than its `max_parallel` (1 by
    default: one agent, one task at a time);
  * no active run works in a folder of the task's project without isolation.
    A run starts in a git worktree of the project's first repository (see
    worktree.py): runs in worktrees of one repository go side by side, and
    their overlaps are caught at merge. What is not isolated is locked: a
    folder that is not a git repository (a project that allows runs without
    git), and every repository after the first (`--add-dir`), which the agent
    changes in place. A locked folder also keeps out a run whose worktree is
    made from it. The rule and the folder keys are repolock.py's, the same
    the runner checks when it claims a run;
  * every task the task depends on is closed: Done or Canceled (see
    `store.add_dependency`);
  * the task has an agent and no active run of its own: a task assigned to
    a person (see actors.py) is never taken, the person moves it by hand;
  * the last run did not stop on the subscription's usage limit, or the
    limit has reset since (the queue pauses until then);
  * when more than THROTTLE_PERCENT of a usage window is used, at most one
    new run starts per tick, so a burst of parallel runs does not empty the
    limit before its figure is seen again.

A task whose run stopped on the usage limit (status `limited`) is not failed:
it stays In progress, and once the limit resets `continue_limited` continues
it: the same session in the same worktree, or, when the session cannot be
resumed, a new agent in that worktree. After a reset only the `limit_batch` setting of
them start per tick (one when usage is high), and tasks in To do wait their
turn behind them, so a limit that is still short does not turn into a pile of
new failures.

`plan` is the same decision without side effects; the board and Home use it
to show a task's place in the queue or what it waits for.
"""

import json
import re
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from vibetrack import agents, db, repolock, reviews, settings, store, usage

HOLD_KEY = "queue_hold"
# The daemon records the number of workers it started with (see `workers_now`).
WORKERS_KEY = "daemon_workers"
# Above this share of a usage window one new run starts per tick.
THROTTLE_PERCENT = 80
# When a limit error gives no reset time and the usage seen gives none either.
LIMIT_PAUSE_SEC = 3600
# A task is continued after the limit at most this many times in a row; then a
# person looks: an error that only reads like the limit would repeat for ever.
MAX_LIMIT_REPEATS = 24
# How `claude` reports a used-up subscription: "Claude AI usage limit
# reached|1767225600", "5-hour limit reached ∙ resets 3pm", "You've hit your
# limit · resets 6pm". Matched loosely: the wording is not a stable contract.
LIMIT_RE = re.compile(
    # not the subscription's: "rate limiting" (what a task was about), a context, turn or token limit
    r"(usage|rate|session|weekly|5-hour|hour|opus)[ -]?limit(?!ing|er)|"
    r"(?<!context )(?<!turn )(?<!turns )(?<!token )(?<!tokens )(?<!output )limit (reached|hit|exceeded)|"
    r"hit your (?!context |turn |token |output )(\w+ )?limit",
    re.IGNORECASE,
)
RESET_EPOCH_RE = re.compile(r"limit[^|\n]{0,40}\|(\d{10})\b", re.IGNORECASE)
# "resets 8:50pm (Asia/Nicosia)": a time of day in a named zone. Without the
# zone ("resets 3pm") it is ambiguous and not used.
RESET_CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([A-Za-z0-9_+/-]{1,40})\)", re.IGNORECASE
)


# ------------------------------------------------------------- the hold


def held_ids(conn) -> set[int]:
    """Tasks that were in To do when the queue arrived: they wait until the
    person confirms on Home (see the migration in db.py)."""
    raw = db.get_meta(conn, HOLD_KEY)
    try:
        ids = json.loads(raw) if raw else []
    except ValueError:
        return set()
    return {i for i in ids if isinstance(i, int)} if isinstance(ids, list) else set()


def held_waiting(conn) -> int:
    """How many held tasks are still in To do."""
    ids = held_ids(conn)
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    return conn.execute(
        f"SELECT count(*) FROM tasks WHERE kind = 'once' AND status = 'todo' AND id IN ({marks})", tuple(ids)
    ).fetchone()[0]


def release_hold(conn) -> None:
    """The person lets agents take the held tasks."""
    conn.execute("DELETE FROM meta WHERE key = ?", (HOLD_KEY,))


def hold_to_backlog(conn) -> int:
    """The person moves every held task still in To do to Backlog. Returns how many moved."""
    with db.tx(conn):
        ids = held_ids(conn)
        moved = 0
        if ids:
            marks = ",".join("?" * len(ids))
            moved = conn.execute(
                f"UPDATE tasks SET status = 'backlog', updated_at = ? "
                f"WHERE kind = 'once' AND status = 'todo' AND id IN ({marks})", (db.now(), *ids),
            ).rowcount
        release_hold(conn)
    return moved


# ------------------------------------------------------ the usage limit


def hit_limit(error: str | None) -> bool:
    return bool(error) and LIMIT_RE.search(error) is not None


def reset_time(error: str | None, finished_at: int) -> int | None:
    """When the limit resets, as the error says it: an epoch ("...|1767225600")
    or a time of day in a named zone ("resets 8:50pm (Asia/Nicosia)": its next
    occurrence after `finished_at`). None when the error gives neither."""
    text = error or ""
    match = RESET_EPOCH_RE.search(text)
    if match:
        return int(match.group(1))
    match = RESET_CLOCK_RE.search(text)
    if not match:
        return None
    hour, minute, meridiem, zone = int(match.group(1)), int(match.group(2) or 0), match.group(3).lower(), match.group(4)
    if not 1 <= hour <= 12 or minute > 59:
        return None
    hour = hour % 12 + (12 if meridiem == "pm" else 0)
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    moment = datetime.fromtimestamp(finished_at, tz).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if moment.timestamp() <= finished_at:
        moment += timedelta(days=1)
    return int(moment.timestamp())


def limit_until(conn, error: str | None, finished_at: int) -> int:
    """When the limit a run stopped on resets: what its error says, else the
    usage windows `claude` reported, else LIMIT_PAUSE_SEC after the run."""
    until = None
    match = RESET_EPOCH_RE.search(error or "")
    if match:
        until = int(match.group(1))
    if until is None or until <= finished_at:
        until = usage.limit_resets(conn)
    if until is None or until <= finished_at:
        until = reset_time(error, finished_at)
    if until is None or until <= finished_at:
        until = finished_at + LIMIT_PAUSE_SEC
    return until


def run_limit_until(conn, run) -> int:
    """`limit_until` of a finished run: the figure recorded with it, else (a
    run from before it was recorded) worked out from its error."""
    return run["limit_until"] if run["limit_until"] is not None else limit_until(conn, run["error"], run["finished_at"])


def limit_worn_out(conn, task_id: int, review: bool = False) -> bool:
    """The task's runs (with `review`, its review runs) stopped on the usage
    limit MAX_LIMIT_REPEATS times in a row: no more automatic repeats. A run
    that ended another way, or one a person started, begins a new count."""
    kind = "trigger = 'review'" if review else "trigger != 'review'"
    return conn.execute(
        f"SELECT count(*) FROM runs WHERE task_id = ? AND {kind} AND status = 'limited' "
        f"AND id > COALESCE((SELECT max(id) FROM runs WHERE task_id = ? AND {kind} "
        "AND status IN ('ok', 'failed', 'timeout')), 0) "
        "AND id >= COALESCE((SELECT max(id) FROM runs WHERE task_id = ? AND trigger = 'manual'), 0)",
        (task_id, task_id, task_id)).fetchone()[0] >= MAX_LIMIT_REPEATS


def limit_pause(conn, now: int | None = None) -> dict | None:
    """When a run stopped on the usage limit and that limit has not reset
    yet: {"until", "run_id", "at"}; else None. Only a run that started after
    it and worked shows the limit is over: one that was stopped, cut off or
    failed says nothing about it, nor does one that was under way already."""
    now = db.now() if now is None else now
    last = conn.execute(
        "SELECT id, status, error, finished_at, limit_until FROM runs WHERE status = 'limited' AND limit_until > ? "
        "ORDER BY finished_at DESC, id DESC LIMIT 1", (now,)).fetchone()
    if last is not None and conn.execute(
            "SELECT 1 FROM runs WHERE finished_at >= ? AND id != ? AND (status = 'limited' AND finished_at > ? "
            "OR status = 'ok' AND COALESCE(started_at, queued_at) >= ?) LIMIT 1",
            (last["finished_at"], last["id"], last["finished_at"], last["finished_at"])).fetchone() is not None:
        last = None
    if last is None:
        # `failed` with a limit error: a run from before `limited` existed
        last = conn.execute(
            "SELECT id, status, error, finished_at, limit_until FROM runs WHERE finished_at IS NOT NULL "
            "AND status NOT IN ('cancelled', 'interrupted') ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
        if last is None or last["status"] != "failed" or not hit_limit(last["error"]):
            return None
    until = run_limit_until(conn, last)
    if until <= now:
        return None
    return {"until": until, "run_id": last["id"], "at": last["finished_at"]}


def waiting(conn) -> list:
    """One-off tasks that wait for the usage limit to reset: In progress, and
    their last run is `limited`. Oldest failure first, the order they continue
    in. Rows are the task's (`t.*`) with `key`, `run_id`, `limit_until`,
    `finished_at` and `error` of that run."""
    return conn.execute(
        "SELECT t.*, p.key, r.id AS run_id, r.limit_until, r.finished_at, r.error "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        "JOIN runs r ON r.id = (SELECT max(x.id) FROM runs x WHERE x.task_id = t.id) "
        "WHERE t.kind = 'once' AND t.status = 'in_progress' AND r.status = 'limited' "
        # a task handed to a person since: no agent continues it (see actors.py)
        "AND NOT EXISTS (SELECT 1 FROM actors ac WHERE ac.id = t.assignee_id AND ac.kind = 'human') "
        "ORDER BY r.finished_at, r.id"
    ).fetchall()


def waiting_until(conn) -> dict[int, int]:
    """Task id -> when its limit resets, for every task in `waiting`."""
    return {row["id"]: run_limit_until(conn, row) for row in waiting(conn)}


def due_to_continue(conn, now: int) -> list:
    """The `waiting` tasks that may continue now: their limit has reset and
    no run finished since that stopped on a limit that has not."""
    rows = waiting(conn)
    if not rows or limit_pause(conn, now) is not None:
        return []
    return [row for row in rows if run_limit_until(conn, row) <= now]


def due_reviews(conn, now: int) -> list:
    """Tasks in Review whose agent reviewer was stopped by the usage limit
    before it gave a verdict, and may look again now. Rows as in `waiting`,
    with `reviewer`: the agent that reviews the task (another one may have been
    picked since; a person's review starts no run)."""
    rows = conn.execute(
        "SELECT t.*, p.key, r.id AS run_id, r.limit_until, r.finished_at, r.error "
        "FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
        "WHERE r.status = 'limited' AND r.trigger = 'review' AND t.kind = 'once' AND t.status = 'review' "
        "AND r.id = (SELECT max(x.id) FROM runs x WHERE x.task_id = t.id) "
        "AND NOT EXISTS (SELECT 1 FROM reviews v WHERE v.run_id = r.id) ORDER BY r.finished_at, r.id").fetchall()
    if not rows or limit_pause(conn, now) is not None:
        return []
    return [row for row in rows if run_limit_until(conn, row) <= now and not limit_worn_out(conn, row["id"], True)]


def release_limit(conn, now: int | None = None) -> int:
    """The person says the limit is over (it reset early, or they switched
    account): the pause ends and tasks that wait for it continue on the next
    ticks. Returns how many tasks wait."""
    now = db.now() if now is None else now
    with db.tx(conn):
        conn.execute("UPDATE runs SET limit_until = ? WHERE status = 'limited' AND limit_until > ?", (now, now))
        pause = limit_pause(conn, now)
        if pause is not None:  # a failed run from before `limited` existed
            conn.execute("UPDATE runs SET limit_until = ? WHERE id = ?", (now, pause["run_id"]))
        return len(waiting(conn))


def continue_limited(conn, workers: int, now: int | None = None) -> list[int]:
    """Continue the tasks that waited for the limit to reset, as far as workers,
    their agents' `max_parallel` and folders without isolation allow, at most
    `limit_batch` per tick (one when a usage window is nearly used up), and
    none while the weekly pause (`pause_at_week`) holds. A review the limit
    stopped is started again under the same limits, after them. Returns run ids."""
    now = db.now() if now is None else now
    cache = Seen()
    if not _to_continue(conn, workers, now, cache):  # most ticks: nothing waits, no write lock
        return []
    queued = []
    cache.closed = True
    try:
        with db.tx(conn):
            for task, review in _to_continue(conn, workers, now, cache):
                run_id = store.queue_review(conn, task) if review else store.queue_after_limit(conn, task)
                if run_id is not None:
                    queued.append(run_id)
    except Unseen:
        return []  # nothing was written: the next tick looks again
    return queued


def _to_continue(conn, workers: int, now: int, cache: dict) -> list[tuple]:
    """What `continue_limited` may start now: (task, whether it is a review)."""
    due = [(task, False) for task in due_to_continue(conn, now)]
    due += [(task, True) for task in due_reviews(conn, now)]
    if not due or week_pause(conn, now):
        return []
    busy = repolock.holds(conn, cache)
    load = agent_load(conn)
    percent = usage.used_percent(conn, now)
    batch = 1 if percent is not None and percent >= THROTTLE_PERCENT else settings.value("limit_batch")
    free = workers - active_count(conn)
    picked: list[tuple] = []
    reserved: list[tuple[repolock.Layout, str]] = []
    reserved_agents: Counter = Counter()
    for task, review in due:
        if len(picked) >= min(batch, free):
            break
        agent = reviews.agent_reviewer(conn, task) if review else agents.for_task(conn, task)
        if agent is None:
            continue
        if len(load.get(agent["id"], [])) + reserved_agents[agent["id"]] >= agents.max_parallel(agent):
            continue
        lay = layout(conn, task, cache)
        if repolock.collision(lay, busy) or repolock.collision(lay, reserved):
            continue
        picked.append((task, review))
        reserved_agents[agent["id"]] += 1
        reserved.append((lay, store.ref_text(task["key"], task["number"])))
    return picked


# ------------------------------------------------------------- the plan


class Unseen(Exception):
    """A folder `Seen` was not asked about before it was closed."""


class Seen(dict):
    """The cache of folder layouts (repolock.py) for a decision made twice:
    first freely, asking git, then `closed` inside the write transaction,
    where git is never run: a repository on a disk that does not answer would
    hold the lock, and every other write would fail as "database is locked".
    A folder that is new since the first look raises `Unseen`."""
    closed = False

    def __contains__(self, key) -> bool:
        found = super().__contains__(key)
        if self.closed and not found:
            raise Unseen(key)
        return found


def layout(conn, task, cache: dict) -> repolock.Layout:
    """Which folders a run of `task` isolates and which it changes in place
    (see repolock.py). A task picks one repository of its project, which
    comes first (as in the runner); the project's others are added with `--add-dir`."""
    return repolock.project_layout(conn, task["project_id"], agents.field(task, "repo_id"), cache,
                                   bool(agents.field(task, "repo_only", 0)))


def order_by(conn) -> str:
    """The queue order of tasks `t`: priority (P0 first), then age, then id."""
    return "t.priority, t.created_at, t.id"


def agent_load(conn) -> dict[int, list[str]]:
    """Agent id -> refs of the tasks whose active runs the agent is working on.
    A run queued without an agent counts for the agent its task would get."""
    load: dict[int, list[str]] = {}
    # No ORDER BY in SQL: `status IN (...)` alone is answered from the partial
    # index `runs_one_active`; sorting here keeps a tick from reading every run.
    rows = sorted(conn.execute(
        "SELECT r.id AS run_id, r.agent_id AS run_agent_id, t.*, p.key FROM runs r JOIN tasks t ON t.id = r.task_id "
        "JOIN projects p ON p.id = t.project_id WHERE r.status IN ('queued', 'running')"
    ), key=lambda row: row["run_id"])
    for row in rows:
        agent_id = row["run_agent_id"]
        if agent_id is None:
            agent = agents.for_task(conn, row)
            agent_id = agent["id"] if agent is not None else None
        if agent_id is not None:
            load.setdefault(agent_id, []).append(store.ref_text(row["key"], row["number"]))
    return load


def active_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM runs WHERE status IN ('queued', 'running')").fetchone()[0]


def workers_now(conn) -> int:
    """The workers the daemon runs with: what it recorded when it started
    (the setting may have changed since, and counts after a restart), else the setting."""
    try:
        recorded = int(db.get_meta(conn, WORKERS_KEY) or "")
    except ValueError:
        recorded = 0
    return recorded if recorded > 0 else settings.workers()


def queued_tasks(conn, project_id: int | None = None) -> list:
    """One-off tasks in To do, in queue order."""
    where = "WHERE t.kind = 'once' AND t.status = 'todo'"
    params: tuple = ()
    if project_id is not None:
        where += " AND t.project_id = ?"
        params = (project_id,)
    return conn.execute(
        f"SELECT t.*, p.key FROM tasks t JOIN projects p ON p.id = t.project_id {where} "
        f"ORDER BY {order_by(conn)}", params,
    ).fetchall()


def plan(conn, workers: int, now: int | None = None, cap: int | None = None, cache: dict | None = None) -> dict:
    """What the queue would do now, without doing it.

    Returns {"pause": limit_pause(...), "throttle": percent of the usage
    window or None, "entries": [...]}; one entry per task in To do, in queue
    order: {"task_id", "ref", "position" (1, 2, ... for tasks that can start
    once what they wait for is free, None for waiting ones), "reason" (why it
    waits), "blocker" (the ref it waits for, if any), "take" (it starts now),
    and for the reasons that name numbers: "agent" (name), "busy" and "limit"
    (the agent's active runs and `max_parallel`), "workers", "usage")}.
    `cap` (set while tasks stopped by the limit are still continuing) is how
    many new runs may start. `cache`: see `Seen`."""
    now = db.now() if now is None else now
    pause = limit_pause(conn, now)
    held = held_ids(conn)
    cache = {} if cache is None else cache
    busy = repolock.holds(conn, cache)
    load = agent_load(conn)
    percent = usage.used_percent(conn, now)
    throttled = percent is not None and percent >= THROTTLE_PERCENT
    week = week_pause(conn, now)
    active_tasks = [row["task_id"] for row in conn.execute(
        "SELECT task_id FROM runs WHERE status IN ('queued', 'running')")]
    active = len(active_tasks)
    free = max(0, workers - active)
    slots = 0 if pause or week else free
    reserved: list[tuple[repolock.Layout, str]] = []
    reserved_agents: Counter = Counter()
    started = 0
    entries = []
    position = 0
    # Read once, not per task: a long To do asked for the same few agents and
    # people again and again, and most tasks wait for nothing.
    people = {row["id"]: row for row in conn.execute("SELECT * FROM actors WHERE kind = 'human'")}
    picked: dict = {}  # (the task's agent, its project) -> agent
    linked = {row[0] for row in conn.execute(
        "SELECT task_id FROM task_deps UNION SELECT parent_id FROM tasks WHERE parent_id IS NOT NULL")}
    for task in queued_tasks(conn):
        ref = store.ref_text(task["key"], task["number"])
        entry = {"task_id": task["id"], "ref": ref, "position": None, "reason": None,
                 "blocker": None, "take": False}
        entries.append(entry)
        if task["id"] in active_tasks:
            entry["reason"] = "starting"
            continue
        if task["id"] in held:
            entry["reason"] = "held"
            continue
        person = people.get(task["assignee_id"])
        if person is not None:
            entry.update(reason="person", person=person["name"])
            continue
        choice = (task["agent_id"], task["project_id"])
        if choice not in picked:
            picked[choice] = agents.for_task(conn, task)
        agent = picked[choice]
        if agent is None:
            entry["reason"] = "no_agent"
            continue
        deps = store.open_dependencies(conn, task["id"]) if task["id"] in linked else []
        if task["id"] in linked and not agents.field(task, "is_epic", 0):
            deps += [ref for ref in store.open_subtasks(conn, task["id"]) if ref not in deps]
        if deps:
            entry.update(reason="deps", blocker=", ".join(deps))
            continue
        limit = agents.max_parallel(agent)
        working = load.get(agent["id"], [])
        if len(working) >= limit:
            entry.update(reason="agent", blocker=working[0], agent=agent["name"], busy=len(working), limit=limit)
            continue
        lay = layout(conn, task, cache)
        blocker = repolock.collision(lay, busy)
        if blocker:
            entry.update(reason="repo", blocker=blocker)
            continue
        position += 1
        entry["position"] = position
        if pause:
            entry["reason"] = "limit"
        elif week:
            entry.update(reason="week", usage=week["percent"], cap=week["cap"])
        elif free == 0:
            entry.update(reason="workers", workers=workers)
        elif throttled and started >= 1:
            entry.update(reason="throttle", usage=percent)
        elif cap is not None and started >= cap:
            entry["reason"] = "resume"
        elif (slots > 0 and len(working) + reserved_agents[agent["id"]] < limit
              and repolock.collision(lay, reserved) is None):
            entry["take"] = True
            slots -= 1
            started += 1
            reserved_agents[agent["id"]] += 1
            reserved.append((lay, ref))
    return {"pause": pause, "throttle": percent if throttled else None, "week": week, "entries": entries}


def week_pause(conn, now: int | None = None) -> dict | None:
    """{"percent", "cap"} when the `pause_at_week` setting stops the queue:
    that much of the weekly usage window is used. None otherwise. A manual
    Run still starts."""
    cap = settings.value("pause_at_week")
    if not cap:
        return None
    percent = usage.window_percent(conn, "seven_day", now)
    return {"percent": percent, "cap": cap} if percent is not None and percent >= cap else None


def claim(conn, workers: int, now: int | None = None, cap: int | None = None) -> list[int]:
    """Start a run for every queued task that may start now (at most `cap`
    when given). Returns run ids."""
    # Most ticks find an empty queue, or no room: look first without the write
    # lock and without asking git about every project.
    now = db.now() if now is None else now
    if conn.execute("SELECT 1 FROM tasks WHERE kind = 'once' AND status = 'todo' LIMIT 1").fetchone() is None:
        return []
    if cap == 0 or active_count(conn) >= workers or limit_pause(conn, now) or week_pause(conn, now):
        return []
    cache = Seen()
    if not any(entry["take"] for entry in plan(conn, workers, now, cap, cache)["entries"]):
        return []
    queued = []
    cache.closed = True
    try:
        with db.tx(conn):
            for entry in plan(conn, workers, now, cap, cache)["entries"]:
                if not entry["take"]:
                    continue
                task = store.get_task(conn, entry["task_id"])
                run_id = db.queue_run(conn, task["id"], "manual", **store.run_args(conn, task))
                if run_id is None:
                    continue
                store.set_status(conn, task["id"], "in_progress")
                queued.append(run_id)
    except Unseen:
        return []  # nothing was written: the next tick looks again
    return queued


REASONS = {
    "starting": "Starting",
    "held": "Waits: confirm the queue on Home",
    "no_agent": "No agent",
    "person": "Assigned to {person}: moves by hand",
    "deps": "Waits: {blocker}",
    "agent": "Waits: agent {agent} is busy ({busy} of {limit})",
    "repo": "Waits: repository without isolation is busy ({blocker})",
}
# Reasons of a task that is next in line: it keeps its place in the queue.
QUEUED_REASONS = {
    "limit": "paused by the usage limit",
    "workers": "waits: all {workers} slots are busy",
    "throttle": "waits: usage is over {usage}%, one new run per tick",
    "week": "paused: {usage}% of the week's usage is used (pause at {cap}%, see Usage)",
    "resume": "waits: tasks stopped by the usage limit continue first",
}


def describe(entry: dict) -> str:
    """A short line for a card: its place in the queue or what it waits for."""
    reason = entry["reason"]
    if reason in QUEUED_REASONS:
        text = QUEUED_REASONS[reason].format_map({"workers": 0, "usage": 0, **entry})
        if reason == "workers" and entry.get("workers") == 1:
            text = "waits: the only slot is busy"
        return f"#{entry['position']} in queue · {text}"
    if reason:
        return REASONS[reason].format_map({"agent": "", "busy": 0, "limit": 0, "person": "", **entry})
    if entry["take"]:
        return "Next: starts now"
    return f"#{entry['position']} in queue"
