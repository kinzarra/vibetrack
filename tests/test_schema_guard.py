"""Code that is not the daemon's must not change the live database: only the
code the daemon is installed from migrates it, older code never writes, a
migration that differs from the one applied is reported, and an agent's run
cannot write to the live home (except through the MCP server)."""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from conftest import LIVE_HOME, LiveHomeTouched
from vibetrack import cli, db, paths, runner, scheduler, store
from vibetrack.web import dashboard

SRC = Path(__file__).parent.parent / "src"
EXTRA = "CREATE TABLE from_a_worktree (id INTEGER PRIMARY KEY);"


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    return str(folder)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "live"))
    monkeypatch.setattr(db, "_agent_writes", False)
    return tmp_path / "live"


def in_python(code: str, package_root: Path, home: Path, **env) -> subprocess.CompletedProcess:
    """Run `code` with the `vibetrack` package found in `package_root`."""
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
        env={**os.environ, "VIBETRACK_HOME": str(home), "PYTHONPATH": str(package_root), **env},
    )


@pytest.fixture
def newer_copy(tmp_path):
    """A second copy of the package (a worktree of an agent) with one more migration."""
    root = tmp_path / "copy"
    shutil.copytree(SRC / "vibetrack", root / "vibetrack", ignore=shutil.ignore_patterns("__pycache__"))
    with open(root / "vibetrack" / "db.py", "a", encoding="utf-8") as handle:
        handle.write(f"\nMIGRATIONS.append({EXTRA!r})\n")
    return root


def table_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as raw:
        return {row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def version_of(path: Path) -> int:
    with sqlite3.connect(path) as raw:
        return raw.execute("PRAGMA user_version").fetchone()[0]


# ------------------------------------------------- newer code, other code


def test_a_copy_of_the_code_with_an_extra_migration_leaves_the_live_database_alone(home, newer_copy):
    # the daemon's code makes and owns the database
    made = in_python("from vibetrack import db; db.connect(adopt=True).close()", SRC, home)
    assert made.returncode == 0, made.stderr
    live = home / "vibetrack.db"
    before = version_of(live)
    assert before == len(db.MIGRATIONS)

    # the same call from the other copy (an agent's worktree) is refused, with advice
    other = in_python("from vibetrack import db; db.connect().close()", newer_copy, home)
    assert other.returncode != 0
    assert "newer than the VibeTrack database" in other.stderr
    assert "VIBETRACK_HOME" in other.stderr and "temporary folder" in other.stderr
    assert version_of(live) == before and "from_a_worktree" not in table_names(live)

    # and so is the CLI (what the agent actually ran)
    status = in_python("from vibetrack import cli; cli.main(['status'])", newer_copy, home)
    assert status.returncode != 0 and "newer than the VibeTrack database" in status.stderr
    assert version_of(live) == before


def test_the_same_copy_works_in_a_temporary_home_and_in_a_new_database(tmp_path, newer_copy):
    made = in_python("from vibetrack import db; c = db.connect(); print(c.execute('PRAGMA user_version').fetchone()[0])",
                     newer_copy, tmp_path / "scratch")
    assert made.returncode == 0, made.stderr
    assert int(made.stdout) == len(db.MIGRATIONS) + 1


def test_the_owner_may_upgrade_and_an_install_from_another_copy_takes_over(home, newer_copy):
    assert in_python("from vibetrack import db; db.connect(adopt=True).close()", SRC, home).returncode == 0
    # `install` from the other copy is a deliberate move: it migrates and becomes the owner
    adopted = in_python("from vibetrack import db; db.connect(adopt=True).close()", newer_copy, home)
    assert adopted.returncode == 0, adopted.stderr
    assert version_of(home / "vibetrack.db") == len(db.MIGRATIONS) + 1
    # now the first copy is the older one: it can read, not write
    older = in_python(
        "from vibetrack import db\nc = db.connect()\nprint(c.execute('SELECT count(*) FROM projects').fetchone()[0])\n"
        "try:\n    c.execute(\"INSERT INTO projects (key, name, created_at) VALUES ('X', 'x', 0)\")\n"
        "except db.SchemaError as e:\n    print('refused', e)\n", SRC, home)
    assert older.returncode == 0, older.stderr
    assert "refused" in older.stdout and "older than the VibeTrack database" in older.stdout


def test_the_code_the_daemon_runs_from_migrates(home, monkeypatch):
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:-1])
    db.connect(adopt=True).close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    conn = db.connect()  # same code folder: upgrades without `adopt`
    assert db.user_version(conn) == len(every)
    conn.close()


def test_other_code_does_not_migrate_even_by_one(home, monkeypatch, tmp_path):
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:-1])
    db.connect(adopt=True).close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    elsewhere = tmp_path / "elsewhere" / "vibetrack"
    elsewhere.mkdir(parents=True)
    monkeypatch.setattr(db, "code_root", lambda: elsewhere)
    with pytest.raises(db.SchemaError, match="newer than the VibeTrack database"):
        db.connect()
    assert version_of(home / "vibetrack.db") == len(every) - 1


def test_a_database_without_an_owner_is_open_once(home, monkeypatch):
    """A database made before the owner was recorded (the live one, until the
    daemon restarts) is migrated by the first code that opens it, as before."""
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:-1])
    db.connect().close()  # no adopt: no owner
    monkeypatch.setattr(db, "MIGRATIONS", every)
    conn = db.connect()
    assert db.user_version(conn) == len(every)
    assert db.get_meta(conn, db.CODE_PATH_KEY) is None
    conn.close()


def test_an_owner_whose_folder_is_gone_is_replaced(home, monkeypatch, tmp_path):
    db.connect(adopt=True).close()
    conn = db.connect()
    db.set_meta(conn, db.CODE_PATH_KEY, str(tmp_path / "moved-away"))
    conn.close()
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS + [EXTRA])
    db.connect().close()
    assert version_of(home / "vibetrack.db") == len(db.MIGRATIONS)


def test_install_and_the_daemon_record_their_code(home):
    conn = db.connect(adopt=True)
    assert db.get_meta(conn, db.CODE_PATH_KEY) == str(db.code_root())
    conn.close()


# ----------------------------------------------------------- older code


def test_code_older_than_the_database_reads_but_never_writes(home, monkeypatch, repo):
    conn = db.connect()
    store.create_project(conn, "Site", "SITE", [repo])
    conn.close()
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:-1])
    old = db.connect()
    assert old.execute("SELECT count(*) FROM projects").fetchone()[0] == 1
    with pytest.raises(db.SchemaError, match="older than the VibeTrack database"):
        old.execute("DELETE FROM projects")
    with pytest.raises(db.SchemaError):
        with db.tx(old):
            old.execute("INSERT INTO meta (key, value) VALUES ('k', 'v')")
    old.close()
    assert version_of(home / "vibetrack.db") == len(db.MIGRATIONS) + 1


def test_the_cli_says_why_it_cannot_write(home, monkeypatch, repo):
    db.connect().close()
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:-1])
    with pytest.raises(SystemExit, match="older than the VibeTrack database"):
        cli.main(["project", "add", "Site", "--repo", repo, "--key", "SITE"])


# ------------------------------------------------------------ fingerprint


def test_applied_migrations_are_hashed(home):
    conn = db.connect()
    hashes = db.stored_hashes(conn)
    assert sorted(map(int, hashes)) == list(range(1, len(db.MIGRATIONS) + 1))
    assert hashes["3"] == db.migration_hash(3)
    assert db.schema_drift(conn) == []
    conn.close()


def test_a_migration_that_differs_from_the_applied_one_is_reported(home, monkeypatch):
    db.connect().close()
    changed = list(db.MIGRATIONS)
    changed[4] = changed[4] + "\n-- not what was applied"
    monkeypatch.setattr(db, "MIGRATIONS", changed)
    conn = db.connect()
    assert db.schema_drift(conn) == [5]
    assert "migration 5" in db.drift_text([5])
    conn.close()


def test_a_database_from_before_hashes_is_not_judged_until_the_daemon_records_them(home, monkeypatch):
    conn = db.connect()
    conn.execute("DELETE FROM meta WHERE key = ?", (db.HASHES_KEY,))
    conn.close()
    conn = db.connect()
    assert db.schema_drift(conn) == [] and db.stored_hashes(conn) == {}
    conn.close()
    conn = db.connect(adopt=True)
    assert len(db.stored_hashes(conn)) == len(db.MIGRATIONS)
    conn.close()


def test_the_daemon_logs_the_mismatch_at_start(home, monkeypatch, capsys):
    db.connect().close()
    changed = list(db.MIGRATIONS)
    changed[2] += "\n-- other"
    monkeypatch.setattr(db, "MIGRATIONS", changed)
    daemon = scheduler.Daemon()
    try:
        assert daemon.start() == 0
    finally:
        daemon.lock_file.close()
    out = capsys.readouterr().out
    assert "WARNING: the database schema differs from the code: migration 3" in out
    assert "daemon started" in out  # it does not stay silent, and it does not die


def test_status_and_home_show_the_mismatch(home, monkeypatch, capsys, fake_launchd):
    db.connect().close()
    cli.main(["status"])
    assert "as in the code" in capsys.readouterr().out
    conn = db.connect()
    assert dashboard.schema_notice(conn) == []
    conn.close()

    changed = list(db.MIGRATIONS)
    changed[21] += "\n-- other"
    monkeypatch.setattr(db, "MIGRATIONS", changed)
    cli.main(["status"])
    assert "schema:    MISMATCH: the database schema differs from the code: migration 22" in capsys.readouterr().out
    conn = db.connect()
    (item,) = dashboard.schema_notice(conn)
    assert "migration 22" in item["reason"] and item["kind"] == "schema"
    attention = dashboard.attention(conn, db.now(), {"alive": True, "heartbeat": db.now()})
    assert any(row["kind"] == "schema" for row in attention["rows"])
    conn.close()


# ------------------------------------------------------------ agent runs


@pytest.fixture
def agent_run(home, monkeypatch):
    monkeypatch.setenv(db.AGENT_RUN_ENV, "1")
    monkeypatch.setenv(db.LIVE_HOME_ENV, str(home))


def test_the_runner_marks_an_agents_environment(home, monkeypatch):
    env = runner.agent_env()
    assert env[db.AGENT_RUN_ENV] == "1" and env[db.LIVE_HOME_ENV] == str(paths.home())
    assert db.AGENT_RUN_ENV not in runner.child_env()  # `claude mcp add` and the like are not agent runs


def test_an_agent_run_reads_the_live_database_but_does_not_write_to_it(home, monkeypatch, repo):
    conn = db.connect()
    store.create_project(conn, "Site", "SITE", [repo])
    conn.close()
    (Path(repo).parent / "other").mkdir()
    monkeypatch.setenv(db.AGENT_RUN_ENV, "1")
    monkeypatch.setenv(db.LIVE_HOME_ENV, str(home))
    conn = db.connect()
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 1
    with pytest.raises(db.SchemaError, match="started by a VibeTrack agent run"):
        store.create_project(conn, "Other", "OTH", [str(Path(repo).parent / "other")])
    conn.close()


def test_an_agent_run_does_not_migrate_the_live_database(home, monkeypatch):
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:-1])
    db.connect().close()  # a live database one migration behind
    monkeypatch.setattr(db, "MIGRATIONS", every)
    monkeypatch.setenv(db.AGENT_RUN_ENV, "1")
    monkeypatch.setenv(db.LIVE_HOME_ENV, str(home))
    conn = db.connect()
    assert conn.read_only_reason
    conn.close()
    assert version_of(home / "vibetrack.db") == len(every) - 1


def test_an_agent_run_with_a_temporary_home_is_free(home, monkeypatch, agent_run, tmp_path, repo):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "scratch"))
    conn = db.connect()
    store.create_project(conn, "Site", "SITE", [repo])
    conn.close()


def test_a_run_started_with_the_default_home_is_the_live_one(tmp_path, monkeypatch):
    """Without VIBETRACK_LIVE_HOME the live home is ~/.vibetrack."""
    monkeypatch.setenv(db.AGENT_RUN_ENV, "1")
    assert db.live_home() == LIVE_HOME
    assert db.agent_run_blocks(LIVE_HOME / "vibetrack.db")
    assert not db.agent_run_blocks(tmp_path / "vibetrack.db")
    assert not db.agent_run_blocks(LIVE_HOME / "other" / "vibetrack.db")


@pytest.mark.parametrize("command", [["daemon"], ["install"], ["restart"], ["uninstall"]])
def test_an_agent_run_cannot_manage_the_installation(command, home, agent_run, fake_launchd):
    with pytest.raises(db.SchemaError, match="started by a VibeTrack agent run"):
        db.refuse_agent_run(command[0])
    with pytest.raises(SystemExit, match="agent run"):
        cli.main(command)
    assert fake_launchd.calls == []


def test_the_mcp_server_still_writes_from_an_agent_run(home, tmp_path, repo):
    conn = db.connect()
    project = store.create_project(conn, "Site", "SITE", [repo])
    task = store.create_task(conn, project, "Do it", "do it")
    ref = store.ref_of(conn, task)
    conn.close()
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "vibetrack", "mcp"], cwd=str(tmp_path),
        env={"VIBETRACK_HOME": str(home), db.AGENT_RUN_ENV: "1", db.LIVE_HOME_ENV: str(home), "PYTHONPATH": str(SRC)},
    )

    async def go():
        async with Client(params) as client:
            return [await client.call_tool("start_task", {"id": ref}),
                    await client.call_tool("add_comment", {"id": ref, "body": "working on it"}),
                    await client.call_tool("complete_task", {"id": ref, "summary": "all done"})]

    assert not any(result.is_error for result in anyio.run(go))
    with sqlite3.connect(home / "vibetrack.db") as raw:
        assert raw.execute("SELECT status FROM tasks WHERE id = ?", (task,)).fetchone()[0] == "review"
        bodies = [row[0] for row in raw.execute("SELECT body FROM comments WHERE task_id = ?", (task,))]
    assert "working on it" in bodies and any("all done" in body for body in bodies)


def test_the_mcp_server_of_other_code_does_not_migrate_either(home, newer_copy):
    assert in_python("from vibetrack import db; db.connect(adopt=True).close()", SRC, home).returncode == 0
    ran = in_python("from vibetrack import mcp_server, db\nprint(mcp_server.list_projects(db.connect()))",
                    newer_copy, home, **{db.AGENT_RUN_ENV: "1"})
    assert ran.returncode != 0 and "newer than the VibeTrack database" in ran.stderr


# --------------------------------------------------------- the test guard


def test_a_test_that_opens_the_live_folder_fails(monkeypatch):
    monkeypatch.delenv("VIBETRACK_HOME")
    with pytest.raises(LiveHomeTouched):
        paths.home()
    monkeypatch.setenv("VIBETRACK_HOME", str(LIVE_HOME))
    with pytest.raises(LiveHomeTouched):
        db.connect()
    with pytest.raises(LiveHomeTouched):
        db.connect(LIVE_HOME / "vibetrack.db")


def test_a_test_that_forgets_the_home_gets_a_temporary_one(tmp_path):
    assert paths.home().resolve().is_relative_to(tmp_path.resolve())


def test_a_started_agent_gets_the_variables(home, tmp_path, monkeypatch):
    import threading

    fake = Path(__file__).parent / "fake_claude.py"
    seen = tmp_path / "seen"
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\necho "$VIBETRACK_AGENT_RUN $VIBETRACK_LIVE_HOME" > "{seen}"\n'
                        f'exec "{sys.executable}" "{fake}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    folder = tmp_path / "work"
    folder.mkdir()
    conn = db.connect()
    project = store.create_project(conn, "Site", "SITE", [str(folder)])
    store.set_project_allow_no_git(conn, project, True)
    run_id = store.run_now(conn, store.create_task(conn, project, "Do it", "hello"))
    runner.execute(run_id, threading.Event(), runner.Registry())
    conn.close()
    assert seen.read_text().split() == ["1", str(home)]
