"""Where SQL lives, and that the scheduler tick stays off the history of runs."""

import re
import sqlite3
from pathlib import Path

import pytest

from vibetrack import db, queries, scheduler, store, taskqueue
from vibetrack import web as web_package


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def test_the_web_layer_runs_no_sql():
    """Pages ask `queries` (and `store`) for rows; nothing under web/ talks to the database."""
    offenders = []
    for path in sorted(Path(web_package.__file__).parent.glob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"\.(execute|executemany|executescript)\(", line):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []


def seed(conn, tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    project = store.create_project(conn, "Site", "SITE", [str(folder)])
    store.set_project_allow_no_git(conn, project, True)
    agent = store.create_agent(conn, "Dev", "role")
    for n in range(40):
        task = store.create_task(conn, project, f"t{n}", "p", agent_id=agent, status="done" if n % 2 else "todo")
        conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at, finished_at, branch, base_commit) "
                     "VALUES (?, 'manual', 'ok', 1, 2, ?, 'abc')", (task, f"vibetrack/x-{n}"))
    return project


def scanned_runs(conn, statements):
    """The statements whose plan reads every row of `runs` (a SCAN, not a SEARCH)."""
    found = []
    for sql in dict.fromkeys(statements):
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        try:
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        except sqlite3.Error:
            continue
        names = {"runs", *re.findall(r"(?:FROM|JOIN) runs (?:AS )?(?!WHERE|JOIN|ON|LEFT)(\w+)", sql)}
        for row in plan:
            detail = row["detail"] if "detail" in row.keys() else row[3]
            scan = re.match(r"SCAN (\w+)", detail)
            if scan and scan.group(1) in names and "USING" not in detail:
                found.append((detail, " ".join(sql.split())[:120]))
    return found


def test_a_tick_does_not_read_every_run(conn, tmp_path):
    seed(conn, tmp_path)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    daemon = scheduler.Daemon(workers=2)
    try:
        daemon.dispatch = lambda run_id: None
        daemon.dispatch_merge = lambda c: None
        daemon.tick(conn)
        daemon.tick(conn)
    finally:
        conn.set_trace_callback(None)
        daemon.pool.shutdown(wait=False)
        daemon.merge_pool.shutdown(wait=False)
    assert statements
    # the hourly housekeeping may walk the runs that have a worktree; the tick itself must not
    ticked = [s for s in statements if "worktree" not in s]
    assert scanned_runs(conn, ticked) == []


def test_the_home_projects_query_does_not_group_every_run(conn, tmp_path):
    project = seed(conn, tmp_path)
    last = queries.project_last_runs(conn)
    assert set(last) == {project}
    newest = conn.execute("SELECT max(id) FROM runs").fetchone()[0]
    assert last[project]["queued_at"] == conn.execute("SELECT queued_at FROM runs WHERE id = ?", (newest,)).fetchone()[0]


def test_delete_meta(conn):
    db.set_meta(conn, "k", "v")
    db.delete_meta(conn, "k")
    db.delete_meta(conn, "k")  # nothing left: no error
    assert db.get_meta(conn, "k") is None


def test_agent_load_lists_the_oldest_run_first(conn, tmp_path):
    project = seed(conn, tmp_path)
    agent = store.create_agent(conn, "Other", "role")
    first = store.create_task(conn, project, "a", "p", agent_id=agent, status="in_progress")
    second = store.create_task(conn, project, "b", "p", agent_id=agent, status="in_progress")
    for task in (second, first):  # the later task is queued first, so its run has the lower id
        db.queue_run(conn, task, "manual", agent_id=agent)
    refs = taskqueue.agent_load(conn)[agent]
    assert refs == [store.ref_of(conn, second), store.ref_of(conn, first)]


def test_a_long_queue_is_planned_without_a_query_per_task(conn, tmp_path):
    """A board of 80 tasks in To do asked for the same agents and people 80 times each."""
    seed(conn, tmp_path)  # 20 tasks in To do, one agent
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        entries = taskqueue.plan(conn, 2)["entries"]
    finally:
        conn.set_trace_callback(None)
    assert len(entries) == 20
    per_task = [s for s in statements if re.search(r"FROM (actors|agents|task_deps)|t\.parent_id =", s)]
    assert len(per_task) < 10, per_task


def test_the_plan_still_sees_people_subtasks_and_dependencies(conn, tmp_path):
    from vibetrack import actors
    project = seed(conn, tmp_path)
    conn.execute("UPDATE tasks SET status = 'done'")
    agent = conn.execute("SELECT id FROM agents WHERE name = 'Dev'").fetchone()[0]
    first = store.create_task(conn, project, "first", "p", agent_id=agent, status="backlog")
    after = store.create_task(conn, project, "after", "p", agent_id=agent, status="todo")
    whole = store.create_task(conn, project, "whole", "p", agent_id=agent, status="todo")
    mine = store.create_task(conn, project, "mine", "p", status="todo")
    store.add_dependency(conn, after, first)
    conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (whole, first))
    conn.execute("UPDATE tasks SET agent_id = NULL, assignee_id = ? WHERE id = ?", (actors.owner_id(conn), mine))
    found = {e["task_id"]: (e["reason"], e["blocker"]) for e in taskqueue.plan(conn, 4)["entries"]}
    ref = store.ref_of(conn, first)
    assert found == {after: ("deps", ref), whole: ("deps", ref), mine: ("person", None)}
