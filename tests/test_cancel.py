"""Stopping a run for the user: queued and running runs, from this process, the
CLI in another process and the dashboard, with a fake `claude` that sleeps."""

import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import logged_in

from vibetrack import db, runner, scheduler, store
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
SRC = str(Path(__file__).parent.parent / "src")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("FAKE_CLAUDE_CHILD", str(tmp_path / "child.pid"))
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    repo = home / "repo"
    repo.mkdir()
    # A plain folder, not a git repository: these tests are about stopping a
    # run, not about its worktree, so the project allows runs without git.
    connection.execute(
        "INSERT INTO projects (id, key, name, created_at, allow_no_git) VALUES (1, 'T', 'Test', 0, 1)")
    connection.execute("INSERT INTO repos (project_id, path) VALUES (1, ?)", (str(repo),))
    yield connection
    connection.close()


def once_task(conn, prompt="SLEEP"):
    return store.create_task(conn, 1, "work", prompt, timeout_sec=120)


def recurring_task(conn, prompt="SLEEP"):
    return store.create_task(conn, 1, "cron", prompt, schedule="every 1h", timeout_sec=120)


def row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def wait_until(check, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Running:
    """A run executed by a thread of this process, like the daemon does."""

    def __init__(self, conn, run_id, stopping=None):
        self.registry = runner.Registry()
        self.result = []
        self.thread = threading.Thread(
            target=lambda: self.result.append(runner.execute(run_id, stopping or threading.Event(), self.registry)))
        self.thread.start()
        self.conn, self.run_id = conn, run_id
        # claude is up, and the child it spawned too
        wait_until(lambda: row(conn, run_id)["pid"])
        prompt = conn.execute("SELECT t.prompt FROM tasks t JOIN runs r ON r.task_id = t.id WHERE r.id = ?",
                              (run_id,)).fetchone()[0]
        marker = Path(os.environ["FAKE_CLAUDE_CHILD"])
        self.child = int(wait_until(lambda: marker.exists() and marker.read_text() or None)) if "SPAWN" in prompt else None
        self.pid = row(conn, run_id)["pid"]

    def finish(self):
        self.thread.join(30)
        assert not self.thread.is_alive()
        return self.result[0]


def comments(conn, task_id):
    return [(c["author"], c["body"], c["run_id"]) for c in
            conn.execute("SELECT * FROM comments WHERE task_id = ? ORDER BY id", (task_id,))]


# ------------------------------------------------------------- a running run


def test_cancelling_a_running_run_kills_the_whole_group_and_ends_cancelled(conn):
    task_id = once_task(conn, "SPAWN SLEEP")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    assert alive(live.pid) and alive(live.child)

    started = time.monotonic()
    assert runner.cancel_run(conn, run_id, live.registry) == "cancelled"
    assert time.monotonic() - started < 10
    assert live.finish() == "cancelled"

    run = row(conn, run_id)
    assert run["status"] == "cancelled" and run["error"] == runner.STOPPED_NOTE
    assert run["finished_at"] is not None and run["cancel_requested"] == 1
    assert not alive(live.pid) and not alive(live.child)
    # nothing is retried or resumed; the task stays In progress for the person to decide
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    task = store.get_task(conn, task_id)
    assert task["status"] == "in_progress" and task["retry_at"] is None
    assert comments(conn, task_id) == [("VibeTrack", "Run stopped by the user", run_id)]


def test_a_cancelled_run_of_a_recurring_task_is_not_retried(conn):
    task_id = recurring_task(conn, "SPAWN SLEEP")
    run_id = db.queue_run(conn, task_id, "schedule")
    live = Running(conn, run_id)
    assert runner.cancel_run(conn, run_id, live.registry) == "cancelled"
    assert live.finish() == "cancelled"
    task = store.get_task(conn, task_id)
    assert task["retry_at"] is None and task["retry_attempt"] == 0
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_a_stop_from_another_process_reaches_the_daemons_run(conn, home):
    """What `vibetrack stop` does: no registry, only the database and the pid."""
    task_id = recurring_task(conn, "SPAWN SLEEP")
    run_id = db.queue_run(conn, task_id, "schedule")
    live = Running(conn, run_id)

    env = {**os.environ, "PYTHONPATH": SRC}
    done = subprocess.run([sys.executable, "-m", "vibetrack", "stop", str(run_id)],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert f"run {run_id} stopped" in done.stdout
    assert live.finish() == "cancelled"
    assert row(conn, run_id)["status"] == "cancelled"
    assert not alive(live.pid) and not alive(live.child)
    assert store.get_task(conn, task_id)["retry_at"] is None


def test_a_run_that_stays_up_after_its_final_message_ends_with_it(conn, monkeypatch):
    """`claude --print` waits for a background task after the agent's last
    message; nobody resumes the agent, so the run must not hang until the
    time limit kills it as a timeout."""
    monkeypatch.setattr(runner, "RESULT_GRACE", 0.5)
    task_id = once_task(conn, "SPAWN LINGER")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    started = time.monotonic()
    assert live.finish() == "ok"
    assert time.monotonic() - started < 15
    run = row(conn, run_id)
    assert run["status"] == "ok" and run["error"] is None and run["outcome"] == "done"
    assert not alive(live.pid) and not alive(live.child)


def test_a_run_that_ended_to_wait_for_its_background_task_is_continued_not_reviewed(conn, monkeypatch):
    """The agent wrote "I wait for the notification" with no RESULT line and
    `claude` stayed up for its background task: the work is not done, so the
    task stays In progress and the session goes on with a note."""
    monkeypatch.setattr(runner, "RESULT_GRACE", 0.5)
    task_id = once_task(conn, "SPAWN WAITS")
    store.set_status(conn, task_id, "in_progress")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    assert live.finish() == "interrupted"
    assert row(conn, run_id)["error"] == runner.WAITED
    assert store.get_task(conn, task_id)["status"] == "in_progress"
    nxt = conn.execute("SELECT * FROM runs WHERE task_id = ? AND id > ?", (task_id, run_id)).fetchone()
    assert nxt["status"] == "queued" and nxt["resume_session"] and "RESULT line" in nxt["message"]


def test_the_cli_stops_a_task_by_its_key(conn):
    task_id = once_task(conn, "SLEEP")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    env = {**os.environ, "PYTHONPATH": SRC}
    done = subprocess.run([sys.executable, "-m", "vibetrack", "stop", f"t-{task_id}"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert live.finish() == "cancelled"
    assert not alive(live.pid)


def test_a_stop_while_the_daemon_shuts_down_is_still_cancelled(conn):
    task_id = once_task(conn, "SLEEP")
    run_id = store.run_now(conn, task_id)
    stopping = threading.Event()
    live = Running(conn, run_id, stopping)
    stopping.set()
    runner.cancel_run(conn, run_id, live.registry)
    assert live.finish() == "cancelled"
    # an interrupted run would have been continued by a new one
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_a_stop_asked_before_the_process_exists_is_honoured(conn):
    """The flag is set between the run being claimed and claude being started."""
    task_id = once_task(conn, "SLEEP")
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET cancel_requested = 1 WHERE id = ?", (run_id,))
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "cancelled"
    assert row(conn, run_id)["status"] == "cancelled"
    assert not Path(os.environ["FAKE_CLAUDE_CHILD"]).exists()  # claude never ran


def test_a_finished_run_that_was_stopped_late_keeps_its_result(conn):
    task_id = once_task(conn, "quick")
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running', started_at = 1 WHERE id = ?", (run_id,))
    conn.execute("UPDATE runs SET cancel_requested = 1 WHERE id = ?", (run_id,))
    assert runner.finish(conn, row(conn, run_id), store.get_task(conn, task_id), "ok", summary="done") == "ok"
    assert row(conn, run_id)["summary"] == "done"


# ------------------------------------------------------------- a queued run


def test_cancelling_a_queued_run_means_it_never_starts(conn):
    task_id = once_task(conn, "SPAWN SLEEP")
    run_id = store.run_now(conn, task_id)
    assert runner.cancel_run(conn, run_id) == "cancelled"

    run = row(conn, run_id)
    assert run["status"] == "cancelled" and run["started_at"] is None and run["pid"] is None
    assert run["finished_at"] is not None
    # the scheduler's worker finds nothing to do
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "skipped"
    assert row(conn, run_id)["status"] == "cancelled"
    assert not Path(os.environ["FAKE_CLAUDE_CHILD"]).exists()
    assert not store.has_active_run(conn, task_id)
    assert comments(conn, task_id) == [("VibeTrack", "Run stopped by the user", run_id)]
    # the task can be run again
    assert store.run_now(conn, task_id) != run_id


# --------------------------------------------------------- nothing to stop


def test_a_finished_run_cannot_be_stopped(conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'ok', finished_at = 5, summary = 'done' WHERE id = ?", (run_id,))
    before = tuple(row(conn, run_id))
    with pytest.raises(store.Invalid, match=f"run {run_id} already ended \\(ok\\)"):
        runner.cancel_run(conn, run_id)
    assert tuple(row(conn, run_id)) == before
    assert comments(conn, task_id) == []


def test_an_unknown_run_is_not_found(conn):
    with pytest.raises(store.NotFound, match="no run 99"):
        runner.cancel_run(conn, 99)


def test_the_cli_says_why_a_run_cannot_be_stopped(conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'failed', finished_at = 5 WHERE id = ?", (run_id,))
    env = {**os.environ, "PYTHONPATH": SRC}

    def stop(target):
        return subprocess.run([sys.executable, "-m", "vibetrack", "stop", target],
                              env=env, capture_output=True, text=True, timeout=60)

    done = stop(str(run_id))
    assert done.returncode != 0 and f"run {run_id} already ended (failed)" in done.stderr
    done = stop(f"T-{task_id}")
    assert done.returncode != 0 and "no queued or running run" in done.stderr
    assert "no task T-99" in stop("T-99").stderr
    assert "no run 99" in stop("99").stderr
    assert "neither a run id" in stop("banana").stderr
    assert row(conn, run_id)["status"] == "failed"


# ---------------------------------------------- processes that are not ours


def test_a_pid_reused_by_another_program_is_not_killed(conn):
    """The run says `running` with a pid that now belongs to something else."""
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        conn.execute("UPDATE runs SET status = 'running', started_at = 1, pid = ? WHERE id = ?",
                     (stranger.pid, run_id))
        assert runner.process_is_ours(stranger.pid) is False
        assert runner.cancel_run(conn, run_id, wait=0.2) == "cancelled"
        assert stranger.poll() is None  # still running
        assert row(conn, run_id)["status"] == "cancelled"
    finally:
        stranger.kill()
        stranger.wait()


def test_a_run_nobody_owns_any_more_is_closed_by_the_stop(conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    gone = subprocess.Popen(["true"])
    gone.wait()
    conn.execute("UPDATE runs SET status = 'running', started_at = 1, pid = ? WHERE id = ?", (gone.pid, run_id))
    assert runner.cancel_run(conn, run_id, wait=0.2) == "cancelled"
    assert row(conn, run_id)["status"] == "cancelled"


def test_a_running_run_without_a_pid_is_marked_and_left_to_its_owner(conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running', started_at = 1 WHERE id = ?", (run_id,))
    assert runner.cancel_run(conn, run_id, wait=0.2) == "stopping"
    assert row(conn, run_id)["cancel_requested"] == 1 and row(conn, run_id)["status"] == "running"


def test_a_stopped_run_found_by_the_next_daemon_is_cancelled_not_interrupted(conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running', started_at = 1, cancel_requested = 1 WHERE id = ?", (run_id,))
    assert scheduler.recover(conn) == 1
    assert row(conn, run_id)["status"] == "cancelled"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1  # no continuation queued


# ----------------------------------------------------------------- dashboard


@pytest.fixture
def app(home):
    return create_app(PORT)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


def test_stop_needs_the_token_and_a_same_site_post(app, client, conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    url = f"/runs/{run_id}/cancel"
    assert client.post(url, follow_redirects=False).status_code == 403  # no token
    assert client.post(url, data={"_token": "wrong"}, follow_redirects=False).status_code == 403
    bare = TestClient(app, base_url=BASE, cookies=dict(client.cookies))  # no Origin: a cross-site form
    assert bare.post(url, data={"_token": app.state.token}, follow_redirects=False).status_code == 403
    assert bare.post(url, data={"_token": app.state.token}, headers={"Origin": "https://evil.example"},
                     follow_redirects=False).status_code == 403
    assert row(conn, run_id)["status"] == "queued"
    assert client.get(url).status_code == 405  # never by a link


def test_stop_cancels_a_queued_run_from_the_run_page(app, client, conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    response = client.post(f"/runs/{run_id}/cancel", data={"_token": app.state.token, "ctx": "run",
                           "next": f"/runs/{run_id}"}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and response.headers["HX-Redirect"] == f"/runs/{run_id}"
    assert row(conn, run_id)["status"] == "cancelled"
    page = client.get(f"/runs/{run_id}").text
    assert "Stopped by you" in page and "stopped" in page and f"/runs/{run_id}/cancel" not in page


def test_stop_without_javascript_redirects_back(app, client, conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    response = client.post(f"/runs/{run_id}/cancel", data={"_token": app.state.token}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == f"/runs/{run_id}"
    assert row(conn, run_id)["status"] == "cancelled"


def test_stop_in_the_run_box_stops_a_running_run_of_the_daemon(home, conn):
    task_id = once_task(conn, "SPAWN SLEEP")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    app = create_app(PORT, live.registry)  # the dashboard of the daemon process
    client = logged_in(app, BASE)
    response = client.post(f"/runs/{run_id}/cancel", data={"_token": app.state.token, "ctx": "runbox",
                           "next": f"/tasks/{task_id}"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'id="runbox"' in response.text and "stopped" in response.text
    assert f"/runs/{run_id}/cancel" not in response.text  # no Stop button for a run that ended
    assert live.finish() == "cancelled"
    assert not alive(live.pid) and not alive(live.child)


def test_stopping_a_finished_run_in_the_dashboard_explains_itself(app, client, conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'ok', finished_at = 5 WHERE id = ?", (run_id,))
    response = client.post(f"/runs/{run_id}/cancel", data={"_token": app.state.token},
                           headers={"HX-Request": "true"})
    assert response.status_code == 422 and "already ended (ok)" in response.text
    assert response.headers["HX-Retarget"] == "#flash"
    assert client.post("/runs/999/cancel", data={"_token": app.state.token}).status_code == 404
    assert row(conn, run_id)["status"] == "ok"


def test_the_stop_button_shows_only_for_an_active_run(app, client, conn):
    task_id = once_task(conn)
    run_id = store.run_now(conn, task_id)
    button = f'hx-post="/runs/{run_id}/cancel"'
    for status in ("queued", "running"):
        conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))
        assert button in client.get(f"/runs/{run_id}").text, status
        assert button in client.get(f"/partials/runs/{run_id}/head").text, status
        assert button in client.get(f"/partials/tasks/{task_id}/runbox").text, status
        assert button in client.get(f"/tasks/{task_id}").text, status
    page = client.get(f"/runs/{run_id}").text
    assert "hx-confirm=" in page and "killed" in page  # asks before it kills
    for status in ("ok", "failed", "timeout", "interrupted", "cancelled"):
        conn.execute("UPDATE runs SET status = ?, finished_at = 5 WHERE id = ?", (status, run_id))
        assert button not in client.get(f"/runs/{run_id}").text, status
        assert button not in client.get(f"/partials/runs/{run_id}/head").text, status
        assert button not in client.get(f"/partials/tasks/{task_id}/runbox").text, status


# ----------------------------------------------------------------- the daemon


def test_the_daemons_web_server_gets_its_registry(monkeypatch):
    from vibetrack.web import server

    seen = {}
    monkeypatch.setattr("vibetrack.web.app.create_app", lambda port, registry=None: seen.update(registry=registry))
    monkeypatch.setattr("uvicorn.Server", lambda config: type("S", (), {"run": lambda self, sockets: None})())
    server.serve(None, PORT, "the-registry")
    assert seen["registry"] == "the-registry"


# ----------------------------------------------------------------- migration


def test_the_upgrade_keeps_runs_and_what_points_at_them(tmp_path):
    path = tmp_path / "old" / "vibetrack.db"
    path.parent.mkdir()
    before = next(i for i, m in enumerate(db.MIGRATIONS) if isinstance(m, db.Rebuild) and "cancel_requested" in m)
    old = sqlite3.connect(path, isolation_level=None)
    for script in db.MIGRATIONS[:before]:
        for statement in db.split_statements(script):
            old.execute(statement)
    old.execute(f"PRAGMA user_version = {before}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                "VALUES (1, 'once', 't', 'p', 1, 1)")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at, finished_at, summary, message) "
                "VALUES (1, 'manual', 'ok', 1, 2, 'fine', 'hi')")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at, pid) VALUES (1, 'manual', 'running', 3, 77)")
    old.execute("INSERT INTO comments (task_id, run_id, sent_run_id, author, body, created_at) "
                "VALUES (1, 1, 1, 'you', 'note', 1)")
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert db.foreign_key_problems(conn) == set()
    runs = conn.execute("SELECT id, status, summary, message, pid, cancel_requested FROM runs ORDER BY id").fetchall()
    assert [tuple(r) for r in runs] == [(1, "ok", "fine", "hi", None, 0), (2, "running", None, None, 77, 0)]
    comment = conn.execute("SELECT run_id, sent_run_id FROM comments").fetchone()
    assert tuple(comment) == (1, 1)
    # the new status is allowed, and the one-active-run guarantee survived the rebuild
    conn.execute("UPDATE runs SET status = 'cancelled' WHERE id = 2")
    assert db.queue_run(conn, 1, "manual") is not None
    assert db.queue_run(conn, 1, "manual") is None
    indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'runs'")}
    assert {"runs_one_active", "runs_by_task", "runs_by_queued", "runs_by_finished"} <= indexes
    conn.close()


def test_a_run_killed_from_outside_without_a_stop_request_is_failed(conn):
    """`claude` is started in its own session, so its pid is its group's id."""
    task_id = once_task(conn, "SPAWN SLEEP")
    run_id = store.run_now(conn, task_id)
    live = Running(conn, run_id)
    assert os.getpgid(live.pid) == live.pid and os.getpgid(live.child) == live.pid
    assert runner.process_is_ours(live.pid, row(conn, run_id)["session_id"])
    os.killpg(live.pid, signal.SIGKILL)
    assert live.finish() == "failed"  # killed from outside, not by a stop request
