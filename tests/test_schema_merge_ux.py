"""The daemon restarts when newer code upgraded the database; a task on its
way into main says what the merge queue does with it; overlapping items wait."""

import pytest

from vibetrack import db, mergequeue, runchanges, scheduler, store
from vibetrack.web.app import create_app


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def project(conn, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def test_a_newer_schema_stops_the_daemon_so_launchd_restarts_it_on_new_code(conn):
    daemon = scheduler.Daemon()
    stopped = []
    daemon.stop_hook = lambda: stopped.append(True)
    assert daemon.newer_schema(conn) is False
    conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    daemon.tick(conn)  # nothing else runs on this tick
    assert stopped == [True] and "newer than this code" in daemon.stop_reason
    daemon.tick(conn)
    assert stopped == [True]  # asked once


def test_the_dashboard_says_it_is_updating_instead_of_a_server_error(conn):
    from conftest import logged_in
    app = create_app(7878)

    @app.get("/boom")
    def boom():
        raise db.SchemaError("This code is older than the VibeTrack database (it knows 1 migrations, ...)")

    response = logged_in(app, "http://127.0.0.1:7878").get("/boom")
    assert response.status_code == 503 and "VibeTrack is updating" in response.text
    assert 'http-equiv="refresh"' in response.text and response.headers["retry-after"] == "5"


def queue_row(conn, task_id, **fields):
    run_id = db.queue_run(conn, task_id, "manual")
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = ?", (run_id,))
    item_id = mergequeue._insert(conn, task_id, run_id, "manual")
    if fields:
        mergequeue._set(conn, item_id, **fields)
    return mergequeue.get_item(conn, item_id)


def test_the_description_names_the_step_and_the_attempt(conn, project):
    t = store.create_task(conn, project, "Work", "p")
    item = queue_row(conn, t, status="resolving", step="conflict", rounds=2)
    assert mergequeue.describe(conn, item) == (
        f"Merging: the agent settles a conflict with main (attempt 2 of {mergequeue.MAX_ROUNDS})")
    item = queue_row(conn, store.create_task(conn, project, "Other", "p"), status="resolving", step="check", fixes=1)
    assert "fixes the failed checks (attempt 1 of" in mergequeue.describe(conn, item)


def test_an_item_waits_while_another_one_with_the_same_files_is_being_merged(conn, project, monkeypatch):
    first = store.create_task(conn, project, "First", "p")
    second = store.create_task(conn, project, "Second", "p")
    busy = queue_row(conn, first, status="resolving", step="conflict", rounds=1)
    waiting = queue_row(conn, second)
    monkeypatch.setattr(runchanges, "overlaps", lambda c: {
        second: [{"ref": "SITE-1", "task_id": first, "files": ["db.py"]}],
        first: [{"ref": "SITE-2", "task_id": second, "files": ["db.py"]}]})
    monkeypatch.setattr(mergequeue, "repo_path", lambda c, task_id: None)
    assert mergequeue.next_item(conn) is None
    assert "waiting for SITE-1, which changes the same files" in mergequeue.get_item(conn, waiting["id"])["reason"]
    mergequeue._set(conn, busy["id"], status="merged")
    assert mergequeue.next_item(conn)["id"] == waiting["id"]
