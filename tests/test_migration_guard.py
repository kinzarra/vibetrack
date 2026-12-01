# ruff: noqa: F811  (fixtures of test_mergequeue are imported)
"""A migration that does not apply to the live database must not reach main
(the merge queue tries it on a copy), and must not put the daemon in a restart
loop (it stays up, says why, and the dashboard is read-only).

The "live" database is the temporary VIBETRACK_HOME of the test. The merge
tests run the merged package with this interpreter instead of `uv run`."""

import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import logged_in
from fastapi.testclient import TestClient
from test_mergequeue import BASE, commit_all, drain, env, git, item, project, repo, work  # noqa: F401
from test_mergequeue import conn as conn  # noqa: F401

from vibetrack import cli, db, mergequeue, paths, scheduler, session, store
from vibetrack.web import dashboard
from vibetrack.web.app import create_app

SRC = Path(__file__).parent.parent / "src"
TITLE = "ALTER TABLE tasks ADD COLUMN title TEXT"  # `tasks` has `title` already: fails on a database with data too


@pytest.fixture
def broken(monkeypatch):
    """The code has one more migration, and it fails on this database."""
    original = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", [*original, TITLE])
    return original


def user_version(path) -> int:
    with sqlite3.connect(path) as raw:
        return raw.execute("PRAGMA user_version").fetchone()[0]


# ------------------------------------------------------------ the helpers


def test_add_column_if_missing_adds_once_and_checks_the_names(tmp_path):
    raw = sqlite3.connect(tmp_path / "x.db")
    raw.execute("CREATE TABLE t (id INTEGER)")
    assert db.add_column_if_missing(raw, "t", "note", "TEXT DEFAULT ''") is True
    assert db.add_column_if_missing(raw, "t", "NOTE", "TEXT") is False
    assert [r[1] for r in raw.execute("PRAGMA table_info(t)")] == ["id", "note"]
    with pytest.raises(ValueError):
        db.add_column_if_missing(raw, "t; DROP TABLE t", "x", "TEXT")


def test_a_migration_may_be_a_function_and_runs_twice_without_harm(tmp_path, monkeypatch):
    def more(conn):
        db.add_column_if_missing(conn, "tasks", "extra", "TEXT")

    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS, more])
    path = tmp_path / "f.db"
    conn = db.connect(path)
    assert db.user_version(conn) == len(db.MIGRATIONS)
    assert "extra" in {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    assert db.stored_hashes(conn)[str(len(db.MIGRATIONS))] == db.migration_hash(len(db.MIGRATIONS))
    conn.execute("PRAGMA user_version = %d" % (len(db.MIGRATIONS) - 1))
    conn.close()
    db.connect(path).close()  # the column is there already: the migration still applies


def test_a_failing_migration_names_its_number_and_leaves_the_database_alone(tmp_path, monkeypatch):
    path = tmp_path / "live.db"
    db.connect(path).close()
    known = len(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS, TITLE])
    with pytest.raises(db.MigrationError, match=f"migration {known + 1} fails: duplicate column name: title") as caught:
        db.connect(path)
    assert caught.value.number == known + 1
    assert user_version(path) == known
    conn = db.connect(path, tolerate=True)  # the daemon, the dashboard and status stay up
    assert conn.migration_error is not None and "duplicate column name" in conn.read_only_reason
    with pytest.raises(db.SchemaError, match="migration .* fails"):
        conn.execute("UPDATE meta SET value = 'x' WHERE key = 'nothing'")
    conn.close()


def test_the_objects_a_migration_creates_are_found_in_a_database_that_has_them(tmp_path, monkeypatch):
    sql = ("CREATE TABLE fresh (id INTEGER); CREATE TABLE IF NOT EXISTS safe (id INTEGER); "
           "CREATE UNIQUE INDEX tasks_fresh ON tasks (uid); ALTER TABLE tasks ADD COLUMN title TEXT")
    assert db.created_objects(sql) == [("table", "fresh"), ("index", "tasks_fresh"), ("column", "tasks.title")]
    conn = db.connect(tmp_path / "e.db")
    conn.execute("CREATE TABLE fresh (id INTEGER)")
    conn.execute("PRAGMA user_version = %d" % (len(db.MIGRATIONS) - 1))
    last = len(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS[:-1], sql])
    assert db.pending_conflicts(conn) == [{"migration": last, "kind": "table", "name": "fresh"},
                                          {"migration": last, "kind": "column", "name": "tasks.title"}]
    conn.close()


# ------------------------------------------------------------ the daemon


def start(daemon):
    try:
        return daemon.start()
    finally:
        daemon.lock_file.close()


def test_a_daemon_with_a_failing_migration_stays_up_and_says_why(conn, broken, capsys, monkeypatch, fake_launchd):
    conn.close()
    version = user_version(paths.db_path())
    daemon = scheduler.Daemon(tick_sec=1)
    assert start(daemon) == 0  # it does not exit: launchd would start it again, and again
    out = capsys.readouterr().out
    assert f"ERROR: migration {version + 1} fails: duplicate column name: title" in out
    assert "scheduler is not started" in out and "daemon started" not in out
    assert daemon.blocked is not None and user_version(paths.db_path()) == version

    read = db.connect(tolerate=True)
    try:
        assert db.schema_failure(read).startswith(f"migration {version + 1} fails")
        assert db.get_meta(read, "daemon_pid") is None  # the daemon did not register as running
    finally:
        read.close()
    cli.main(["status"])
    assert f"schema:    migration {version + 1} fails: duplicate column name: title" in capsys.readouterr().out

    ticks = []
    monkeypatch.setattr(daemon, "tick", lambda c: ticks.append(1))
    loop = threading.Thread(target=daemon.loop)
    loop.start()
    time.sleep(0.3)
    assert loop.is_alive() and not ticks  # waiting, not scheduling
    daemon.stopping.set()
    loop.join(5)
    assert not loop.is_alive()


def test_the_blocked_daemon_ends_once_when_the_migration_applies_after_all(conn, broken, monkeypatch):
    conn.close()
    monkeypatch.setattr(scheduler, "BLOCKED_RETRY_SEC", 0.05)
    daemon = scheduler.Daemon(tick_sec=1)
    stops = []
    daemon.stop_hook = lambda: stops.append(1) or daemon.stopping.set()
    start(daemon)
    loop = threading.Thread(target=daemon.loop)
    loop.start()
    time.sleep(0.2)
    assert not stops  # still failing
    monkeypatch.setattr(db, "MIGRATIONS", broken)  # repaired
    loop.join(5)
    assert stops == [1] and not loop.is_alive()


def test_a_healthy_daemon_clears_an_old_error(conn, broken, monkeypatch):
    conn.close()
    start(scheduler.Daemon())
    monkeypatch.setattr(db, "MIGRATIONS", broken)
    again = scheduler.Daemon()
    assert start(again) == 0 and again.blocked is None
    read = db.connect()
    assert db.schema_failure(read) is None and db.get_meta(read, db.SCHEMA_ERROR_KEY) is None
    read.close()


def test_the_dashboard_is_read_only_with_a_banner_on_home(conn, monkeypatch):
    app = create_app(7878)
    client = logged_in(app, BASE)  # a browser that is logged in already
    conn.execute("UPDATE sessions SET last_seen_at = last_seen_at - 3600")  # its session is due for a touch
    original = list(db.MIGRATIONS)
    conn.close()
    monkeypatch.setattr(db, "MIGRATIONS", [*original, TITLE])
    start(scheduler.Daemon())
    home = client.get("/")
    assert home.status_code == 200
    assert "Database migration fails" in home.text and "duplicate column name: title" in home.text
    assert client.get("/projects").status_code == 200  # reading still works
    read = db.connect(tolerate=True)
    (notice,) = dashboard.schema_notice(read)
    assert notice["kind"] == "schema" and "read-only" in notice["reason"]
    saved = client.post("/projects", data={"_token": "x", "name": "N", "key": "NN"})
    assert saved.status_code < 500 or saved.status_code == 503
    assert read.execute("SELECT count(*) FROM projects WHERE key = 'NN'").fetchone()[0] == 0
    read.close()
    # a new login needs a session row: it says why it cannot, instead of a server error
    fresh = TestClient(app, base_url=BASE, headers={"Origin": BASE})
    refused = fresh.get(f"/login?t={session.secret()}", follow_redirects=False)
    assert refused.status_code == 503 and "migration" in refused.text and "fails" in refused.text


def test_other_commands_say_the_migration_fails_instead_of_a_traceback(conn, broken):
    conn.close()
    with pytest.raises(SystemExit) as caught:
        cli.main(["runs"])
    assert "migration" in str(caught.value) and "fails" in str(caught.value)


# ------------------------------------------------------------ the merge queue


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(mergequeue, "MIGRATION_PYTHON", (sys.executable,))


@pytest.fixture
def code_repo(repo):
    """The repository holds the package, as the VibeTrack repository does."""
    (repo / "src" / "vibetrack").mkdir(parents=True)
    for name in ("__init__.py", "db.py", "paths.py"):  # all that `db.connect` imports
        shutil.copy(SRC / "vibetrack" / name, repo / "src" / "vibetrack" / name)
    commit_all(repo, "the package")
    return repo


def with_migration(repo, tail: str) -> str:
    return (repo / "src" / "vibetrack" / "db.py").read_text() + "\n" + tail


FAILING = f'MIGRATIONS.append("{TITLE}")\n'
IDEMPOTENT = ('def _title(conn):\n    add_column_if_missing(conn, "tasks", "title", "TEXT")\n\n\n'
              'MIGRATIONS.append(_title)\n')
DB = "src/vibetrack/db.py"


def live_state(conn):
    return (conn.execute("PRAGMA user_version").fetchone()[0],
            [r[1] for r in conn.execute("PRAGMA table_info(tasks)")])


def test_a_migration_that_fails_on_a_copy_of_the_live_database_is_not_merged(conn, project, code_repo, live):
    task, run = work(conn, project, "A migration", {DB: with_migration(code_repo, FAILING)})
    before = live_state(conn)
    head = git(code_repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    number = before[0] + 1
    assert row["status"] == "failed" and row["problem"] == "migration"
    assert row["reason"].startswith(f"migration {number} does not apply to your database: duplicate column name: title")
    assert "column `tasks.title`" in row["reason"] and "idempotent" in row["reason"]
    assert git(code_repo, "rev-parse", "HEAD") == head and git(code_repo, "status", "--porcelain") == ""
    assert live_state(conn) == before  # the live database was only read
    # the task goes back to the agent with the error
    (back,) = conn.execute("SELECT * FROM runs WHERE task_id = ? AND purpose = 'merge_return'", (task,)).fetchall()
    assert "duplicate column name: title" in back["message"] and f"migration {number}" in back["message"]
    assert "already has" in back["message"] and "`tasks.title`" in back["message"] and "add_column_if_missing" in back["message"]
    assert store.get_task(conn, task)["status"] == "in_progress"
    assert not Path(paths.worktrees_dir() / f"merge-SITE-{task}").exists()


def test_the_same_migration_written_idempotently_goes_through(conn, project, code_repo, live):
    task, _ = work(conn, project, "A migration", {DB: with_migration(code_repo, IDEMPOTENT)})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged"
    assert "MIGRATIONS.append(_title)" in (code_repo / DB).read_text()


def test_a_migration_that_fails_without_any_leftovers_is_still_reported_without_a_guess(conn, project, code_repo, live):
    bad = 'MIGRATIONS.append("CREATE TABLE nothing_there (")\n'
    task, _ = work(conn, project, "Bad SQL", {DB: with_migration(code_repo, bad)})
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and "does not apply to your database" in row["reason"]
    assert "already has" not in row["reason"]
    (back,) = conn.execute("SELECT message FROM runs WHERE task_id = ? AND purpose = 'merge_return'", (task,)).fetchall()
    assert "idempotent" in back["message"]


def test_a_branch_that_leaves_the_migrations_alone_is_not_tried_on_a_copy(conn, project, code_repo, monkeypatch):
    monkeypatch.setattr(mergequeue, "MIGRATION_PYTHON", ("false",))  # would fail the item if it ran
    task, _ = work(conn, project, "Other file", {"other.py": "changed\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged"


def test_a_check_that_cannot_run_fails_the_item_but_does_not_wake_the_agent(conn, project, code_repo, monkeypatch):
    monkeypatch.setattr(mergequeue, "MIGRATION_PYTHON", ("false",))
    task, _ = work(conn, project, "A migration", {DB: with_migration(code_repo, IDEMPOTENT)})
    head = git(code_repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and row["problem"] == "migration" and "could not be checked" in row["reason"]
    assert git(code_repo, "rev-parse", "HEAD") == head
    assert not conn.execute("SELECT 1 FROM runs WHERE task_id = ? AND purpose = 'merge_return'", (task,)).fetchone()


def test_the_check_runs_after_the_projects_check_and_before_main_moves(conn, project, code_repo, live, monkeypatch):
    store.set_project_merge(conn, project, "echo project check ran", "0")
    order = []
    original = mergequeue.run_check

    def spy(command, *args, **kwargs):
        order.append("migrations" if "VIBETRACK_MIGRATION_RESULT" in command else "check")
        return original(command, *args, **kwargs)

    monkeypatch.setattr(mergequeue, "run_check", spy)
    task, _ = work(conn, project, "A migration", {DB: with_migration(code_repo, IDEMPOTENT)})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert order == ["check", "migrations"] and item(conn, task)["status"] == "merged"
