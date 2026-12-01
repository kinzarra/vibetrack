"""Resource use: the files and queries that grow with the amount of history."""

import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import logged_in
from vibetrack import db, housekeeping, paths, runner, scheduler, store
from vibetrack.web import runlog
from vibetrack.web.app import create_app
from vibetrack.web.server import RepeatedErrorFilter

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
SRC = str(Path(__file__).parent.parent / "src")
PORT = 7878
DAY = 86400


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(housekeeping.LOG_DAYS_ENV, raising=False)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    runlog.clear_cache()
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    repo = home / "repo"
    repo.mkdir()
    connection.execute("INSERT INTO projects (id, key, name, created_at, allow_no_git) VALUES (1, 'T', 'Test', 0, 1)")
    connection.execute("INSERT INTO repos (project_id, path) VALUES (1, ?)", (str(repo),))
    yield connection
    connection.close()


def add_task(conn, prompt="hello", kind="once"):
    return conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, timeout_sec, created_at, updated_at) "
        "VALUES (1, ?, 't', ?, 30, 0, 0)", (kind, prompt)
    ).lastrowid


def plan(conn, sql, args=()):
    return " | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args))


# ------------------------------------------------------------- run logs


class Sink(io.StringIO):
    """A file whose content can still be read after `RunLog.close()`."""

    def close(self):
        pass


def test_run_log_leaves_out_oversized_events_but_keeps_the_result():
    out = Sink()
    log = runner.RunLog(out, limit=1000, line_limit=100)
    log.write("a" * 50 + "\n")
    log.write("b" * 500 + "\n")  # over the line limit
    log.write("c" * 90 + "\n")
    log.write('{"type":"result"}' + "x" * 600 + "\n", essential=True)  # kept whatever its size
    log.close()
    lines = out.getvalue().splitlines()
    assert lines[0] == "a" * 50 and lines[1] == "c" * 90
    assert lines[2].startswith('{"type":"result"}')
    note = json.loads(lines[3])
    assert note["type"] == "vibetrack_note" and "1 events" in note["text"]


def test_run_log_stops_at_the_size_limit():
    out = Sink()
    log = runner.RunLog(out, limit=250, line_limit=100)
    for _ in range(10):
        log.write("z" * 99 + "\n")
    log.close()
    assert out.getvalue().count("z" * 99) == 2  # 200 characters fit, the third would pass 250
    assert log.skipped == 8
    assert "8 events" in out.getvalue()


def test_run_log_without_skips_writes_no_note():
    out = Sink()
    log = runner.RunLog(out)
    log.write("hello\n")
    log.close()
    assert out.getvalue() == "hello\n"


def test_a_run_with_a_huge_event_still_succeeds_and_its_log_stays_small(conn, monkeypatch):
    monkeypatch.setattr(runner, "LOG_LINE_MAX", 100_000)
    task_id = add_task(conn, "BIGLINE please")
    run_id = db.queue_run(conn, task_id, "manual")
    status = runner.execute(run_id, threading.Event(), runner.Registry())
    assert status == "ok"
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    text = Path(run["log_path"]).read_text()
    assert len(text) < 5000 and "x" * 1000 not in text
    types = [json.loads(line)["type"] for line in text.splitlines()]
    assert types == ["system", "result", "vibetrack_note"]
    # the run page ignores the note and still shows the result
    assert [e["kind"] for e in runlog.load(run["log_path"])["events"]] == ["result"]


# ------------------------------------------------------------ retention


def make_log(name, age_days, size=10):
    path = paths.logs_dir() / name
    path.write_text("x" * size)
    old = time.time() - age_days * DAY
    os.utime(path, (old, old))
    return path


def test_old_run_logs_are_removed_and_recent_ones_kept(conn, home):
    old = make_log("run-1.jsonl", 40)
    recent = make_log("run-2.jsonl", 5)
    other = make_log("notes.txt", 400)  # not a run log: never touched
    assert housekeeping.prune_run_logs(conn) == 1
    assert not old.exists() and recent.exists() and other.exists()


def test_the_log_of_an_active_run_is_never_removed(conn, home):
    task_id = add_task(conn)
    path = make_log("run-7.jsonl", 90)
    conn.execute(
        "INSERT INTO runs (id, task_id, trigger, status, queued_at, log_path) VALUES (7, ?, 'manual', 'running', 0, ?)",
        (task_id, str(path)),
    )
    assert housekeeping.prune_run_logs(conn) == 0 and path.exists()
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = 7")
    assert housekeeping.prune_run_logs(conn) == 1 and not path.exists()


def test_a_run_whose_log_was_removed_keeps_its_record_and_the_page_says_so(conn, home):
    task_id = add_task(conn)
    path = make_log("run-3.jsonl", 90)
    conn.execute(
        "INSERT INTO runs (id, task_id, trigger, status, queued_at, finished_at, summary, log_path) "
        "VALUES (3, ?, 'manual', 'ok', 0, 1, 'the summary', ?)", (task_id, str(path)))
    housekeeping.prune_run_logs(conn)
    row = conn.execute("SELECT * FROM runs WHERE id = 3").fetchone()
    assert row["summary"] == "the summary" and row["status"] == "ok"
    assert runlog.load(row["log_path"])["state"] == "missing"


def test_retention_days_come_from_the_environment(conn, home, monkeypatch):
    old = make_log("run-1.jsonl", 40)
    monkeypatch.setenv(housekeeping.LOG_DAYS_ENV, "0")  # keep everything
    assert housekeeping.prune_run_logs(conn) == 0 and old.exists()
    monkeypatch.setenv(housekeeping.LOG_DAYS_ENV, "60")
    assert housekeeping.prune_run_logs(conn) == 0 and old.exists()
    monkeypatch.setenv(housekeeping.LOG_DAYS_ENV, "7")
    assert housekeeping.prune_run_logs(conn) == 1
    for bad in ("", "abc", "-3", "1.5"):
        monkeypatch.setenv(housekeeping.LOG_DAYS_ENV, bad)
        assert housekeeping.log_days() == housekeeping.DEFAULT_LOG_DAYS


def test_symlinks_in_the_logs_folder_are_not_followed(conn, home, tmp_path):
    target = tmp_path / "precious.txt"
    target.write_text("keep me")
    old = time.time() - 90 * DAY
    os.utime(target, (old, old))
    (paths.logs_dir() / "run-9.jsonl").symlink_to(target)
    assert housekeeping.prune_run_logs(conn) == 0 and target.exists()


def test_the_daemon_tidies_on_its_first_tick_and_then_hourly(conn, home, monkeypatch):
    old = make_log("run-1.jsonl", 40)
    daemon = scheduler.Daemon()
    calls = []
    real = housekeeping.run
    monkeypatch.setattr(housekeeping, "run", lambda c: calls.append(1) or real(c))
    daemon.tick(conn)
    daemon.tick(conn)
    assert calls == [1] and not old.exists()
    daemon.housekeeping_at -= housekeeping.INTERVAL_SEC + 1
    daemon.tick(conn)
    assert calls == [1, 1]


def test_housekeeping_never_raises(conn, home, monkeypatch, capsys):
    monkeypatch.setattr(housekeeping, "prune_run_logs", lambda c: 1 / 0)
    assert housekeeping.run(conn)["logs_removed"] == 0
    assert "housekeeping" in capsys.readouterr().out


# ---------------------------------------------------------- daemon.log


def run_in_child(home, stdout, code):
    env = {**os.environ, "VIBETRACK_HOME": str(home / "home"), "PYTHONPATH": SRC}
    return subprocess.run([sys.executable, "-c", code], env=env, stdout=stdout, stderr=subprocess.STDOUT,
                          text=True, timeout=60)


def test_daemon_log_is_rotated_when_the_process_writes_to_it(home):
    log = paths.daemon_log_path()
    code = (
        "from vibetrack import housekeeping\n"
        "print('before ' * 50, flush=True)\n"
        "print('rotated', housekeeping.rotate_daemon_log(max_bytes=100), flush=True)\n"
        "print('after', flush=True)\n"
    )
    with open(log, "ab") as handle:
        result = run_in_child(home, handle, code)
    assert result.returncode == 0
    old, new = log.with_name("daemon.log.1").read_text(), log.read_text()
    assert "before" in old and "after" not in old
    assert "rotated True" in new and "after" in new and "before" not in new
    assert (log.stat().st_mode & 0o777) == 0o600


def test_daemon_log_is_left_alone_when_it_is_not_this_process_output(home):
    log = paths.daemon_log_path()
    log.write_text("x" * 500)
    code = "from vibetrack import housekeeping\nprint(housekeeping.rotate_daemon_log(max_bytes=100))\n"
    result = run_in_child(home, subprocess.PIPE, code)
    assert result.stdout.strip() == "False"
    assert log.read_text() == "x" * 500 and not log.with_name("daemon.log.1").exists()


def test_a_small_daemon_log_is_not_rotated(home):
    paths.daemon_log_path().write_text("small")
    assert housekeeping.rotate_daemon_log(max_bytes=100) is False


def test_repeated_errors_are_logged_once_per_window():
    now = [0.0]
    flt = RepeatedErrorFilter(window=60, clock=lambda: now[0])

    def record(message="Exception in ASGI application", error=ValueError("bad")):
        try:
            raise error
        except Exception:
            return logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, message, None, sys.exc_info())

    assert flt.filter(record()) is True
    for _ in range(5):
        now[0] += 3
        assert flt.filter(record()) is False
    assert flt.filter(record(error=ValueError("another"))) is True  # a different error
    plain = logging.LogRecord("uvicorn.error", logging.WARNING, __file__, 1, "no traceback", None, None)
    assert flt.filter(plain) is True
    now[0] += 60
    again = record()
    assert flt.filter(again) is True
    assert "5 identical errors left out" in again.getMessage()


# -------------------------------------------------------------- queries


def test_migration_adds_the_run_time_indexes(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"runs_by_queued", "runs_by_finished"} <= names
    from vibetrack.web import dashboard
    sql = ("SELECT r.id FROM runs r JOIN tasks t ON t.id = r.task_id "
           "WHERE r.queued_at >= ? OR r.finished_at >= ?")
    assert "runs_by_queued" in plan(conn, sql, (1, 1))
    assert hasattr(dashboard, "window_runs")


def test_the_scheduler_tick_does_not_scan_every_run(conn):
    assert "runs_one_active" in plan(conn, scheduler.ACTIVE_SQL)


def test_tick_dispatches_queued_runs_only_and_in_order(conn, home, monkeypatch):
    first, second, third = (add_task(conn, f"t{n}") for n in range(3))
    # each task in a repository of its own, so none waits for another's (repolock.py)
    for task_id, n in ((second, 2), (third, 3)):
        (home / f"repo{n}").mkdir()
        conn.execute("INSERT INTO projects (id, key, name, created_at, allow_no_git) VALUES (?, ?, ?, 0, 1)",
                     (n, f"T{n}", f"Test {n}"))
        conn.execute("INSERT INTO repos (project_id, path) VALUES (?, ?)", (n, str(home / f"repo{n}")))
        conn.execute("UPDATE tasks SET project_id = ? WHERE id = ?", (n, task_id))
    conn.execute("INSERT INTO runs (id, task_id, trigger, status, queued_at) VALUES (5, ?, 'manual', 'queued', 0)", (second,))
    conn.execute("INSERT INTO runs (id, task_id, trigger, status, queued_at) VALUES (4, ?, 'manual', 'queued', 0)", (first,))
    conn.execute("INSERT INTO runs (id, task_id, trigger, status, queued_at) VALUES (6, ?, 'manual', 'running', 0)", (third,))
    daemon = scheduler.Daemon()
    seen = []
    monkeypatch.setattr(daemon, "dispatch", seen.append)
    daemon.tick(conn)
    assert seen == [4, 5]


def test_claim_due_takes_no_write_lock_when_nothing_is_due(conn):
    conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, schedule, next_run_at, created_at, updated_at) "
        "VALUES (1, 'recurring', 't', 'p', 'every 1h', 5000, 0, 0)")
    other = db.connect()
    try:
        other.execute("BEGIN IMMEDIATE")  # someone else holds the write lock
        conn.execute("PRAGMA busy_timeout = 100")
        assert scheduler.claim_due(conn, now=1000) == []  # would fail with "database is locked" if it tried to write
    finally:
        other.execute("ROLLBACK")
        other.close()


def test_run_problems_still_reports_the_latest_finished_run_of_each_task(conn):
    from vibetrack.web import dashboard
    failing, fixed, blocked = (add_task(conn, f"t{n}") for n in range(3))
    rows = [(failing, "ok", None), (failing, "failed", None),
            (fixed, "failed", None), (fixed, "ok", None),
            (blocked, "ok", "blocked")]
    for n, (task_id, status, outcome) in enumerate(rows, start=1):
        conn.execute(
            "INSERT INTO runs (task_id, trigger, status, outcome, queued_at, finished_at) "
            "VALUES (?, 'manual', ?, ?, ?, ?)", (task_id, status, outcome, n, n))
    conn.execute("UPDATE tasks SET status = 'in_progress'")
    found = {item["task_id"]: item["kind"] for item in dashboard.run_problems(conn)}
    assert found == {failing: "failed", blocked: "blocked"}
    assert "tasks" in plan(conn, "SELECT 1 FROM tasks t JOIN runs r ON r.id = (SELECT max(x.id) FROM runs x "
                                 "WHERE x.task_id = t.id AND x.status IN ('ok','failed','timeout'))")


# ---------------------------------------------------------- run page log


def write_events(path, n):
    with open(path, "a") as handle:
        for i in range(n):
            handle.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": f"step {i}"}]}}) + "\n")


def test_unchanged_log_is_not_parsed_again(home, monkeypatch):
    log = paths.logs_dir() / "run-1.jsonl"
    write_events(log, 3)
    reads = []
    real = runlog.read_tail
    monkeypatch.setattr(runlog, "read_tail", lambda *a, **k: reads.append(1) or real(*a, **k))
    first = runlog.load(str(log))
    assert runlog.load(str(log)) is first and len(reads) == 1
    write_events(log, 1)  # the agent wrote something: parsed again
    second = runlog.load(str(log))
    assert len(second["events"]) == 4 and len(reads) == 2


def test_the_log_cache_is_small(home):
    for n in range(runlog.CACHE_SIZE + 3):
        log = paths.logs_dir() / f"run-{n}.jsonl"
        write_events(log, 1)
        runlog.load(str(log))
    assert len(runlog._cache) == runlog.CACHE_SIZE


# --------------------------------------------------------------- uploads


def test_too_many_files_are_refused_without_reading_them_all(conn, home, monkeypatch):
    from vibetrack import attachments
    from vibetrack import session
    app = create_app(PORT)
    client = logged_in(app, f"http://127.0.0.1:{PORT}")
    assert client.get(f"/login?t={session.secret()}", follow_redirects=False).status_code in (302, 303)
    task_id = add_task(conn)
    read = []
    from starlette.datastructures import UploadFile
    real = UploadFile.read

    async def counting(self, size=-1):
        read.append(self.filename)
        return await real(self, size)

    monkeypatch.setattr(UploadFile, "read", counting)
    files = [("files", (f"f{n}.txt", b"data", "text/plain")) for n in range(attachments.MAX_FILES + 10)]
    response = client.post(f"/tasks/{task_id}/attachments", data={"_token": app.state.token},
                           files=files, follow_redirects=False,
                           headers={"Origin": f"http://127.0.0.1:{PORT}", "Sec-Fetch-Site": "same-origin"})
    assert response.status_code != 401
    assert len(read) == attachments.MAX_FILES + 1
    assert store.get_task(conn, task_id) and conn.execute("SELECT count(*) FROM attachments").fetchone()[0] == 0
