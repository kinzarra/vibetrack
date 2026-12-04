"""Processes an agent left running are traced back to their task and can be stopped."""

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from conftest import logged_in

from vibetrack import db, leftovers, store
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
SESSION = str(uuid.uuid4())  # per test process: the tests run in parallel and scan every process


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def ended_run(conn, session: str = SESSION) -> int:
    repo = Path(os.environ["VIBETRACK_HOME"]).parent / "repo"
    repo.mkdir(exist_ok=True)
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Stand", "start the server", status="backlog")
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, session_id) VALUES (?, 'ok', 'manual', ?, ?)",
                 (task, db.now(), session))
    conn.commit()
    return task


def server(session: str = SESSION):
    """A stand-in for a server an agent started: it carries the run's environment."""
    env = {**os.environ, "VIBETRACK_AGENT_RUN": "1", "CLAUDE_CODE_SESSION_ID": session}
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], env=env)


def wait_for(check, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return False


def test_a_process_left_by_a_run_is_found_shown_and_stopped(conn):
    task = ended_run(conn)
    assert leftovers.for_task(conn, task, fresh=True) == []
    mine, other = server(), server(str(uuid.uuid4()))  # another task's: never touched
    try:
        assert wait_for(lambda: [p["pid"] for p in leftovers.for_task(conn, task, fresh=True)] == [mine.pid])
        found = leftovers.for_task(conn, task, fresh=True)[0]
        assert "time.sleep(120)" in found["command"] and "CLAUDE_CODE_SESSION_ID" not in found["command"]
        app = create_app()
        client = logged_in(app, BASE)
        page = client.get(f"/tasks/{task}").text
        assert "Still running from this task" in page and f'action="/tasks/{task}/stop-left-running"' in page
        done = client.post(f"/tasks/{task}/stop-left-running", data={"_token": app.state.token}, follow_redirects=False)
        assert done.status_code == 303
        assert mine.wait(timeout=10) is not None and other.poll() is None
        assert leftovers.for_task(conn, task, fresh=True) == []
        assert "Still running from this task" not in client.get(f"/tasks/{task}").text
    finally:
        for process in (mine, other):
            process.kill()
            process.wait()


def test_a_run_that_is_still_going_owns_its_processes(conn, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "SESSION", str(uuid.uuid4()))
    task = ended_run(conn, SESSION)
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, session_id) VALUES (?, 'running', 'manual', ?, ?)",
                 (task, db.now(), SESSION))
    conn.commit()
    mine = server(SESSION)
    try:
        time.sleep(0.5)
        assert leftovers.for_task(conn, task, fresh=True) == [] and leftovers.stop(conn, task) == 0
        assert mine.poll() is None
    finally:
        mine.kill()
        mine.wait()
