"""The scheduling engine end to end, with a fake `claude` binary."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from vibetrack import actors, agents, db, runner, scheduler, store, taskqueue

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    repo = tmp_path / "repo"
    repo.mkdir()
    connection = db.connect()
    connection.execute("INSERT INTO projects (id, key, name, created_at, allow_no_git) VALUES (1, 'T', 'Test', 0, 1)")
    connection.execute("INSERT INTO repos (project_id, path) VALUES (1, ?)", (str(repo),))
    yield connection
    connection.close()


def add_task(conn, prompt="hello", schedule="every 1h", next_run_at=1000, timeout=30, kind="recurring"):
    return conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, schedule, next_run_at, timeout_sec, "
        "created_at, updated_at) VALUES (1, ?, 't', ?, ?, ?, ?, 0, 0)",
        (kind, prompt, schedule, next_run_at, timeout),
    ).lastrowid


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def task_row(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def execute(run_id, stopping=None):
    return runner.execute(run_id, stopping or threading.Event(), runner.Registry())


def test_not_due_yet(conn):
    add_task(conn, next_run_at=2000)
    assert scheduler.claim_due(conn, now=1999) == []


def test_due_task_is_queued_once_and_rescheduled(conn):
    task_id = add_task(conn, next_run_at=1000)
    (run_id,) = scheduler.claim_due(conn, now=1010)
    assert run_row(conn, run_id)["trigger"] == "schedule"
    assert task_row(conn, task_id)["next_run_at"] == 1010 + 3600
    assert scheduler.claim_due(conn, now=1020) == []


def test_many_missed_runs_collapse_into_one_catchup(conn):
    task_id = add_task(conn, schedule="every 1h", next_run_at=1000)
    week_later = 1000 + 7 * 86400
    (run_id,) = scheduler.claim_due(conn, now=week_later)
    assert run_row(conn, run_id)["trigger"] == "catchup"
    assert run_row(conn, run_id)["scheduled_for"] == 1000
    assert task_row(conn, task_id)["next_run_at"] == week_later + 3600
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_slot_is_dropped_while_previous_run_is_active(conn):
    task_id = add_task(conn, next_run_at=1000)
    scheduler.claim_due(conn, now=1000)
    assert scheduler.claim_due(conn, now=1000 + 3600) == []
    assert task_row(conn, task_id)["next_run_at"] == 1000 + 7200
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_disabled_and_one_off_tasks_are_not_scheduled(conn):
    off = add_task(conn)
    conn.execute("UPDATE tasks SET enabled = 0 WHERE id = ?", (off,))
    add_task(conn, kind="once", schedule=None, next_run_at=None)
    assert scheduler.claim_due(conn, now=5000) == []


@pytest.mark.parametrize(("prompt", "outcome", "column"), [
    ("say hi", "ok", "review"),
    ("FAIL", "failed", "review"),
])
def test_one_off_run_moves_the_task(conn, prompt, outcome, column):
    task_id = add_task(conn, prompt=prompt, kind="once", schedule=None, next_run_at=None)
    run_id = store.run_now(conn, task_id)
    assert task_row(conn, task_id)["status"] == "in_progress"
    with pytest.raises(store.Invalid, match="before moving it"):
        store.move_task(conn, task_id, "in_progress", "canceled")
    assert execute(run_id) == outcome
    assert task_row(conn, task_id)["status"] == column


def test_a_task_with_an_open_dependency_does_not_start_until_it_is_closed(conn):
    first = add_task(conn, prompt="say hi", kind="once", schedule=None, next_run_at=None)
    waits = add_task(conn, prompt="say bye", kind="once", schedule=None, next_run_at=None)
    store.set_status(conn, first, "backlog")
    store.add_dependency(conn, waits, first)
    # neither the queue nor Run start it
    daemon = scheduler.Daemon(tick_sec=1, workers=2)
    daemon.tick(conn)
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert task_row(conn, waits)["status"] == "todo"
    entry = taskqueue.plan(conn, 2)["entries"][0]
    assert taskqueue.describe(entry) == f"Waits: T-{first}"
    with pytest.raises(store.Invalid, match=f"T-{waits} waits for T-{first}"):
        store.run_now(conn, waits)
    # the dependency is done: the queue takes the task and its agent runs it
    run_id = store.run_now(conn, first)
    assert execute(run_id) == "ok"
    store.set_status(conn, first, "done")
    (queued,) = taskqueue.claim(conn, workers=2)
    assert run_row(conn, queued)["task_id"] == waits
    assert execute(queued) == "ok"
    assert run_row(conn, queued)["summary"] == "done: say bye"
    assert task_row(conn, waits)["status"] == "review"
    daemon.pool.shutdown(wait=True)


def test_a_task_assigned_to_a_person_never_enters_the_queue(conn):
    person = store.create_person(conn, "Ann", "ann@example.com")
    task_id = add_task(conn, prompt="say hi", kind="once", schedule=None, next_run_at=None)
    store.set_task_assignee(conn, task_id, person)
    assert task_row(conn, task_id)["agent_id"] is None
    # neither the scheduler's tick, nor the queue, nor Run, nor moving the card start it
    daemon = scheduler.Daemon(tick_sec=1, workers=2)
    daemon.tick(conn)
    assert taskqueue.claim(conn, workers=2) == []
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert task_row(conn, task_id)["status"] == "todo"
    entry = taskqueue.plan(conn, 2)["entries"][0]
    assert (entry["reason"], entry["position"]) == ("person", None)
    assert taskqueue.describe(entry) == "Assigned to Ann: moves by hand"
    with pytest.raises(store.Invalid, match="assigned to Ann, a person"):
        store.run_now(conn, task_id)
    assert store.dispatch(conn, task_id, resume=False) is None
    # the person moves it by hand: In progress starts nothing
    assert store.move_task(conn, task_id, "todo", "in_progress") is None
    assert task_row(conn, task_id)["status"] == "in_progress"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    # back on an agent: the queue takes it and the agent runs it
    store.move_task(conn, task_id, "in_progress", "todo")
    store.set_task_assignee(conn, task_id, conn.execute(
        "SELECT actor_id FROM agents WHERE is_default = 1").fetchone()[0])
    assert task_row(conn, task_id)["assignee_id"] is None  # the default agent: follows the project
    (queued,) = taskqueue.claim(conn, workers=2)
    assert run_row(conn, queued)["task_id"] == task_id
    assert execute(queued) == "ok"
    assert task_row(conn, task_id)["status"] == "review"
    daemon.pool.shutdown(wait=True)


def test_the_scheduler_skips_a_recurring_task_of_a_person(conn):
    # store.py refuses a person on a recurring task; the scheduler keeps the rule anyway
    person = store.create_person(conn, "Ann")
    task_id = add_task(conn, next_run_at=1000)
    conn.execute("UPDATE tasks SET assignee_id = ? WHERE id = ?", (person, task_id))
    assert scheduler.claim_due(conn, now=1010) == []
    conn.execute("UPDATE tasks SET assignee_id = NULL WHERE id = ?", (task_id,))
    assert len(scheduler.claim_due(conn, now=1010)) == 1


def test_successful_run(conn):
    task_id = add_task(conn, prompt="say hi")
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "ok"
    run = run_row(conn, run_id)
    assert run["summary"] == "done: say hi"
    assert run["cost_usd"] == 0.01
    assert run["exit_code"] == 0
    assert run["session_id"]
    assert Path(run["log_path"]).read_text().count("\n") == 2


def test_failed_run_is_retried_with_backoff_then_given_up(conn):
    task_id = add_task(conn, prompt="FAIL", next_run_at=db.now() - 1)
    (run_id,) = scheduler.claim_due(conn)
    for attempt in (1, 2, 3):
        assert execute(run_id) == "failed"
        assert "boom" in run_row(conn, run_id)["error"]
        task = task_row(conn, task_id)
        if attempt == runner.MAX_ATTEMPTS:
            assert task["retry_at"] is None
            break
        assert task["retry_attempt"] == attempt + 1
        assert scheduler.claim_due(conn, now=task["retry_at"] - 1) == []
        (run_id,) = scheduler.claim_due(conn, now=task["retry_at"])
        assert run_row(conn, run_id)["trigger"] == "retry"
        assert run_row(conn, run_id)["attempt"] == attempt + 1


def test_manual_failure_is_not_retried(conn):
    task_id = add_task(conn, prompt="FAIL", next_run_at=10**10)
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "failed"
    assert task_row(conn, task_id)["retry_at"] is None


def test_timeout_kills_the_run_and_is_not_retried(conn):
    task_id = add_task(conn, prompt="SLEEP", timeout=1, next_run_at=1000)
    (run_id,) = scheduler.claim_due(conn, now=1000)
    started = time.time()
    assert execute(run_id) == "timeout"
    assert time.time() - started < 15
    assert task_row(conn, task_id)["retry_at"] is None


def test_missing_repo_fails_cleanly(conn):
    task_id = add_task(conn)
    conn.execute("UPDATE repos SET path = '/nonexistent/vibetrack-repo'")
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "failed"
    assert "repository not found" in run_row(conn, run_id)["error"]


def test_second_active_run_is_refused(conn):
    task_id = add_task(conn)
    assert db.queue_run(conn, task_id, "manual") is not None
    assert db.queue_run(conn, task_id, "manual") is None


def test_recover_closes_stale_runs_and_continues_them(conn):
    add_task(conn, next_run_at=1000)
    (run_id,) = scheduler.claim_due(conn, now=1000)
    conn.execute("UPDATE runs SET status = 'running', pid = 999999 WHERE id = ?", (run_id,))
    assert scheduler.recover(conn) == 1
    run = run_row(conn, run_id)
    assert run["status"] == "interrupted"
    follow = conn.execute("SELECT * FROM runs WHERE id > ?", (run_id,)).fetchone()
    assert (follow["status"], follow["trigger"], follow["attempt"]) == ("queued", "retry", 1)
    assert follow["resume_session"] == run["session_id"]


def test_daemon_runs_a_due_task_and_stops_on_sigterm(conn, tmp_path):
    task_id = add_task(conn, prompt="from daemon", next_run_at=1)
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src"),
           "VIBETRACK_PARENT_PID": str(os.getpid())}  # it ends if this test is cut off
    daemon = subprocess.Popen([sys.executable, "-m", "vibetrack", "daemon"], env=env)
    try:
        deadline = time.time() + 20
        status = None
        while time.time() < deadline and status != "ok":
            row = conn.execute(
                "SELECT status FROM runs WHERE task_id = ? ORDER BY id DESC", (task_id,)
            ).fetchone()
            status = row and row["status"]
            time.sleep(0.2)
        assert status == "ok"
        assert db.get_meta(conn, "daemon_heartbeat")
    finally:
        daemon.terminate()
        assert daemon.wait(timeout=20) == 0


def test_every_row_gets_a_unique_uuid(conn):
    import uuid

    first, second = add_task(conn), add_task(conn)
    run_id = db.queue_run(conn, first, "manual")
    uids = [task_row(conn, first)["uid"], task_row(conn, second)["uid"], run_row(conn, run_id)["uid"]]
    uids += [r["uid"] for r in conn.execute("SELECT uid FROM projects UNION ALL SELECT uid FROM repos")]
    assert len(set(uids)) == len(uids)
    for uid in uids:
        assert uuid.UUID(uid).version == 4 and str(uuid.UUID(uid)) == uid


def test_agent_verdict_is_split_from_the_summary():
    split = runner.split_verdict
    assert split("All good.\n\nRESULT: DONE") == ("done", "All good.")
    assert split("No access.\n`RESULT: BLOCKED`\n") == ("blocked", "No access.")
    assert split("**result: blocked**") == ("blocked", "")
    assert split("The RESULT: DONE line is mentioned mid text.\nMore.") == (
        None, "The RESULT: DONE line is mentioned mid text.\nMore.")
    assert split(None) == (None, None)


def test_blocked_run_moves_a_one_off_task_to_blocked_with_the_agents_words(conn):
    task_id = add_task(conn, prompt="BLOCKED", kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "ok"
    run = run_row(conn, run_id)
    assert run["outcome"] == "blocked" and "RESULT" not in run["summary"]
    task = task_row(conn, task_id)
    assert task["status"] == "blocked"
    assert task["blocked_reason"] == run["summary"] and "No access to **Ahrefs**" in task["blocked_reason"]


def test_done_verdict_sends_a_one_off_task_to_review(conn):
    task_id = add_task(conn, prompt="VERDICT", kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "ok"
    assert run_row(conn, run_id)["outcome"] == "done"
    assert run_row(conn, run_id)["summary"] == "done: VERDICT"
    assert task_row(conn, task_id)["status"] == "review"


def test_attached_files_reach_the_agent(conn):
    from vibetrack import attachments, mcp_server, store

    task_id = add_task(conn, prompt="look at the picture", kind="once", schedule=None, next_run_at=None)
    store.add_attachment(conn, task_id, "shot.png", b"\x89PNG\r\n\x1a\n....")
    (row,) = attachments.rows(conn, task_id)
    path = str(attachments.file_path(row))

    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "ok"
    summary = run_row(conn, run_id)["summary"]  # the fake claude echoes its prompt
    assert "look at the picture" in summary and path in summary

    assert mcp_server.get_task(conn, str(task_id))["attachments"] == [
        {"name": "shot.png", "path": path, "image": True, "archived": False}
    ]
    assert attachments.prompt_note(conn, add_task(conn)) == ""


def test_resumed_run_continues_the_same_session(conn, tmp_path, monkeypatch):
    import re
    from vibetrack import agents

    session = "0b0e6f0e-1111-4222-8333-444455556666"
    task_id = add_task(conn, prompt="finish it", kind="once", schedule=None, next_run_at=None)
    repo = conn.execute("SELECT path FROM repos").fetchone()[0]

    # a session Claude Code does not have for this folder: a fresh agent starts
    run_id = db.queue_run(conn, task_id, "manual")
    conn.execute("UPDATE runs SET resume_session = ? WHERE id = ?", (session, run_id))
    assert execute(run_id) == "ok"
    assert run_row(conn, run_id)["session_id"] != session
    assert run_row(conn, run_id)["summary"] == "done: finish it"

    # now the session file exists where Claude Code keeps it
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(repo).resolve()))
    folder = tmp_path / "cfg" / "projects" / slug
    folder.mkdir(parents=True)
    (folder / f"{session}.jsonl").write_text("{}\n")
    assert agents.session_exists(session, repo)

    run_id = db.queue_run(conn, task_id, "manual")
    conn.execute("UPDATE runs SET resume_session = ? WHERE id = ?", (session, run_id))
    assert execute(run_id) == "ok"
    run = run_row(conn, run_id)
    assert run["session_id"] == session and "Continue this task" in run["summary"]
    assert task_row(conn, task_id)["claimed_session"] == session
    cmd = runner.build_command("claude", task_row(conn, task_id), session, [], None, True)
    assert cmd[cmd.index("--resume") + 1] == session and "--session-id" not in cmd


def test_interrupted_one_off_run_continues_in_the_same_session(conn):
    task_id = add_task(conn, prompt="SLEEP", kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    run_id = db.queue_run(conn, task_id, "manual")
    stopping = threading.Event()
    threading.Timer(1.0, stopping.set).start()
    registry = runner.Registry()
    threading.Timer(1.2, registry.kill_all).start()
    assert runner.execute(run_id, stopping, registry) == "interrupted"

    first = run_row(conn, run_id)
    follow = conn.execute("SELECT * FROM runs WHERE id > ?", (run_id,)).fetchone()
    assert follow["status"] == "queued" and follow["resume_session"] == first["session_id"]
    assert task_row(conn, task_id)["status"] == "in_progress"  # still being worked on

    # the scheduler keeps dying: after MAX_CONTINUATIONS the task goes to
    # Backlog (To do would have the queue start it again and again)
    current = follow
    for _ in range(runner.MAX_CONTINUATIONS):
        conn.execute("UPDATE runs SET status = 'running', session_id = 'sid' WHERE id = ?", (current["id"],))
        runner.finish(conn, run_row(conn, current["id"]), task_row(conn, task_id), "interrupted", error="x")
        current = conn.execute("SELECT * FROM runs WHERE id > ? ORDER BY id", (current["id"],)).fetchone()
        if current is None:
            break
    assert current is None
    assert task_row(conn, task_id)["status"] == "backlog"


def finished_task(conn, prompt, **fields):
    task_id = add_task(conn, prompt=prompt, kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    run_id = db.queue_run(conn, task_id, "manual")
    return task_id, execute(run_id), run_row(conn, run_id)


def test_the_outcome_of_a_run_picks_the_status_of_a_one_off_task(conn):
    # the agent reported it cannot go on: Blocked, with its words as the reason
    task_id, status, run = finished_task(conn, "BLOCKED")
    assert (status, run["outcome"]) == ("ok", "blocked")
    assert task_row(conn, task_id)["status"] == "blocked" and task_row(conn, task_id)["blocked_reason"]
    # done, or no verdict at all: Review, no reason kept
    for prompt in ("VERDICT", "plain"):
        task_id, status, run = finished_task(conn, prompt)
        assert status == "ok" and task_row(conn, task_id)["status"] == "review"
        assert task_row(conn, task_id)["blocked_reason"] is None
    # a failed run is the run's fault, not a question for anyone: Review as before
    task_id, status, run = finished_task(conn, "FAIL")
    assert (status, run["outcome"]) == ("failed", None)
    assert (task_row(conn, task_id)["status"], task_row(conn, task_id)["blocked_reason"]) == ("review", None)


def test_a_blocked_run_of_a_recurring_task_changes_no_status(conn):
    task_id = add_task(conn, prompt="BLOCKED")
    run_id = db.queue_run(conn, task_id, "manual")
    assert execute(run_id) == "ok" and run_row(conn, run_id)["outcome"] == "blocked"
    assert task_row(conn, task_id)["status"] == "todo" and task_row(conn, task_id)["blocked_reason"] is None


def test_a_run_that_stopped_without_a_word_and_changed_nothing_waits_in_review_not_blocked(conn):
    # `settle_empty` marks it blocked on its own; the agent asked nobody anything
    task_id = add_task(conn, prompt="x", kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    run_id = db.queue_run(conn, task_id, "manual")
    run, task = run_row(conn, run_id), task_row(conn, task_id)
    runner.finish(conn, run, task, "ok", summary="nothing", outcome="blocked", said_blocked=False)
    assert task_row(conn, task_id)["status"] == "review" and task_row(conn, task_id)["blocked_reason"] is None


# ------------------------------------- who wrote a comment decides what an agent is told


def test_the_resume_note_is_the_last_note_of_an_agent_not_of_a_person_or_the_system(conn):
    task_id = add_task(conn, kind="once", schedule=None, next_run_at=None)
    conn.execute("UPDATE tasks SET claimed_session = 'terminal', claimed_at = 1 WHERE id = ?", (task_id,))
    task = task_row(conn, task_id)
    assert store.interactive_note(conn, task) is None  # nobody has written yet
    agent = agents.default(conn)["actor_id"]
    store.add_comment(conn, task_id, "Did the header, the footer is left.", agent)
    store.add_comment(conn, task_id, "Please also fix the footer.", actors.owner_id(conn))
    store.add_comment(conn, task_id, "stopped", actors.system_id(conn))
    store.add_comment(conn, task_id, store.CREATED_NOTE, agent)
    assert store.interactive_note(conn, task) == "Did the header, the footer is left."
    # a VibeTrack run, not a session, was the last to work on it: no note
    conn.execute("UPDATE tasks SET claimed_session = NULL, claimed_at = NULL WHERE id = ?", (task_id,))
    assert store.interactive_note(conn, task_row(conn, task_id)) is None


def test_pending_replies_are_what_people_wrote_and_nobody_else(conn):
    task_id = add_task(conn, kind="once", schedule=None, next_run_at=None)
    ann = store.create_person(conn, "Ann")
    owner, agent, system = actors.owner_id(conn), agents.default(conn)["actor_id"], actors.system_id(conn)
    for actor_id, body in ((owner, "one"), (agent, "from the agent"), (ann, "two"), (system, "stopped")):
        store.add_comment(conn, task_id, body, actor_id)
    assert [n["body"] for n in store.new_notes(conn, task_id)] == ["one", "two"]
    # moving the card back to In progress sends them as the run's message and marks them sent
    run_id = store.dispatch(conn, task_id, resume=False, with_notes=True)
    assert run_row(conn, run_id)["message"] == "one\n\ntwo"
    assert [n["body"] for n in store.new_notes(conn, task_id)] == []
    assert [r[0] for r in conn.execute("SELECT body FROM comments WHERE sent_run_id = ? ORDER BY id", (run_id,))] == [
        "one", "two"]
    # a reply sent to the agent is signed by the owner and marked sent
    conn.execute("UPDATE runs SET status = 'ok', started_at = 1, finished_at = 5 WHERE id = ?", (run_id,))
    sent_id = store.send_to_agent(conn, task_id, "three")
    sent = conn.execute("SELECT actor_id, author, sent_run_id FROM comments WHERE body = 'three'").fetchone()
    assert tuple(sent) == (owner, "You", sent_id)
    # a note written after the run ended is pending for the next one
    store.add_comment(conn, task_id, "four", ann)
    assert [n["body"] for n in store.new_notes(conn, task_id)] == ["four"]


# ------------------------------------------------------------ agent reviewers


def review_setup(conn, monkeypatch, verdict):
    """A one-off task in Review whose reviewer is an agent; the fake claude gives `verdict`."""
    if verdict:
        monkeypatch.setenv("FAKE_CLAUDE_VERDICT", verdict)
    reviewer = store.create_agent(conn, "Reviewer")
    actor = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (reviewer,)).fetchone()[0]
    task_id = store.create_task(conn, 1, "Write one", "Write the word one", reviewer_id=actor)
    worked = store.run_now(conn, task_id)
    assert execute(worked) == "ok"
    return task_id, reviewer, worked


def test_an_agent_reviewer_approves_in_its_own_run(conn, monkeypatch, tmp_path):
    seen = tmp_path / "prompts.jsonl"
    task_id, reviewer, worked = review_setup(conn, monkeypatch, "approve: all good")
    monkeypatch.setenv("FAKE_CLAUDE_TIMES", str(seen))
    assert task_row(conn, task_id)["status"] == "review"
    review_run = conn.execute("SELECT * FROM runs WHERE task_id = ? AND trigger = 'review'", (task_id,)).fetchone()
    assert (review_run["status"], review_run["agent_id"]) == ("queued", reviewer)
    assert execute(review_run["id"]) == "ok"
    verdict = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (task_id,)).fetchone()
    assert (verdict["verdict"], verdict["body"], verdict["run_id"], verdict["reviewer_name"]) == (
        "approve", "all good", review_run["id"], "Reviewer")
    assert task_row(conn, task_id)["status"] == "done"
    # the reviewer got the task, the work's result and how to answer
    prompt = json.loads(seen.read_text().splitlines()[-1])["prompt"]
    assert "You are the reviewer of VibeTrack task T-" in prompt and "review_task" in prompt
    assert "Write the word one" in prompt and "done: Write the word one" in prompt


def test_an_agent_reviewer_requests_changes_and_the_worker_continues(conn, monkeypatch):
    task_id, reviewer, worked = review_setup(conn, monkeypatch, "request_changes: Also write two")
    review_run = conn.execute("SELECT id FROM runs WHERE task_id = ? AND trigger = 'review'", (task_id,)).fetchone()
    assert execute(review_run["id"]) == "ok"
    verdict = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (task_id,)).fetchone()
    assert verdict["verdict"] == "request_changes" and verdict["sent_run_id"] is not None
    sent = run_row(conn, verdict["sent_run_id"])
    assert (sent["trigger"], sent["status"]) == ("manual", "queued")
    assert "Also write two" in sent["message"] and "agent Reviewer" in sent["message"]
    assert task_row(conn, task_id)["status"] == "in_progress"
    # the worker's run goes back to Review, and the reviewer looks again
    monkeypatch.setenv("FAKE_CLAUDE_VERDICT", "approve")
    assert execute(sent["id"]) == "ok"
    assert task_row(conn, task_id)["status"] == "review"
    again = conn.execute("SELECT id FROM runs WHERE task_id = ? AND trigger = 'review' AND status = 'queued'",
                         (task_id,)).fetchone()
    assert execute(again["id"]) == "ok"
    assert task_row(conn, task_id)["status"] == "done"
    assert [r["verdict"] for r in conn.execute("SELECT verdict FROM reviews ORDER BY id")] == [
        "request_changes", "approve"]


def test_a_review_run_without_a_verdict_leaves_the_task_in_review(conn, monkeypatch):
    task_id, reviewer, worked = review_setup(conn, monkeypatch, None)
    review_run = conn.execute("SELECT id FROM runs WHERE task_id = ? AND trigger = 'review'", (task_id,)).fetchone()
    assert execute(review_run["id"]) == "ok"
    assert task_row(conn, task_id)["status"] == "review"
    assert conn.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0
    assert "ended without a verdict" in conn.execute(
        "SELECT body FROM comments WHERE task_id = ?", (task_id,)).fetchone()["body"]
