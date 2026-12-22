"""Backlog and the To do queue: the scheduler hands To do to agents."""

import json
import os
import sqlite3

import pytest

from conftest import logged_in
from vibetrack import db, mcp_server, scheduler, store, taskqueue, usage
from vibetrack.web import dashboard
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
ALIVE = {"alive": True, "heartbeat": 0}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def app(home):
    return create_app(7878)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


def project(conn, home, key, folders=None):
    paths = []
    for name in folders or [key.lower()]:
        folder = home / name
        folder.mkdir(exist_ok=True)
        paths.append(str(folder))
    return store.create_project(conn, key, key, paths)


def task(conn, project_id, title="t", agent=None, status="todo"):
    return store.create_task(conn, project_id, title, "do it", agent_id=agent, status=status)


def active(conn):
    return [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM runs WHERE status IN ('queued', 'running') ORDER BY id")]


def finish_all(conn, status="ok", error=None, at=None):
    conn.execute("UPDATE runs SET status = ?, error = ?, finished_at = ? WHERE status IN ('queued', 'running')",
                 (status, error, at or db.now()))


class Recording(scheduler.Daemon):
    """The real tick, with dispatching recorded instead of running claude."""

    def __init__(self, workers=scheduler.WORKERS):  # the default of the setting
        super().__init__(workers=workers)
        self.sent = []

    def dispatch(self, run_id):
        self.sent.append(run_id)

    def tidy(self, conn):
        pass


# ------------------------------------------------------------ the status


def test_backlog_is_a_status_and_the_first_column(conn, home, client):
    p = project(conn, home, "AA")
    draft = task(conn, p, "an idea", status="backlog")
    assert store.get_task(conn, draft)["status"] == "backlog"
    store.set_status(conn, draft, "todo")
    store.set_status(conn, draft, "backlog")
    page = client.get("/tasks").text
    lanes = [lane for lane in ("lane-backlog", "lane-todo", "lane-in_progress", "lane-review") if lane in page]
    assert lanes == ["lane-backlog", "lane-todo", "lane-in_progress", "lane-review"]
    assert page.index("lane-backlog") < page.index("lane-todo")
    assert "an idea" in page and "Agents leave them alone" in page
    with pytest.raises(store.Invalid):
        store.set_status(conn, draft, "someday")


def test_a_task_made_through_mcp_waits_in_backlog(conn, home):
    project(conn, home, "LAND")
    created = mcp_server.create_task(conn, "LAND", "Later", "Do it later.")
    task_id = int(created["id"].split("-")[1])
    daemon = Recording()
    daemon.tick(conn)
    assert store.get_task(conn, task_id)["status"] == "backlog"
    assert active(conn) == [] and daemon.sent == []


def test_the_board_dialog_can_create_in_backlog(client, conn, home, token):
    p = project(conn, home, "AA")
    response = client.post("/tasks", data={"_token": token, "kind": "once", "ctx": "list", "project_id": p,
                                           "title": "Draft", "column": "backlog"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    row = conn.execute("SELECT status FROM tasks WHERE title = 'Draft'").fetchone()
    assert row["status"] == "backlog"
    assert "New task in Backlog" in client.get("/tasks/new?kind=once&status=backlog").text


# ------------------------------------------------------------- the queue


def test_a_task_moved_to_to_do_starts_on_the_next_tick(conn, home):
    p = project(conn, home, "AA")
    draft = task(conn, p, status="backlog")
    daemon = Recording()
    daemon.tick(conn)
    assert active(conn) == []
    store.move_task(conn, draft, "backlog", "todo")
    daemon.tick(conn)  # one scheduler cycle, no Run pressed
    run = conn.execute("SELECT * FROM runs WHERE task_id = ?", (draft,)).fetchone()
    assert run["status"] == "queued" and daemon.sent == [run["id"]]
    assert store.get_task(conn, draft)["status"] == "in_progress"
    daemon.tick(conn)  # not taken twice
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ?", (draft,)).fetchone()[0] == 1


def test_two_tasks_of_one_repository_run_one_after_the_other(conn, home):
    p = project(conn, home, "AA")
    # different agents, so only the repository keeps them apart
    first = task(conn, p, "first", store.create_agent(conn, "One"))
    second = task(conn, p, "second", store.create_agent(conn, "Two"))
    assert len(taskqueue.claim(conn, workers=5)) == 1 and active(conn) == [first]
    entry = next(e for e in taskqueue.plan(conn, 5)["entries"] if e["task_id"] == second)
    assert (entry["reason"], entry["blocker"]) == ("repo", f"AA-{first}")
    assert taskqueue.describe(entry) == f"Waits: repository without isolation is busy (AA-{first})"
    assert taskqueue.claim(conn, workers=5) == []
    finish_all(conn)
    assert len(taskqueue.claim(conn, workers=5)) == 1 and active(conn) == [second]


def test_a_project_with_several_repositories_locks_them_all(conn, home):
    both = project(conn, home, "AA", ["front", "back"])
    back_only = project(conn, home, "BB", ["back"])
    task(conn, both, "both", store.create_agent(conn, "One"))
    waiting = task(conn, back_only, "back", store.create_agent(conn, "Two"))
    taskqueue.claim(conn, workers=5)
    assert waiting not in active(conn)
    assert len(active(conn)) == 1


def test_a_task_started_with_run_holds_its_repository_too(conn, home):
    p = project(conn, home, "AA")
    manual = task(conn, p, "manual", status="backlog")
    store.run_now(conn, manual)  # Run: at once, outside the queue, even from Backlog
    assert active(conn) == [manual]
    queued = task(conn, p, "queued", store.create_agent(conn, "Other"))
    assert taskqueue.claim(conn, workers=5) == []
    finish_all(conn)
    taskqueue.claim(conn, workers=5)
    assert active(conn) == [queued]


def test_different_repositories_run_in_parallel_up_to_the_workers(conn, home):
    ids = [task(conn, project(conn, home, key), key, store.create_agent(conn, key)) for key in ("AA", "BB", "CC")]
    assert len(taskqueue.claim(conn, workers=2)) == 2
    assert active(conn) == ids[:2]  # oldest first; the third waits for a free worker
    plan = taskqueue.plan(conn, 2)["entries"]
    assert [(e["task_id"], e["position"], e["take"]) for e in plan] == [(ids[2], 1, False)]
    assert taskqueue.describe(plan[0]) == "#1 in queue · waits: all 2 slots are busy"


def test_queue_order_is_age_then_id_and_runs_never_start_twice(conn, home):
    p = project(conn, home, "AA")
    older, newer = task(conn, p, "older"), task(conn, p, "newer")
    conn.execute("UPDATE tasks SET created_at = 10 WHERE id = ?", (newer,))
    conn.execute("UPDATE tasks SET created_at = 20 WHERE id = ?", (older,))
    assert [e["task_id"] for e in taskqueue.plan(conn, 2)["entries"]] == [newer, older]
    # a To do task that already has an active run is not taken again
    db.queue_run(conn, newer, "manual")
    entries = taskqueue.plan(conn, 2)["entries"]
    assert entries[0]["reason"] == "starting" and not entries[0]["take"]


def test_a_task_with_open_subtasks_waits_for_them(conn, home):
    """A task that is not an epic but has subtasks (a check of their work)
    started at once and found nothing to check: it waits for them now."""
    p = project(conn, home, "AA")
    parent = task(conn, p, "check the whole thing")
    sub = store.create_task(conn, p, "part", "do the part", parent_id=parent)
    entry = next(e for e in taskqueue.plan(conn, 2)["entries"] if e["task_id"] == parent)
    assert entry["reason"] == "deps" and entry["blocker"] == store.ref_of(conn, sub)
    store.set_status(conn, sub, "done")
    entry = next(e for e in taskqueue.plan(conn, 2)["entries"] if e["task_id"] == parent)
    assert entry["reason"] != "deps"


def test_priority_orders_the_queue(conn, home):
    p = project(conn, home, "AA")
    first, urgent = task(conn, p, "first"), task(conn, p, "urgent")
    store.update_task(conn, urgent, priority="P0")
    assert [e["task_id"] for e in taskqueue.plan(conn, 2)["entries"]] == [urgent, first]


def test_a_task_waits_for_its_dependencies(conn, home):
    p = project(conn, home, "AA")
    dep = task(conn, p, "dependency", status="backlog")
    waits = task(conn, project(conn, home, "BB"), "waits")
    store.add_dependency(conn, waits, dep)
    entry = taskqueue.plan(conn, 2)["entries"][0]
    assert (entry["reason"], taskqueue.describe(entry)) == ("deps", f"Waits: AA-{dep}")
    assert taskqueue.claim(conn, workers=2) == []
    store.set_status(conn, dep, "done")
    assert len(taskqueue.claim(conn, workers=2)) == 1 and active(conn) == [waits]


def test_a_task_without_an_agent_waits(conn, home, monkeypatch):
    task(conn, project(conn, home, "AA"))
    monkeypatch.setattr(taskqueue.agents, "for_task", lambda conn, task: None)
    entry = taskqueue.plan(conn, 2)["entries"][0]
    assert taskqueue.describe(entry) == "No agent"
    assert taskqueue.claim(conn, workers=2) == []


def test_to_do_back_to_backlog_takes_a_task_out_of_the_queue(conn, home):
    p = project(conn, home, "AA")
    queued = task(conn, p)
    store.move_task(conn, queued, "todo", "backlog")
    assert taskqueue.claim(conn, workers=2) == [] and active(conn) == []


# ------------------------------------------------------ the usage limit


def test_a_limit_error_pauses_the_queue_until_it_resets(conn, home):
    first = task(conn, project(conn, home, "AA"), "first")
    second = task(conn, project(conn, home, "BB"), "second", store.create_agent(conn, "Other"))
    now = db.now()
    store.run_now(conn, first)
    finish_all(conn, "failed", f"Claude AI usage limit reached|{now + 7200}", at=now - 10)
    assert taskqueue.limit_pause(conn, now)["until"] == now + 7200
    assert taskqueue.claim(conn, workers=2, now=now) == [] and active(conn) == []
    entry = next(e for e in taskqueue.plan(conn, 2, now)["entries"] if e["task_id"] == second)
    assert entry["reason"] == "limit" and "usage limit" in taskqueue.describe(entry)
    # Home says so under Needs your attention
    attn = dashboard.attention(conn, now, ALIVE)
    assert attn["rows"][0]["kind"] == "limit" and attn["rows"][0]["until"] == now + 7200
    # after the reset the queue goes on
    assert taskqueue.limit_pause(conn, now + 7201) is None
    assert len(taskqueue.claim(conn, workers=2, now=now + 7201)) == 1


def test_the_reset_time_comes_from_the_usage_seen_or_an_hour(conn, home):
    task(conn, project(conn, home, "AA"))
    now = db.now()
    run_id = db.queue_run(conn, task(conn, project(conn, home, "BB"), status="backlog"), "manual")
    conn.execute("UPDATE runs SET status = 'failed', error = 'You''ve hit your limit · resets 6pm', "
                 "finished_at = ? WHERE id = ?", (now, run_id))
    assert taskqueue.limit_pause(conn, now)["until"] == now + taskqueue.LIMIT_PAUSE_SEC
    usage.save(conn, {"windows": {"five_hour": {"utilization": 1.0, "resets_at": now + 600, "status": "rejected"},
                                  "seven_day": {"utilization": 0.3, "resets_at": now + 90000}}})
    assert taskqueue.limit_pause(conn, now)["until"] == now + 600
    assert taskqueue.claim(conn, workers=2, now=now + 60) == []
    assert len(taskqueue.claim(conn, workers=2, now=now + 601)) == 1


def test_other_failures_and_a_later_success_do_not_pause(conn, home):
    task(conn, project(conn, home, "AA"))
    other = task(conn, project(conn, home, "BB"), status="backlog")
    now = db.now()
    run_id = db.queue_run(conn, other, "manual")
    conn.execute("UPDATE runs SET status = 'failed', error = 'boom', finished_at = ? WHERE id = ?", (now, run_id))
    assert taskqueue.limit_pause(conn, now) is None
    conn.execute("UPDATE runs SET error = '5-hour limit reached ∙ resets 3pm', finished_at = ? WHERE id = ?",
                 (now - 100, run_id))
    assert taskqueue.limit_pause(conn, now) is not None
    later = db.queue_run(conn, other, "manual")
    conn.execute("UPDATE runs SET status = 'ok', finished_at = ? WHERE id = ?", (now - 50, later))
    assert taskqueue.limit_pause(conn, now) is None


# ------------------------------------------------------- the migration


def old_database(path):
    old = sqlite3.connect(path, isolation_level=None)
    # the version just before the queue migration (the rebuild that creates `queue_hold`)
    previous = max(i for i, m in enumerate(db.MIGRATIONS) if isinstance(m, db.Rebuild) and "queue_hold" in m)
    for script in db.MIGRATIONS[:previous]:
        db.apply_migration(old, script)
    old.execute(f"PRAGMA user_version = {previous}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO repos (project_id, path) VALUES (1, ?)", (str(path.parent),))
    for title, status in (("never ran", "todo"), ("also never", "todo"), ("ran once", "todo"), ("done", "done")):
        old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
                    "VALUES (1, 'once', ?, 'p', ?, 1, 1)", (title, status))
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at, finished_at) VALUES (3, 'manual', 'ok', 1, 2)")
    old.execute("INSERT INTO meta (key, value) VALUES ('autopilot', '1')")
    old.close()


def test_the_upgrade_holds_old_to_do_tasks_until_the_person_confirms(home, monkeypatch):
    path = home / "old" / "vibetrack.db"
    path.parent.mkdir()
    old_database(path)
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert [r["status"] for r in conn.execute("SELECT status FROM tasks ORDER BY id")] == ["todo", "todo", "todo", "done"]
    assert taskqueue.held_ids(conn) == {1, 2} and taskqueue.held_waiting(conn) == 2
    assert db.get_meta(conn, "autopilot") is None
    # nothing old starts on its own; the task that ran before is not held
    assert len(taskqueue.claim(conn, workers=5)) == 1
    assert active(conn) == [3]
    finish_all(conn)
    assert taskqueue.claim(conn, workers=5) == []
    entry = taskqueue.plan(conn, 5)["entries"][0]
    assert taskqueue.describe(entry) == "Waits: confirm the queue on Home"
    # Home: Move all to Backlog
    assert taskqueue.hold_to_backlog(conn) == 2
    assert [r["status"] for r in conn.execute("SELECT status FROM tasks WHERE id IN (1, 2)")] == ["backlog"] * 2
    assert taskqueue.held_waiting(conn) == 0 and db.get_meta(conn, taskqueue.HOLD_KEY) is None
    conn.close()


def test_a_fresh_database_holds_nothing(conn):
    assert db.get_meta(conn, taskqueue.HOLD_KEY) is None and taskqueue.held_waiting(conn) == 0


def test_home_banner_moves_the_held_tasks_or_lets_agents_take_them(client, conn, home, token):
    p = project(conn, home, "AA")
    held = [task(conn, p, f"old {n}", store.create_agent(conn, f"A{n}")) for n in range(2)]
    db.set_meta(conn, taskqueue.HOLD_KEY, json.dumps(held))
    page = client.get("/").text
    assert "2 tasks in the To do queue." in page and "Move all to Backlog" in page
    response = client.post("/queue/hold/release", data={"_token": token, "next": "/"}, follow_redirects=False)
    assert response.status_code == 303
    assert "in the To do queue." not in client.get("/").text
    assert len(taskqueue.claim(conn, workers=5)) == 1  # one repository: one at a time

    db.set_meta(conn, taskqueue.HOLD_KEY, json.dumps(held))
    client.post("/queue/hold/backlog", data={"_token": token, "next": "/"}, follow_redirects=False)
    statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM tasks")}
    assert sorted(statuses.values()) == ["backlog", "in_progress"]


# ---------------------------------------------------------------- the UI


def test_cards_in_to_do_show_their_place_or_what_they_wait_for(client, conn, home):
    p = project(conn, home, "AA")
    first = task(conn, p, "first", store.create_agent(conn, "One"))
    task(conn, p, "second", store.create_agent(conn, "Two"))
    board = client.get("/tasks").text
    assert "Next: starts now" in board and "#2 in queue" in board
    taskqueue.claim(conn, workers=5)
    board = client.get("/tasks").text
    assert f"Waits: repository without isolation is busy (AA-{first})" in board
    assert "Autopilot" not in board


def test_home_next_lists_the_queue(client, conn, home):
    p = project(conn, home, "AA")
    task(conn, p, "Queued work")
    data = dashboard.home(conn, db.now(), ALIVE)
    assert [i["task"]["title"] for i in data["queue_next"]] == ["Queued work"]
    page = client.get("/").text
    assert "To do queue" in page and "Queued work" in page and "Next: starts now" in page


# -------------------------------------------------- parallel runs on Home


def test_home_warns_when_agents_work_in_parallel(client, conn, home):
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    task(conn, project(conn, home, "AA"), "first", one)
    assert "working in parallel" not in client.get("/").text
    task(conn, project(conn, home, "BB"), "second", two)
    taskqueue.claim(conn, workers=5)
    page = client.get("/").text
    assert "2 agents are working in parallel — the limit is used up faster." in page
    assert "one new run at a time" not in page
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.9, "resets_at": db.now() + 3600}}})
    assert "Usage is over 90%, so the queue starts one new run at a time." in client.get("/").text


def test_home_says_a_new_workers_value_waits_for_the_daemon(client, conn, home, monkeypatch):
    monkeypatch.delenv("VIBETRACK_WORKERS", raising=False)
    task(conn, project(conn, home, "AA"))
    db.set_meta(conn, taskqueue.WORKERS_KEY, "4")
    assert "applies after it restarts" not in client.get("/").text
    monkeypatch.setenv("VIBETRACK_WORKERS", "5")
    page = client.get("/").text
    assert "The daemon works on 4 runs at once. The new setting (5) applies after it restarts" in page


def test_the_card_names_the_agents_places(client, conn, home, monkeypatch):
    import subprocess
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = home / "repo"
    repo.mkdir()
    for args in (("init", "--quiet", "-b", "main"), ("add", "-A"),
                 ("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--quiet", "--allow-empty", "-m", "x")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    p = store.create_project(conn, "AA", "AA", [str(repo)])
    agent = store.create_agent(conn, "Backend", max_parallel=2)
    for n in range(3):
        task(conn, p, f"t{n}", agent)
    taskqueue.claim(conn, workers=5)
    board = client.get("/tasks").text
    assert "Waits: agent Backend is busy (2 of 2)" in board
    assert "Waits: repository" not in board  # runs in worktrees of one repository do not lock it


def test_the_config_command_checks_the_range_of_workers(home, monkeypatch, capsys):
    from vibetrack import cli, settings
    monkeypatch.delenv("VIBETRACK_WORKERS", raising=False)
    cli.cmd_config(type("A", (), {"key": "workers", "value": "6"})())
    out = capsys.readouterr().out
    assert "workers = 6" in out and "vibetrack install" in out
    for bad in ("0", "9", "x"):
        with pytest.raises(SystemExit) as stop:
            cli.cmd_config(type("A", (), {"key": "workers", "value": bad})())
        assert "from 1 to 8" in str(stop.value)
    assert settings.workers() == 6
    cli.cmd_config(type("A", (), {"key": "workers", "value": "default"})())
    assert settings.workers() == 4
