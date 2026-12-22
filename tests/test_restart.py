"""Restarting the daemon without cutting off the agents: `install` and
`restart` (with launchctl replaced by `fake_launchd`), the `--wait` flag the
daemon obeys, the log of why it started and stopped, and what Home shows.

No test here, or anywhere, may reach the real launchd (see conftest.py)."""

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import RealLaunchdTouched, logged_in

from vibetrack import cli, db, launchd, mcp_register, restart, scheduler, store
from vibetrack.web import dashboard, views
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    launcher = tmp_path / "claude"
    # records the `claude mcp ...` calls; a run (`-p`) goes to the fake agent
    launcher.write_text(
        f'#!/bin/sh\ncase "$1" in mcp) echo "$@" >> "{tmp_path}/mcp-calls"; exit 0;; esac\n'
        f'exec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("FAKE_CLAUDE_GATE", str(tmp_path / "gate"))
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    repo = home / "repo"
    repo.mkdir()
    connection.execute(
        "INSERT INTO projects (id, key, name, created_at, allow_no_git) VALUES (1, 'VIBETR', 'Test', 0, 1)")
    connection.execute("INSERT INTO repos (project_id, path) VALUES (1, ?)", (str(repo),))
    yield connection
    connection.close()


def mcp_calls(home) -> list[str]:
    log = home / "mcp-calls"
    return log.read_text().splitlines() if log.exists() else []


def heartbeat(conn, ago=0):
    db.set_meta(conn, "daemon_heartbeat", str(db.now() - ago))


def working(conn, count=1) -> list[int]:
    """`count` runs of one-off tasks in the state `running`, as a daemon leaves them."""
    runs = []
    for i in range(count):
        task = store.create_task(conn, 1, f"work {i}", "GATE")
        run_id = store.run_now(conn, task)
        conn.execute("UPDATE runs SET status = 'running', started_at = ? WHERE id = ?", (db.now(), run_id))
        runs.append(run_id)
    return runs


@pytest.fixture
def installed(conn, fake_launchd, home, capsys):
    """A daemon that was installed (plist written, job loaded) and is alive."""
    cli.main(["install"])
    assert fake_launchd.loaded
    heartbeat(conn)
    # what `claude mcp add` would have written
    config = home / "claude-config"
    config.mkdir(exist_ok=True)
    command = mcp_register.server_command()
    (config / ".claude.json").write_text(json.dumps({"mcpServers": {mcp_register.NAME: {
        "type": "stdio", "command": command[0], "args": command[1:],
        "env": {"VIBETRACK_HOME": str(home / "home")}}}}))
    fake_launchd.calls.clear()
    (home / "mcp-calls").unlink(missing_ok=True)
    capsys.readouterr()
    return fake_launchd


# ------------------------------------------------------------ the safety net


def test_a_test_cannot_reach_the_real_launchd():
    with pytest.raises(RealLaunchdTouched):
        launchd.launchctl("print", "gui/501/dev.vibetrack.daemon")
    with pytest.raises(RealLaunchdTouched):
        launchd.is_loaded()
    with pytest.raises(RealLaunchdTouched):
        launchd.plist_path()
    import subprocess
    with pytest.raises(RealLaunchdTouched):
        subprocess.run(["/bin/launchctl", "list"])


def test_the_install_command_fails_in_a_test_that_forgot_the_fake(conn):
    with pytest.raises(RealLaunchdTouched):
        cli.main(["install"])


# ------------------------------------------------- install changes nothing twice


def test_install_twice_does_not_restart_the_daemon(installed, conn, home, capsys):
    plist = launchd.plist_path()
    before = (plist.read_bytes(), plist.stat().st_mtime_ns)
    assert cli.main(["install"]) == 0
    out = capsys.readouterr().out
    assert "already installed, nothing changed" in out
    assert "already registered" in out
    assert installed.verbs() == []  # no bootout, bootstrap or kickstart
    assert (plist.read_bytes(), plist.stat().st_mtime_ns) == before
    assert mcp_calls(home) == []  # the registration was left alone too


def test_install_the_first_time_loads_the_job_and_registers_mcp(conn, fake_launchd, home, capsys):
    assert cli.main(["install"]) == 0
    assert "daemon installed and started" in capsys.readouterr().out
    assert fake_launchd.verbs() == ["bootstrap"]
    assert launchd.plist_path().exists()
    assert [c.split()[1] for c in mcp_calls(home)] == ["remove", "add"]


def test_install_with_a_changed_plist_restarts_when_nobody_works(installed, conn, capsys):
    plist = launchd.plist_path()
    plist.write_bytes(plist.read_bytes().replace(b"KeepAlive", b"KeepAliveX"))
    assert cli.main(["install"]) == 0
    assert "daemon installed and started" in capsys.readouterr().out
    assert installed.verbs() == ["bootout", "bootstrap"]
    assert not launchd.plist_differs()
    note = restart.last_request(conn)
    assert note["command"] == "install" and note["pid"] == os.getpid()


def test_a_dead_daemon_is_reinstalled_even_when_the_plist_is_current(installed, conn, capsys):
    heartbeat(conn, ago=restart.HEARTBEAT_STALE_SEC + 10)
    assert cli.main(["install"]) == 0
    assert installed.verbs() == ["bootout", "bootstrap"]


def test_mcp_registration_that_differs_is_replaced(installed, home, capsys):
    (home / "claude-config" / ".claude.json").write_text(json.dumps({"mcpServers": {mcp_register.NAME: {
        "command": "/old/python", "args": ["-m", "vibetrack", "mcp"]}}}))
    assert cli.main(["install"]) == 0
    assert "already installed, nothing changed" in capsys.readouterr().out
    assert [c.split()[1] for c in mcp_calls(home)] == ["remove", "add"]
    assert installed.verbs() == []


# ----------------------------------------------- agents are working: refuse


def code_is_old(conn, monkeypatch, tmp_path):
    """The daemon started from files that have changed since."""
    package = tmp_path / "package"
    package.mkdir(exist_ok=True)
    (package / "a.py").write_text("x = 1")
    monkeypatch.setattr(restart, "package_dir", lambda: package)
    restart._code_cache["value"] = None
    restart.record_code(conn)
    later = time.time() + 100
    os.utime(package / "a.py", (later, later))
    restart._code_cache["value"] = None


def test_install_with_agents_working_refuses_and_changes_nothing(installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    working(conn, 2)
    plist = launchd.plist_path()
    plist.write_bytes(plist.read_bytes().replace(b"KeepAlive", b"KeepAliveX"))  # not what install would write
    before = plist.read_bytes()
    assert cli.main(["install"]) == 1
    captured = capsys.readouterr()
    assert "2 agents are working: VIBETR-1, VIBETR-2" in captured.err
    assert "--wait (after they finish) or --now (interrupts them)" in captured.err
    assert installed.verbs() == []
    assert plist.read_bytes() == before
    assert restart.pending(conn) is None


def test_install_says_when_one_agent_works(installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    working(conn)
    assert cli.main(["install"]) == 1
    assert "1 agent is working: VIBETR-1." in capsys.readouterr().err


def test_queued_runs_count_as_working(installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    store.run_now(conn, store.create_task(conn, 1, "queued", "x"))
    assert cli.main(["restart"]) == 1
    assert "1 agent is working: VIBETR-1" in capsys.readouterr().err


def test_install_now_warns_and_restarts(installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    working(conn)
    assert cli.main(["install", "--now"]) == 0
    out = capsys.readouterr().out
    assert "WARNING: 1 agent is working: VIBETR-1" in out and "interrupts them" in out
    assert installed.verbs() == ["bootout", "bootstrap"]
    assert restart.last_request(conn)["command"] == "install --now"


def test_install_wait_sets_the_flag_and_leaves_the_daemon_and_plist_alone(
        installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    working(conn, 3)
    plist = launchd.plist_path()
    plist.write_bytes(plist.read_bytes().replace(b"KeepAlive", b"KeepAliveX"))
    before = plist.read_bytes()
    assert cli.main(["install", "--wait"]) == 0
    out = capsys.readouterr().out
    assert "3 agents are working" in out and "restart pending" in out
    assert "plist differs" in out
    assert installed.verbs() == [] and plist.read_bytes() == before
    pending = restart.pending(conn)
    assert pending["command"] == "install --wait" and pending["pid"] == os.getpid()


def test_wait_and_now_exclude_each_other(conn):
    with pytest.raises(SystemExit):
        cli.main(["restart", "--wait", "--now"])


# ------------------------------------------------------------ restart


def test_restart_when_nobody_works_kicks_the_job(installed, conn, capsys):
    assert cli.main(["restart"]) == 0
    assert "daemon restarted" in capsys.readouterr().out
    assert installed.calls[-1] == ("kickstart", "-k", f"{launchd.domain()}/{launchd.label()}")
    assert restart.last_request(conn)["command"] == "restart"


def test_restart_refuses_without_a_flag_when_agents_work(installed, conn, capsys):
    working(conn)
    assert cli.main(["restart"]) == 1
    assert "1 agent is working: VIBETR-1" in capsys.readouterr().err
    assert installed.verbs() == []


def test_restart_now_interrupts(installed, conn, capsys):
    working(conn)
    assert cli.main(["restart", "--now"]) == 0
    assert "WARNING" in capsys.readouterr().out
    assert installed.verbs() == ["kickstart"]


def test_restart_wait_without_agents_restarts_at_once(installed, conn):
    assert cli.main(["restart", "--wait"]) == 0
    assert installed.verbs() == ["kickstart"]
    assert restart.pending(conn) is None


def test_restart_needs_an_installed_daemon(conn, fake_launchd):
    with pytest.raises(SystemExit, match="vibetrack install"):
        cli.main(["restart"])


def test_status_shows_the_pending_restart(installed, conn, capsys):
    working(conn, 3)
    cli.main(["restart", "--wait"])
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "restart:   pending, waiting for 3 runs" in out and "`vibetrack restart --wait`" in out


def test_status_says_the_daemon_runs_old_code(installed, conn, capsys, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    cli.main(["status"])
    assert "runs old code" in capsys.readouterr().out


# ---------------------------------------------- the daemon obeys the flag


class Handlers:
    """`Daemon.start` installs signal handlers in the main thread: put the test runner's back."""

    def __enter__(self):
        self.saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}

    def __exit__(self, *exc):
        for sig, handler in self.saved.items():
            signal.signal(sig, handler)


def wait_until(check, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def statuses(conn, task_id):
    return [r["status"] for r in conn.execute("SELECT status FROM runs WHERE task_id = ? ORDER BY id", (task_id,))]


def test_restart_wait_lets_the_agents_finish_then_the_daemon_exits_and_comes_back(
        installed, conn, home, capsys, monkeypatch):
    monkeypatch.setattr(scheduler, "TICK_SEC", 0.1)
    gate = Path(os.environ["FAKE_CLAUDE_GATE"])
    work = store.create_task(conn, 1, "agent at work", "GATE")
    store.set_status(conn, work, "todo")
    store.run_now(conn, work)
    with Handlers():
        daemon = scheduler.Daemon(tick_sec=0.1)
        assert daemon.start() == 0
        loop = threading.Thread(target=daemon.loop, daemon=True)
        loop.start()
        try:
            wait_until(lambda: statuses(conn, work) == ["running"])
            # the daemon is alive and busy: ask for the soft restart
            heartbeat(conn)
            assert cli.main(["restart", "--wait"]) == 0
            assert installed.verbs() == []  # launchd is not asked to do anything now
            # while the agent works: new runs of every kind stay where they are
            later = store.create_task(conn, 1, "later", "plain")
            store.set_status(conn, later, "todo")  # the To do queue wants it
            due = store.create_task(conn, 1, "cron", "plain", schedule="every 1h")
            conn.execute("UPDATE tasks SET next_run_at = 1 WHERE id = ?", (due,))
            time.sleep(0.6)
            assert loop.is_alive() and not daemon.stopping.is_set()
            assert statuses(conn, later) == [] and statuses(conn, due) == []
            assert statuses(conn, work) == ["running"]
            out = capsys.readouterr().out
            assert "restart pending" in out and "waiting for 1 run to finish" in out

            gate.write_text("go")  # the agent finishes
            wait_until(lambda: daemon.stopping.is_set())
            loop.join(10)
            assert not loop.is_alive()
            # it finished, it was not interrupted
            assert statuses(conn, work) == ["ok"]
            assert statuses(conn, later) == [] and statuses(conn, due) == []
            daemon.stop()
            log = capsys.readouterr().out
            assert "vibetrack daemon stopping" in log
            assert "restart pending, no runs left; requested by `vibetrack restart --wait`" in log
            assert f"pid {os.getpid()}" in log
        finally:
            daemon.stopping.set()
            loop.join(10)
            daemon.pool.shutdown(wait=True, cancel_futures=True)
            daemon.lock_file.close()

        # launchd (KeepAlive) starts the daemon again: the flag is spent, work resumes
        conn.execute("UPDATE meta SET value = '0' WHERE key = 'daemon_heartbeat'")
        again = scheduler.Daemon(tick_sec=0.1)
        assert again.start() == 0
        assert restart.pending(conn) is None
        started = capsys.readouterr().out
        assert "vibetrack daemon started" in started and "parent pid" in started
        assert "after the pending restart requested by `vibetrack restart --wait`" in started
        loop = threading.Thread(target=again.loop, daemon=True)
        loop.start()
        try:
            wait_until(lambda: statuses(conn, due) and statuses(conn, later) and
                       set(statuses(conn, due) + statuses(conn, later)) == {"ok"})
        finally:
            again.stopping.set()
            loop.join(10)
            again.pool.shutdown(wait=True, cancel_futures=True)
            again.lock_file.close()


def test_a_run_that_is_only_queued_does_not_hold_up_the_restart(conn, home):
    store.run_now(conn, store.create_task(conn, 1, "queued", "plain"))
    restart.request_soft(conn, "restart --wait")
    daemon = scheduler.Daemon()
    daemon.tick(conn)
    assert daemon.stopping.is_set()  # nothing works: it ends itself
    assert conn.execute("SELECT status FROM runs").fetchone()[0] == "queued"  # for the next daemon


def test_pull_requests_are_watched_while_a_restart_waits(conn, home, monkeypatch):
    """A restart that waits for long runs must not stop the look at open pull
    requests: a merge on the host closes its task at once, not hours later."""
    store.run_now(conn, store.create_task(conn, 1, "working", "plain"))
    conn.execute("UPDATE runs SET status = 'running'")
    restart.request_soft(conn, "restart --wait")
    daemon = scheduler.Daemon()
    asked = []
    monkeypatch.setattr(daemon, "dispatch_delivery", lambda c: asked.append(True))
    daemon.tick(conn)
    assert asked == [True] and not daemon.stopping.is_set()


def test_without_the_flag_the_daemon_takes_work_as_before(conn, home):
    task = store.create_task(conn, 1, "queued", "plain")
    store.run_now(conn, task)
    daemon = scheduler.Daemon()
    daemon.tick(conn)
    assert not daemon.stopping.is_set()
    wait_until(lambda: statuses(conn, task) == ["ok"])
    daemon.pool.shutdown(wait=True)


def test_a_sigterm_still_interrupts_the_runs_and_the_log_says_who_asked(conn, home, capsys):
    gate_task = store.create_task(conn, 1, "agent at work", "GATE")
    run_id = store.run_now(conn, gate_task)
    with Handlers():
        daemon = scheduler.Daemon(tick_sec=0.1)
        assert daemon.start() == 0
        loop = threading.Thread(target=daemon.loop, daemon=True)
        loop.start()
        try:
            wait_until(lambda: statuses(conn, gate_task) == ["running"])
            restart.note_request(conn, "install --now")
            os.kill(os.getpid(), signal.SIGTERM)  # what launchd does on bootout
            wait_until(daemon.stopping.is_set)
            loop.join(10)
            daemon.stop()
        finally:
            daemon.lock_file.close()
    assert statuses(conn, gate_task)[0] == "interrupted"
    assert "the scheduler stopped during the run" in conn.execute(
        "SELECT error FROM runs WHERE id = ?", (run_id,)).fetchone()["error"]
    log = capsys.readouterr().out
    assert "stopping" in log and "signal SIGTERM; a restart was requested by `vibetrack install --now`" in log
    assert f"pid {os.getpid()}" in log and f"parent pid {os.getppid()}" in log


def test_a_stop_nobody_asked_for_is_logged_as_such(conn, home, capsys):
    daemon = scheduler.Daemon()
    daemon.stop_signal = signal.SIGTERM
    daemon.stop()
    assert "signal SIGTERM; no vibetrack command asked for it" in capsys.readouterr().out


def test_an_old_restart_note_is_not_blamed(conn):
    restart.note_request(conn, "install")
    assert restart.last_request(conn) is not None
    assert restart.last_request(conn, now=db.now() + restart.REQUEST_FRESH_SEC + 5) is None


# ------------------------------------------------------------------- Home


def test_code_is_old_only_when_a_file_is_newer_than_the_daemons_start(conn, tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    (package / "a.py").write_text("x = 1")
    monkeypatch.setattr(restart, "package_dir", lambda: package)
    restart._code_cache["value"] = None
    assert not restart.code_is_old(conn)  # no daemon recorded: nothing to compare
    restart.record_code(conn)
    assert not restart.code_is_old(conn)
    later = time.time() + 100
    os.utime(package / "a.py", (later, later))
    restart._code_cache["value"] = None
    assert restart.code_is_old(conn)
    db.set_meta(conn, restart.CODE_KEY, json.dumps({"version": "0.0.1", "mtime": int(later) + 1}))
    assert restart.code_is_old(conn)  # another version


def test_home_offers_a_restart_when_the_daemon_runs_old_code(conn, home, tmp_path, monkeypatch):
    heartbeat(conn)
    app = create_app(PORT)
    client = logged_in(app, BASE)
    assert "Daemon runs old code" not in client.get("/").text
    code_is_old(conn, monkeypatch, tmp_path)
    page = client.get("/").text
    assert "Daemon runs old code" in page and "Restart when agents finish" in page
    assert client.post("/daemon/restart", data={}, follow_redirects=False).status_code == 403  # no token
    assert restart.pending(conn) is None
    response = client.post("/daemon/restart", data={"_token": app.state.token}, follow_redirects=False)
    assert response.status_code == 303
    assert restart.pending(conn)["command"].startswith("dashboard")
    working(conn, 2)
    page = client.get("/").text
    assert "restart pending: waiting for 2 runs" in page
    assert "Restart when agents finish" not in page


def test_home_says_nothing_when_the_scheduler_is_stopped(conn, tmp_path, monkeypatch):
    code_is_old(conn, monkeypatch, tmp_path)
    sched = views.scheduler_state(conn)
    assert not sched["alive"]
    assert [i["title"] for i in dashboard.attention(conn, db.now(), sched)["rows"]] == ["Scheduler stopped"]
