"""What must hold when something goes wrong around a run: no agent works on
without an owner, no result is lost, and no run holds its place for ever."""

import os
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from vibetrack import attachments, db, housekeeping, restart, runner, scheduler, store, taskqueue, usage, worktree

IDENT = ("-c", "user.name=T", "-c", "user.email=t@example.com")
DONE = ('print(json.dumps({"type": "result", "is_error": False, "result": "all good\\n\\nRESULT: DONE"}), flush=True)\n')


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(runner, "EXIT_GRACE", 0.3)
    monkeypatch.setattr(runner, "RECORD_WAIT_SEC", 0.01)
    connection = db.connect()
    yield connection
    connection.close()


def folder(tmp_path, name="repo", git=False):
    path = tmp_path / name
    path.mkdir()
    if git:
        for args in (("init", "-q", "-b", "main"), ("commit", "-q", "--allow-empty", "-m", "x")):
            subprocess.run(["git", "-C", str(path), *IDENT, *args], check=True)
    return path


def project(conn, path, key="TT"):
    made = store.create_project(conn, key, key, [str(path)])
    conn.execute("UPDATE projects SET allow_no_git = 1 WHERE id = ?", (made,))
    return made


def start(conn, project_id, timeout=60):
    return store.run_now(conn, store.create_task(conn, project_id, "t", "x", timeout_sec=timeout))


def claude(tmp_path, monkeypatch, body):
    """A `claude` that writes its pid to `pid` and does `body`."""
    script = tmp_path / "agent.py"
    script.write_text("import json, os, subprocess, sys, time\n"
                      f"open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\nsys.stdin.read()\n" + body)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))


def row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def execute(run_id, stopping=None):
    return runner.execute(run_id, stopping or threading.Event(), runner.Registry())


# ------------------------------------------------------ an agent has an owner


def test_an_error_while_a_run_is_read_stops_its_agent(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, "print('{}', flush=True)\ntime.sleep(60)\n")
    run_id = start(conn, project(conn, folder(tmp_path)))

    def broken(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(runner.RunLog, "write", broken)
    with pytest.raises(RuntimeError):
        execute(run_id)
    assert not alive(int((tmp_path / "pid").read_text()))


def test_a_full_disk_costs_the_log_not_the_run(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, DONE)
    run_id = start(conn, project(conn, folder(tmp_path)))

    class Full:
        def write(self, _text):
            raise OSError(28, "No space left on device")

        flush = close = lambda self: self.write("")

    monkeypatch.setattr(runner.paths, "open_private", lambda *_: Full())
    assert execute(run_id) == "ok"
    assert row(conn, run_id)["summary"] == "all good"


def test_a_stop_while_the_worktree_is_made_starts_no_agent(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, "time.sleep(60)\n")
    run_id = start(conn, project(conn, folder(tmp_path, git=True)))
    stopping, made = threading.Event(), worktree.create

    def create(*args, **kwargs):
        stopping.set()
        return made(*args, **kwargs)

    monkeypatch.setattr(worktree, "create", create)
    assert execute(run_id, stopping) == "interrupted"
    assert not (tmp_path / "pid").exists()
    assert row(conn, run_id)["worktree"] is None and not worktree.run_dir(run_id).exists()
    assert conn.execute("SELECT count(*) FROM runs WHERE status = 'queued'").fetchone()[0] == 1  # it continues


def test_a_stop_just_before_the_agent_is_registered_still_ends_it(conn, tmp_path, monkeypatch):
    """`kill_all` looked before the process was there: the run sees the stop itself."""
    claude(tmp_path, monkeypatch, "time.sleep(60)\n")
    run_id = start(conn, project(conn, folder(tmp_path)))
    stopping = threading.Event()

    class Late(runner.Registry):
        def add(self, run_id, proc):
            stopping.set()
            super().add(run_id, proc)

    began = time.monotonic()
    assert runner.execute(run_id, stopping, Late()) == "interrupted"
    assert time.monotonic() - began < 20


@pytest.mark.parametrize("ours", [False, True])
def test_only_the_runs_own_claude_is_killed_after_a_crash(conn, tmp_path, ours):
    """After a reboot the pid can belong to the person's own Claude Code session."""
    run_id = start(conn, project(conn, folder(tmp_path)))
    session = "0b0e6f0e-1111-4222-8333-444455556666"
    script = tmp_path / "claude"
    script.write_text("import time\ntime.sleep(60)\n")
    process = subprocess.Popen([sys.executable, str(script), "--session-id", session if ours else "another"],
                               start_new_session=True)
    try:
        conn.execute("UPDATE runs SET status = 'running', pid = ?, session_id = ? WHERE id = ?",
                     (process.pid, session, run_id))
        assert runner.process_is_ours(process.pid, session) is ours
        assert scheduler.recover(conn) == 1
        assert (process.poll() is not None) is ours
        assert row(conn, run_id)["status"] == "interrupted"
    finally:
        process.kill()
        process.wait()


# --------------------------------------------------------- a result is not lost


@pytest.mark.parametrize("detached", [False, True])
def test_a_finished_run_does_not_wait_for_who_holds_its_output(conn, tmp_path, monkeypatch, detached):
    """An MCP server or a hook that inherited the output of `claude` outlives it."""
    child = tmp_path / "child"
    claude(tmp_path, monkeypatch, f"c = subprocess.Popen(['sleep', '20'], start_new_session={detached})\n"
                                  f"open({str(child)!r}, 'w').write(str(c.pid))\n" + DONE)
    run_id = start(conn, project(conn, folder(tmp_path)))
    began = time.monotonic()
    try:
        assert execute(run_id) == "ok"
        assert time.monotonic() - began < 12
        assert (row(conn, run_id)["summary"], row(conn, run_id)["outcome"]) == ("all good", "done")
        assert alive(int(child.read_text())) is detached  # what is not the run's own group is left alone
    finally:
        if alive(int(child.read_text())):
            os.kill(int(child.read_text()), 9)


def test_what_the_agent_wrote_last_is_read_after_it_exited(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, "for n in range(5000): print(json.dumps({'type': 'user', 'n': n}))\n" + DONE)
    run_id = start(conn, project(conn, folder(tmp_path)))
    assert execute(run_id) == "ok"
    assert sum(1 for _ in open(row(conn, run_id)["log_path"])) == 5001


@pytest.mark.parametrize("cause", ["time limit", "stop"])
def test_a_final_message_counts_when_the_process_is_ended_after_it(conn, tmp_path, monkeypatch, cause):
    claude(tmp_path, monkeypatch, DONE + f"open({str(tmp_path / 'said')!r}, 'w').close()\ntime.sleep(60)\n")
    run_id = start(conn, project(conn, folder(tmp_path)), timeout=60)
    stopping, registry = threading.Event(), runner.Registry()
    if cause == "time limit":
        conn.execute("UPDATE tasks SET timeout_sec = 2")
    else:
        def stop():
            while not (tmp_path / "said").exists():
                time.sleep(0.05)
            time.sleep(0.3)  # the message is read
            stopping.set()
            registry.kill_all()
        threading.Thread(target=stop, daemon=True).start()
    assert runner.execute(run_id, stopping, registry) == "ok"
    assert row(conn, run_id)["summary"] == "all good"


def failing(monkeypatch, times):
    """`runner.finish` that finds the database locked the first `times` times."""
    real, calls = runner.finish, []

    def finish(*args, **kwargs):
        calls.append(1)
        if len(calls) <= times:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "finish", finish)


def test_a_database_locked_for_a_moment_does_not_cost_the_result(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, DONE)
    run_id = start(conn, project(conn, folder(tmp_path)))
    failing(monkeypatch, runner.RECORD_TRIES - 1)
    assert execute(run_id) == "ok"
    assert row(conn, run_id)["summary"] == "all good"


def test_a_run_whose_end_could_not_be_written_is_recorded_by_a_later_tick(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, DONE)
    run_id = start(conn, project(conn, folder(tmp_path)))
    failing(monkeypatch, runner.RECORD_TRIES + 1)  # the worker's tries and the first of the daemon
    daemon = scheduler.Daemon(workers=1)
    daemon.dispatch(run_id)
    daemon.pool.shutdown(wait=True)
    assert row(conn, run_id)["status"] == "running" and run_id in daemon.unrecorded
    restart.request_soft(conn, "restart --wait")
    daemon.tick(conn)
    assert row(conn, run_id)["status"] == "failed" and not daemon.unrecorded
    assert daemon.stopping.is_set()  # the pending restart does not wait for it for ever


# ----------------------------------------------------- the queue and its limits


def test_runs_that_wait_for_a_worker_stay_queued_when_a_restart_is_asked_for(conn, tmp_path, monkeypatch):
    gate = tmp_path / "gate"
    claude(tmp_path, monkeypatch, f"while not os.path.exists({str(gate)!r}): time.sleep(0.05)\n" + DONE)
    runs = [start(conn, project(conn, folder(tmp_path, f"r{n}"), f"P{n}")) for n in range(3)]
    daemon = scheduler.Daemon(workers=1)
    for run_id in runs:
        daemon.dispatch(run_id)
    while not (tmp_path / "pid").exists():
        time.sleep(0.05)
    restart.request_soft(conn, "restart --wait")
    gate.touch()
    daemon.pool.shutdown(wait=True)
    assert [row(conn, r)["status"] for r in runs] == ["ok", "queued", "queued"]


def test_git_is_never_asked_inside_a_write_transaction(conn, tmp_path, monkeypatch):
    """A repository on a disk that does not answer would hold the database's
    write lock, and everything else would fail as "database is locked"."""
    claude(tmp_path, monkeypatch, DONE)
    used, connect, locate = [conn], db.connect, worktree.locate

    def connected(*args, **kwargs):
        used.append(connect(*args, **kwargs))
        return used[-1]

    def asked(path):
        for one in used:
            try:
                assert not one.in_transaction, "git runs inside a transaction"
            except sqlite3.ProgrammingError:
                pass  # closed
        return locate(path)

    monkeypatch.setattr(db, "connect", connected)
    monkeypatch.setattr(worktree, "locate", asked)
    first = project(conn, folder(tmp_path, "a", git=True), "AA")
    second = project(conn, folder(tmp_path, "b", git=True), "BB")
    store.create_task(conn, first, "t", "x")
    (run_id,) = taskqueue.claim(conn, 4)
    later = db.queue_run(conn, store.create_task(conn, second, "t", "x", status="in_progress"), "manual")
    assert execute(run_id) == "ok"  # while another run waits
    conn.execute("UPDATE runs SET status = 'limited', error = 'usage limit reached', finished_at = 5, limit_until = 5 "
                 "WHERE id = ?", (later,))
    assert len(taskqueue.continue_limited(conn, 4)) == 1


def test_a_folder_new_since_the_first_look_waits_for_the_next_tick(conn, tmp_path, monkeypatch):
    task = store.create_task(conn, project(conn, folder(tmp_path)), "t", "x")
    real, calls = taskqueue.plan, []

    def plan(conn, workers, now=None, cap=None, cache=None):
        calls.append(1)
        out = real(conn, workers, now, cap, cache)
        if len(calls) == 1:
            cache.clear()
        return out

    monkeypatch.setattr(taskqueue, "plan", plan)
    assert taskqueue.claim(conn, 4) == []
    assert store.get_task(conn, task)["status"] == "todo"
    assert len(taskqueue.claim(conn, 4)) == 1


def test_a_full_queue_is_not_planned_on_every_tick(conn, tmp_path, monkeypatch):
    made = project(conn, folder(tmp_path))
    start(conn, made)
    store.create_task(conn, made, "t", "x")
    monkeypatch.setattr(taskqueue, "plan", lambda *_args: pytest.fail("nothing can start"))
    assert taskqueue.claim(conn, 1) == []


def test_the_weekly_pause_does_not_rest_on_an_old_figure_without_a_reset(conn):
    usage.save(conn, {"windows": {"seven_day": {"utilization": 0.9}}})
    now = db.now()
    assert usage.window_percent(conn, "seven_day", now) == 90
    assert usage.window_percent(conn, "seven_day", now + 2 * usage.STALE_SEC) is None


# ---------------------------------------------- housekeeping and command lines


def test_the_worktree_a_claimed_run_takes_up_is_not_cleaned_away(conn, tmp_path):
    repo = folder(tmp_path, git=True)
    task = store.create_task(conn, project(conn, repo), "t", "x", status="in_progress")
    first = db.queue_run(conn, task, "manual")
    root = worktree.run_dir(first)
    made = worktree.create(repo, root, "vibetrack/T-1-run-1")
    os.utime(root, (1, 1))
    conn.execute("UPDATE runs SET status = 'ok', finished_at = 1, queued_at = 1, session_id = 's1', worktree = ?, "
                 "branch = ?, base_commit = ? WHERE id = ?", (str(root), made.branch, made.base, first))
    second = db.queue_run(conn, task, "manual", resume_session="s1")
    conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (second,))  # claimed, its worktree not recorded yet
    assert housekeeping.prune_worktrees(conn, days=14) == 0 and root.exists()
    conn.execute("UPDATE runs SET status = 'ok', finished_at = 1, queued_at = 1 WHERE id = ?", (second,))
    assert housekeeping.prune_worktrees(conn, days=14) == 1


def test_a_failed_backup_is_tried_again_within_the_hour(conn, monkeypatch):
    now, real = 10**9, db.backup
    monkeypatch.setattr(db, "backup", lambda *_: None)
    assert housekeeping.daily_backup(conn, now=now) is False
    monkeypatch.setattr(db, "backup", real)
    assert housekeeping.daily_backup(conn, now=now + 60) is False  # not on every round
    assert housekeeping.daily_backup(conn, now=now + housekeeping.BACKUP_RETRY_SEC) is True


def test_thousands_of_attachments_do_not_stop_runs_from_starting(conn, tmp_path, monkeypatch):
    claude(tmp_path, monkeypatch, "import shutil\nvalue = [a for a in sys.argv if a.startswith('--settings=')][0][11:]\n"
                                  f"shutil.copy(value, {str(tmp_path / 'seen.json')!r})\n" + DONE)
    root = attachments.root()
    root.mkdir(parents=True, exist_ok=True)
    for n in range(9000):
        (root / f"{n:064x}.png").touch()
    run_id = start(conn, project(conn, folder(tmp_path)))
    assert execute(run_id) == "ok"
    assert f"{8999:064x}.png" in (tmp_path / "seen.json").read_text()
    (kept,) = runner.paths.logs_dir().glob("settings-*.json")
    assert kept.stat().st_mode & 0o077 == 0
    os.utime(kept, (1, 1))
    housekeeping.prune_run_logs(conn, days=14)
    assert not kept.exists()
