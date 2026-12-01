"""Nothing left running, nothing indexed, the database kept compact."""

import os

import pytest

from vibetrack import db, housekeeping, paths, scheduler
from vibetrack.web import app as web


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def test_a_daemon_whose_starter_is_gone_stops(conn, monkeypatch):
    daemon = scheduler.Daemon()
    stopped = []
    daemon.stop_hook = lambda: stopped.append(True)
    monkeypatch.setenv("VIBETRACK_PARENT_PID", str(os.getppid()))
    assert daemon.orphaned() is False  # its starter is alive
    monkeypatch.setenv("VIBETRACK_PARENT_PID", "1")  # the starter died: the parent is now launchd
    if os.getppid() == 1:
        pytest.skip("this test runs directly under launchd")
    daemon.tick(conn)
    assert stopped == [True] and "is gone" in daemon.stop_reason
    monkeypatch.delenv("VIBETRACK_PARENT_PID")
    assert scheduler.Daemon().orphaned() is False  # the real daemon never checks


def test_worktrees_live_where_spotlight_does_not_look(conn):
    assert paths.worktrees_dir().name.endswith(".noindex")


def test_the_database_is_compacted_weekly_when_much_of_it_is_free(conn):
    conn.execute("CREATE TABLE filler (x BLOB)")
    conn.executemany("INSERT INTO filler VALUES (?)", [(b"x" * 4000,) for _ in range(300)])
    conn.execute("DROP TABLE filler")
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 100
    assert housekeeping.vacuum_if_worth_it(conn, now=10**9) is True
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert housekeeping.vacuum_if_worth_it(conn, now=10**9 + 3600) is False  # not twice a week


def test_asset_urls_change_with_the_file_not_by_hand():
    url = web.asset("app.css")
    assert url.startswith("/static/app.css?v=") and len(url.rsplit("=", 1)[1]) == 10
    assert web.asset("app.css") == url


def test_a_login_link_works_once_and_expires(conn):
    from vibetrack import session
    token = session.new_link_token(conn, now=1000)
    assert session.use_link_token(conn, token, now=1001) is True
    assert session.use_link_token(conn, token, now=1002) is False  # used
    late = session.new_link_token(conn, now=1000)
    assert session.use_link_token(conn, late, now=1000 + session.LINK_TTL + 1) is False  # too old
    assert session.secret() not in session.login_url(7878, conn)


def test_the_database_is_copied_before_a_migration_and_daily(conn, tmp_path):
    from vibetrack import paths
    assert housekeeping.daily_backup(conn, now=10**9) is True
    assert housekeeping.daily_backup(conn, now=10**9 + 60) is False  # once a day
    copies = list(db.backups_dir(paths.db_path()).glob("vibetrack-daily-*.db"))
    assert len(copies) == 1 and oct(copies[0].stat().st_mode & 0o777) == "0o600"
    for n in range(10):
        db.backup(conn, paths.db_path(), f"t{n}")
    assert len(list(db.backups_dir(paths.db_path()).glob("vibetrack-*.db"))) == db.BACKUPS_KEEP


def test_tick_queries_use_indexes(conn):
    db.ensure_indexes(conn)
    plan = " ".join(r[-1] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM tasks WHERE kind = 'once' AND status = 'todo' LIMIT 1"))
    assert "USING" in plan and "SCAN tasks" not in plan


def test_an_unsigned_release_tag_is_refused_once_release_keys_are_listed(tmp_path, monkeypatch):
    import subprocess
    from vibetrack import updates
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
                 ["tag", "v1.0.0"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    signers = tmp_path / "release_signers"
    signers.write_text("# no key yet\n")
    monkeypatch.setattr(updates, "SIGNERS_FILE", signers)
    assert updates.signature_problem(repo, "v1.0.0") is None  # no key listed: no check
    signers.write_text("dev@example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n")
    assert "not signed" in updates.signature_problem(repo, "v1.0.0")
