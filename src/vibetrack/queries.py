"""Every read the dashboard makes, as SQL in one place.

The pages (`web/views.py`, `web/dashboard.py`, the routes) ask for rows by name
and shape them for a template; none of them writes SQL. A different database
only has to answer the functions here. Nothing in this module writes, except
`begin`, which opens the read transaction a page uses to see one moment.

The SQL carries the rules of the board, so a comment says why where a form is
not the obvious one: `status IN (...)` without an ORDER BY is what SQLite
answers from the partial index `runs_one_active` (a tick or a page never reads
every run), and the newest run of a task is found through `runs_by_task`.
"""

from vibetrack import taskqueue

# One-off tasks that are not closed yet: the "open" counts.
OPEN = "('todo', 'in_progress', 'blocked', 'review')"
CLOSED_SQL = "('done', 'canceled')"
# A run with the agent that ran it, for `run_agent`.
RUN_COLUMNS = ("r.*, ag.name AS agent_name, ag.color AS agent_color, ag.icon AS agent_icon, "
               "ag.is_default AS agent_default")
RUN_JOIN = "LEFT JOIN agents ag ON ag.id = r.agent_id"
TASK_COLUMNS = "t.id AS tid, t.number AS tnum, t.title, t.kind, p.key, p.name AS project_name"
# The task's last run stopped on the usage limit: it waits (see `limit_notice`), it did not fail.
LIMITED_LAST = ("EXISTS (SELECT 1 FROM runs lr WHERE lr.status = 'limited' "
                "AND lr.id = (SELECT max(id) FROM runs WHERE task_id = t.id))")
NO_ACTIVE_RUN = "NOT EXISTS (SELECT 1 FROM runs a WHERE a.task_id = t.id AND a.status IN ('queued', 'running'))"


def begin(conn) -> None:
    """Start the transaction a page reads in, so its sections agree with each other."""
    conn.execute("BEGIN")


# ------------------------------------------------------------ one row by id


def task_row(conn, task_id: int):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def task_kind(conn, task_id: int):
    return conn.execute("SELECT kind FROM tasks WHERE id = ?", (task_id,)).fetchone()


def task_with_key(conn, task_id: int, once_only: bool = False):
    """A task with its project's key, for the line that names it."""
    return conn.execute(
        "SELECT t.*, p.key FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?"
        + (" AND t.kind = 'once'" if once_only else ""), (task_id,)).fetchone()


def in_review(conn, task_id: int) -> bool:
    return conn.execute("SELECT 1 FROM tasks WHERE id = ? AND kind = 'once' AND status = 'review'",
                        (task_id,)).fetchone() is not None


def repo_row(conn, repo_id: int):
    return conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()


def attachment_row(conn, attachment_id: int):
    return conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()


def run_task_id(conn, run_id: int) -> int:
    return conn.execute("SELECT task_id FROM runs WHERE id = ?", (run_id,)).fetchone()["task_id"]


def active_run_id(conn, task_id: int):
    """The newest queued or running run of a task, as a row with its `id`."""
    return conn.execute(
        "SELECT id FROM runs WHERE task_id = ? AND status IN ('queued', 'running') ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def project_by_key(conn, key: str):
    return conn.execute("SELECT * FROM projects WHERE key = ?", (key.upper(),)).fetchone()


def projects(conn) -> list:
    return conn.execute("SELECT * FROM projects ORDER BY key").fetchall()


def repos(conn, project_id: int) -> list:
    return conn.execute("SELECT * FROM repos WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()


# ----------------------------------------------------------- task and run rows


def task_query(where: str = "") -> str:
    """A task as the pages show it: with its project, repository, assignee,
    reviewer and effective agent, subtask and dependency counts."""
    return (
        "SELECT t.*, p.key, p.name AS project_name, p.logo AS project_logo, r.label AS repo_label, "
        "(SELECT number FROM tasks pt WHERE pt.id = t.parent_id) AS parent_number, "
        "(SELECT count(*) FROM attachments a WHERE a.task_id = t.id) AS files, "
        # subtasks and how many of them are done; dependencies not closed yet
        "(SELECT count(*) FROM tasks s WHERE s.parent_id = t.id) AS sub_total, "
        "(SELECT count(*) FROM tasks s WHERE s.parent_id = t.id AND s.status = 'done') AS sub_done, "
        "(SELECT count(*) FROM task_deps d JOIN tasks dt ON dt.id = d.depends_on_id "
        f"WHERE d.task_id = t.id AND dt.status NOT IN {CLOSED_SQL}) AS open_deps, "
        # who it is assigned to (actors.py), and the agent that runs it: the
        # task's own, else the project's, else the default; none for a person
        "asg.kind AS assignee_kind, asg.name AS assignee_name, asg.contact AS assignee_contact, "
        # whoever was picked to review it (the task's, else the project's); none: the owner
        "rvw.name AS reviewer_name, rvw.kind AS reviewer_kind, "
        "ea.id AS eff_agent_id, ea.name AS eff_agent_name, ea.role AS eff_agent_role, "
        "ea.color AS eff_agent_color, ea.icon AS eff_agent_icon, ea.is_default AS eff_agent_default FROM tasks t "
        "JOIN projects p ON p.id = t.project_id "
        "LEFT JOIN actors asg ON asg.id = t.assignee_id "
        "LEFT JOIN actors rvw ON rvw.id = COALESCE(t.reviewer_id, p.reviewer_id) "
        "LEFT JOIN agents ea ON ea.id = CASE WHEN asg.kind = 'human' THEN NULL ELSE COALESCE(t.agent_id, p.agent_id, "
        "(SELECT id FROM agents WHERE is_default = 1)) END "
        # the repository a run starts in: the task's own, else the project's first
        "LEFT JOIN repos r ON r.id = COALESCE(t.repo_id, "
        "(SELECT min(id) FROM repos WHERE project_id = t.project_id)) "
        f"{where}"
    )


def task_view(conn, task_id: int):
    return conn.execute(task_query("WHERE t.id = ?"), (task_id,)).fetchone()


def tasks_view(conn, task_ids: list[int]) -> dict:
    """Task id -> `task_view` row, for a few tasks at once."""
    marks = ",".join("?" * len(task_ids))
    return {row["id"]: row for row in conn.execute(task_query(f"WHERE t.id IN ({marks})"), tuple(task_ids))}


def recurring_tasks(conn) -> list:
    return conn.execute(
        task_query("WHERE t.kind = 'recurring'")
        + " ORDER BY t.enabled DESC, t.next_run_at IS NULL, t.next_run_at, t.id"
    ).fetchall()


def upcoming(conn, column: str, limit: int) -> list:
    """Enabled recurring tasks by `next_run_at` or `retry_at`, soonest first."""
    if column not in ("next_run_at", "retry_at"):
        raise ValueError(column)
    return conn.execute(
        task_query(f"WHERE t.kind = 'recurring' AND t.enabled = 1 AND t.{column} IS NOT NULL "
                   f"ORDER BY t.{column}, t.id LIMIT ?"), (limit,)).fetchall()


def run_view(conn, run_id: int):
    return conn.execute(f"SELECT {RUN_COLUMNS} FROM runs r {RUN_JOIN} WHERE r.id = ?", (run_id,)).fetchone()


def recent_runs(conn, task_id: int, limit: int) -> list:
    return conn.execute(
        f"SELECT {RUN_COLUMNS} FROM runs r {RUN_JOIN} WHERE r.task_id = ? ORDER BY r.id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()


def run_of_session(conn, task_id: int, session_id: str):
    return conn.execute(
        f"SELECT {RUN_COLUMNS} FROM runs r {RUN_JOIN} WHERE r.task_id = ? AND r.session_id = ? "
        "ORDER BY r.id DESC LIMIT 1",
        (task_id, session_id),
    ).fetchone()


def feed_comments(conn, task_id: int, limit: int) -> list:
    """A task's comments, newest first. A note sent to the agent names the agent of the run it started."""
    return conn.execute(
        "SELECT c.*, sa.name AS sent_agent, ca.name AS actor_name, ca.kind AS actor_kind "
        "FROM comments c LEFT JOIN runs sr ON sr.id = c.sent_run_id "
        "LEFT JOIN agents sa ON sa.id = sr.agent_id LEFT JOIN actors ca ON ca.id = c.actor_id "
        "WHERE c.task_id = ? ORDER BY c.id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()


def last_agent_comment(conn, task_id: int):
    """The newest comment an agent (or a Claude Code session) wrote on the task."""
    return conn.execute(
        "SELECT c.* FROM comments c JOIN actors a ON a.id = c.actor_id "
        "WHERE c.task_id = ? AND a.kind = 'agent' ORDER BY c.id DESC LIMIT 1", (task_id,)
    ).fetchone()


def epic_report(conn, task_id: int):
    """The final report of an epic whose subtasks are all closed: the newest
    comment VibeTrack itself wrote on it (plans.settle_epics), or None."""
    return conn.execute(
        "SELECT c.* FROM comments c JOIN actors a ON a.id = c.actor_id JOIN tasks t ON t.id = c.task_id "
        "WHERE c.task_id = ? AND a.kind = 'system' AND t.is_epic = 1 "
        "AND EXISTS (SELECT 1 FROM tasks s WHERE s.parent_id = t.id) "
        "AND NOT EXISTS (SELECT 1 FROM tasks s WHERE s.parent_id = t.id AND s.status NOT IN ('done', 'canceled')) "
        "ORDER BY c.id DESC LIMIT 1", (task_id,)
    ).fetchone()


# ------------------------------------------------------------------ the board


def project_tab_counts(conn, where: str) -> list:
    """Every project with how many tasks match `where` (a clause on `t`)."""
    return conn.execute(
        "SELECT p.id, p.key, p.name, p.logo, "
        f"(SELECT count(*) FROM tasks t WHERE t.project_id = p.id AND {where}) AS n "
        "FROM projects p ORDER BY p.key"
    ).fetchall()


def _lane_where(status: str, project_id: int | None, top: bool) -> tuple[str, list]:
    where = "WHERE t.kind = 'once' AND t.status = ?"
    params: list = [status]
    if project_id is not None:
        where += " AND t.project_id = ?"
        params.append(project_id)
    if top:
        where += " AND t.parent_id IS NULL"
    return where, params


def lane_count(conn, status: str, project_id: int | None, top: bool) -> int:
    where, params = _lane_where(status, project_id, top)
    return conn.execute(f"SELECT count(*) FROM tasks t {where}", params).fetchone()[0]


def lane_tasks(conn, status: str, project_id: int | None, top: bool, closed_limit: int) -> list:
    """One lane of the board. To do is the queue: in the order agents take it.
    The other open lanes put the most urgent first, newest first within a
    priority; the closed lanes show the latest `closed_limit` ones."""
    where, params = _lane_where(status, project_id, top)
    if status == "todo":
        order = f" ORDER BY {taskqueue.order_by(conn)}"
    elif status in ("done", "canceled"):
        order = " ORDER BY t.updated_at DESC, t.id DESC"
    else:
        order = " ORDER BY t.priority, t.updated_at DESC, t.id DESC"
    limit = f" LIMIT {int(closed_limit)}" if status in ("done", "canceled") else ""
    return conn.execute(task_query(where) + order + limit, params).fetchall()


def closed_page(conn, status: str, project_id: int | None, limit: int, offset: int) -> list:
    where, params = _lane_where(status, project_id, False)
    return conn.execute(
        task_query(where) + " ORDER BY t.updated_at DESC, t.id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()


def merging_items(conn) -> dict:
    """Task id -> its open item in the merge queue."""
    return {row["task_id"]: row for row in conn.execute(
        "SELECT * FROM merge_queue WHERE status IN ('queued', 'merging', 'resolving')")}


# ---------------------------------------------------------------- projects page


def project_counts(conn, project_id: int):
    return conn.execute(
        "SELECT "
        "sum(kind = 'recurring') AS recurring, "
        "sum(kind = 'recurring' AND enabled = 1) AS scheduled, "
        "sum(kind = 'once' AND status = 'todo') AS todo, "
        "sum(kind = 'once' AND status = 'in_progress') AS in_progress, "
        "sum(kind = 'once' AND status = 'blocked') AS blocked, "
        "sum(kind = 'once' AND status = 'review') AS review, "
        "sum(kind = 'once' AND status = 'done') AS done, "
        f"sum(kind = 'once' AND status IN {OPEN}) AS open "
        "FROM tasks WHERE project_id = ?",
        (project_id,),
    ).fetchone()


def project_recent_runs(conn, project_id: int, limit: int) -> list:
    return conn.execute(
        f"SELECT {RUN_COLUMNS}, t.title, t.id AS tid, t.number AS tnum FROM runs r JOIN tasks t ON t.id = r.task_id "
        f"{RUN_JOIN} WHERE t.project_id = ? ORDER BY r.id DESC LIMIT ?",
        (project_id, limit),
    ).fetchall()


def project_working_runs(conn, project_id: int) -> list:
    return sorted(conn.execute(
        f"SELECT {RUN_COLUMNS} FROM runs r JOIN tasks t ON t.id = r.task_id {RUN_JOIN} "
        "WHERE t.project_id = ? AND r.status IN ('queued', 'running')",
        (project_id,),
    ), key=lambda run: run["id"])


# ------------------------------------------------------------------ agents page


def person_open_count(conn, person_id: int) -> int:
    return conn.execute(
        f"SELECT count(*) FROM tasks WHERE kind = 'once' AND status IN {OPEN} AND assignee_id = ?",
        (person_id,)).fetchone()[0]


def agent_open_count(conn, agent_id: int, default_id: int | None) -> int:
    """Open one-off tasks an agent would take: its own, else its project's, else the default's."""
    return conn.execute(
        "SELECT count(*) FROM tasks t JOIN projects p ON p.id = t.project_id "
        f"WHERE t.kind = 'once' AND t.status IN {OPEN} "
        "AND COALESCE(t.agent_id, p.agent_id, ?) = ? "
        "AND NOT EXISTS (SELECT 1 FROM actors ac WHERE ac.id = t.assignee_id AND ac.kind = 'human')",
        (default_id, agent_id),
    ).fetchone()[0]


def agent_runs_since(conn, agent_id: int, since: int) -> int:
    return conn.execute(
        "SELECT count(*) FROM runs WHERE agent_id = ? AND queued_at >= ?", (agent_id, since)
    ).fetchone()[0]


def agent_working_runs(conn, agent_id: int) -> list:
    return sorted(conn.execute(
        f"SELECT {RUN_COLUMNS}, t.title FROM runs r JOIN tasks t ON t.id = r.task_id {RUN_JOIN} "
        "WHERE r.agent_id = ? AND r.status IN ('queued', 'running')",
        (agent_id,),
    ), key=lambda run: run["id"])  # sorted here: ORDER BY would make SQLite read every run


def agent_recent_runs(conn, agent_id: int, limit: int) -> list:
    return conn.execute(
        f"SELECT {RUN_COLUMNS}, t.title, t.id AS tid, t.number AS tnum, p.key FROM runs r "
        f"JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id {RUN_JOIN} "
        "WHERE r.agent_id = ? ORDER BY r.id DESC LIMIT ?",
        (agent_id, limit),
    ).fetchall()


# ------------------------------------------------------------------------ Home


def window_runs(conn, since: int) -> list:
    """Runs queued or finished since `since`."""
    return conn.execute(
        "SELECT r.id, r.status, r.outcome, r.queued_at, r.started_at, r.finished_at, r.agent_id, "
        "t.project_id FROM runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.queued_at >= ? OR r.finished_at >= ?",
        (since, since),
    ).fetchall()


def done_counts(conn, now: int, week: int, before: int):
    """(tasks done in the last week, tasks done the week before), by `updated_at`."""
    return conn.execute(
        "SELECT sum(updated_at > ?), sum(updated_at > ? AND updated_at <= ?) FROM tasks "
        "WHERE kind = 'once' AND status = 'done' AND updated_at > ? AND updated_at <= ?",
        (week, before, week, before, now),
    ).fetchone()


def waiting_review(conn, limit: int) -> list:
    """One-off tasks in Review whose last run is over, with that run, its agent and
    the note an interactive session handed in. `task_reviewer` and
    `project_reviewer` say who was picked to look at it."""
    return conn.execute(
        f"SELECT {TASK_COLUMNS}, t.updated_at, t.reviewer_id AS task_reviewer, p.reviewer_id AS project_reviewer, "
        "r.id AS rid, r.status, r.outcome, r.summary, r.error, ag.name AS agent_name, "
        "ag.color AS agent_color, ag.icon AS agent_icon, "
        "(SELECT c.body FROM comments c JOIN actors ca ON ca.id = c.actor_id "
        " WHERE c.task_id = t.id AND ca.kind = 'agent' "
        " AND c.created_at >= COALESCE(r.finished_at, 0) ORDER BY c.id DESC LIMIT 1) AS handed_in "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        "LEFT JOIN runs r ON r.id = (SELECT max(id) FROM runs WHERE task_id = t.id) "
        "LEFT JOIN agents ag ON ag.id = r.agent_id "
        f"WHERE t.kind = 'once' AND t.status = 'review' AND {NO_ACTIVE_RUN} "
        f"ORDER BY t.updated_at DESC LIMIT {int(limit)}"
    ).fetchall()


def all_repos(conn, limit: int) -> list:
    return conn.execute(
        "SELECT r.id, r.path, r.label, p.id AS pid, p.key, p.name AS project_name FROM repos r "
        "JOIN projects p ON p.id = r.project_id ORDER BY p.key, r.id LIMIT ?", (limit,)
    ).fetchall()


def blocked_tasks(conn, limit: int) -> list:
    """One-off tasks in Blocked with nothing running, most urgent first, with
    what the escalation needs (agent, project, assignee) and the agent of their latest run."""
    return conn.execute(
        f"SELECT {TASK_COLUMNS}, t.updated_at, t.blocked_reason, t.agent_id, t.project_id, t.assignee_id, "
        "r.id AS rid, ag.name AS agent_name, ag.color AS agent_color, ag.icon AS agent_icon "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        "LEFT JOIN runs r ON r.id = (SELECT max(id) FROM runs WHERE task_id = t.id) "
        "LEFT JOIN agents ag ON ag.id = r.agent_id "
        f"WHERE t.kind = 'once' AND t.status = 'blocked' AND {NO_ACTIVE_RUN} "
        f"ORDER BY t.priority, t.updated_at DESC LIMIT {int(limit)}"
    ).fetchall()


def run_problems(conn, limit: int) -> list:
    """Tasks whose latest finished run ended blocked, failed or timed out, with nothing running since."""
    # The latest finished run of each task is found through `runs_by_task`
    # (one index step per task), not by grouping every run there ever was.
    return conn.execute(
        f"SELECT r.id AS rid, r.status, r.outcome, r.summary, r.error, r.finished_at, {TASK_COLUMNS} "
        "FROM tasks t JOIN runs r ON r.id = (SELECT max(x.id) FROM runs x WHERE x.task_id = t.id "
        "AND x.status IN ('ok', 'failed', 'timeout')) "
        "JOIN projects p ON p.id = t.project_id "
        "WHERE (r.status IN ('failed', 'timeout') OR r.outcome = 'blocked') "
        # a one-off task in Review is listed once, by `waiting_review`, one in Blocked by `blocked_tasks`
        "AND NOT (t.kind = 'once' AND t.status IN ('blocked', 'review', 'done', 'canceled')) "
        f"AND {NO_ACTIVE_RUN} AND NOT {LIMITED_LAST} ORDER BY r.finished_at DESC LIMIT {int(limit)}"
    ).fetchall()


def last_finished_statuses(conn, task_id: int, count: int) -> list:
    return conn.execute(
        "SELECT status FROM runs WHERE task_id = ? AND status IN ('ok', 'failed', 'timeout') "
        "ORDER BY id DESC LIMIT ?", (task_id, count),
    ).fetchall()


def stale_in_progress(conn, idle_before: int, limit: int) -> list:
    """In progress, nothing running and no interactive session holding it since `idle_before`."""
    return conn.execute(
        f"SELECT {TASK_COLUMNS}, max(t.updated_at, COALESCE(t.claimed_at, 0)) AS since "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        "WHERE t.kind = 'once' AND t.status = 'in_progress' "
        "AND max(t.updated_at, COALESCE(t.claimed_at, 0)) <= ? "
        "AND (t.claimed_session IS NULL OR EXISTS (SELECT 1 FROM runs x WHERE x.task_id = t.id "
        "AND x.session_id = t.claimed_session)) "
        f"AND {NO_ACTIVE_RUN} AND NOT {LIMITED_LAST} ORDER BY since LIMIT {int(limit)}",
        (idle_before,),
    ).fetchall()


def paused_recurring(conn, limit: int) -> list:
    return conn.execute(
        f"SELECT {TASK_COLUMNS}, t.updated_at FROM tasks t JOIN projects p ON p.id = t.project_id "
        f"WHERE t.kind = 'recurring' AND t.enabled = 0 ORDER BY t.updated_at DESC LIMIT {int(limit)}"
    ).fetchall()


def working_runs(conn, limit: int) -> list:
    return conn.execute(
        f"SELECT {RUN_COLUMNS}, t.title, t.id AS tid, t.number AS tnum, p.key, p.name AS project_name "
        f"FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id {RUN_JOIN} "
        "WHERE r.status IN ('queued', 'running') "
        f"ORDER BY r.status = 'running' DESC, r.id LIMIT {int(limit)}"
    ).fetchall()


def recently_done_runs(conn, limit: int) -> list:
    return conn.execute(
        f"SELECT {RUN_COLUMNS}, t.title, t.id AS tid, t.number AS tnum, p.key, p.name AS project_name "
        f"FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id {RUN_JOIN} "
        "WHERE r.status = 'ok' AND (r.outcome IS NULL OR r.outcome != 'blocked') "
        f"ORDER BY r.finished_at DESC, r.id DESC LIMIT {int(limit)}"
    ).fetchall()


def project_week(conn, since: int, now: int) -> list:
    """Every project with its open, in-progress and done-this-week counts."""
    return conn.execute(
        "SELECT p.id, p.key, p.name, p.logo, "
        "(SELECT count(*) FROM tasks t WHERE t.project_id = p.id AND t.kind = 'once' "
        f" AND t.status IN {OPEN}) AS open, "
        "(SELECT count(*) FROM tasks t WHERE t.project_id = p.id AND t.kind = 'once' "
        " AND t.status = 'in_progress') AS in_progress, "
        "(SELECT count(*) FROM tasks t WHERE t.project_id = p.id AND t.kind = 'once' "
        " AND t.status = 'done' AND t.updated_at > ? AND t.updated_at <= ?) AS done_week "
        "FROM projects p ORDER BY p.key LIMIT 100",
        (since, now),
    ).fetchall()


def project_last_runs(conn) -> dict:
    """Project id -> the newest run of any of its tasks."""
    return {
        row["project_id"]: row for row in conn.execute(
            # each task's newest run through `runs_by_task`, the newest of a project's tasks
            "SELECT t.project_id, r.status, r.outcome, r.queued_at, r.started_at, r.finished_at FROM runs r "
            "JOIN tasks t ON t.id = r.task_id JOIN (SELECT t2.project_id AS pid, "
            "max((SELECT max(x.id) FROM runs x WHERE x.task_id = t2.id)) AS rid FROM tasks t2 "
            "GROUP BY t2.project_id) m ON m.rid = r.id"
        )
    }
