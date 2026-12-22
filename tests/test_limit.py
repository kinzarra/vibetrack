"""A run that stops on the subscription's usage limit is not a failure: its
task stays In progress and continues by itself after the reset.

Real git in temporary repositories and the fake `claude` of tests/fake_claude.py
(FAKE_CLAUDE_LIMIT makes it print a limit error; a prompt with WRITE makes it
leave a file in the worktree). The real `claude` is never started."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import logged_in

from vibetrack import db, runner, scheduler, store, taskqueue, usage
from vibetrack.web import dashboard, views
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
BASE = "http://127.0.0.1:7878"
ALIVE = {"alive": True, "heartbeat": 0}


def git(folder, *args) -> str:
    done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "--quiet", "-b", "main")
    (path / "app.py").write_text("print('hello')\n")
    git(path, "add", "-A")
    git(path, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "first")
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    return tmp_path


@pytest.fixture
def conn(env):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def repo(env):
    return make_repo(env / "repo")


@pytest.fixture
def client(env):
    return logged_in(create_app(7878), BASE)


def execute(run_id):
    return runner.execute(run_id, threading.Event(), runner.Registry())


def run_of(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def task_of(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def keep_session(root: Path, session: str) -> None:
    """The session file Claude Code leaves for a folder (see agents.session_exists)."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root.resolve()))
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text("{}\n")


def hit_limit(conn, repo, monkeypatch, until, prompt="WRITE it", kind_error=None):
    """A task whose first run is stopped by the usage limit. Returns (task, run id)."""
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Change", prompt)
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", kind_error or f"Claude AI usage limit reached|{until}")
    run_id = store.run_now(conn, task)
    assert execute(run_id) == "limited"
    monkeypatch.delenv("FAKE_CLAUDE_LIMIT")  # the limit has reset
    return task, run_id


# ----------------------------------------------------- a limit is not a failure


def test_a_run_that_hits_the_limit_is_limited_and_its_task_stays_in_progress(conn, repo, monkeypatch):
    until = db.now() + 3600
    task, run_id = hit_limit(conn, repo, monkeypatch, until)
    run = run_of(conn, run_id)
    assert (run["status"], run["limit_until"], run["exit_code"]) == ("limited", until, 1)
    assert "usage limit" in run["error"]
    assert task_of(conn, task)["status"] == "in_progress"  # not Review
    assert run["worktree"] and (Path(run["worktree"]) / "agent.txt").exists()  # the work stays
    # Home shows no failure and no stuck task for it
    kinds = [row["kind"] for row in dashboard.attention(conn, db.now(), ALIVE)["rows"]]
    assert kinds == ["limit"]


def test_other_errors_still_fail(conn, repo, monkeypatch):
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Change", "FAIL it")
    run_id = store.run_now(conn, task)
    assert execute(run_id) == "failed"
    assert task_of(conn, task)["status"] == "review"


def test_a_recurring_task_keeps_its_attempts_when_the_limit_stops_it(conn, repo, monkeypatch):
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, schedule, next_run_at, timeout_sec, created_at, updated_at) "
        "VALUES (?, 'recurring', 'r', 'WRITE it', 'every 1h', 1000, 30, 0, 0)", (project,)).lastrowid
    until = db.now() + 3600
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", f"Claude AI usage limit reached|{until}")
    (run_id,) = scheduler.claim_due(conn, now=db.now())
    assert execute(run_id) == "limited"
    task = task_of(conn, task_id)
    # tried again at the reset, with the attempt it had: no retry was spent
    assert (task["retry_at"], task["retry_attempt"]) == (until, 1)
    conn.execute("UPDATE tasks SET next_run_at = 10000000000 WHERE id = ?", (task_id,))
    (retry,) = scheduler.claim_due(conn, now=until + 1)
    assert (run_of(conn, retry)["trigger"], run_of(conn, retry)["attempt"]) == ("retry", 1)
    # the limit still holds: waits for the next reset, still with attempt 1
    assert execute(retry) == "limited"
    assert task_of(conn, task_id)["retry_attempt"] == 1
    conn.execute("UPDATE tasks SET retry_at = ? WHERE id = ?", (db.now() - 1, task_id))
    (retry,) = scheduler.claim_due(conn)
    # a failure that is not the limit spends one, as before
    monkeypatch.delenv("FAKE_CLAUDE_LIMIT")
    conn.execute("UPDATE tasks SET prompt = 'FAIL it' WHERE id = ?", (task_id,))
    assert execute(retry) == "failed"
    assert task_of(conn, task_id)["retry_attempt"] == 2


def test_a_manual_run_of_a_recurring_task_is_not_retried_after_the_limit(conn, repo, monkeypatch):
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, schedule, next_run_at, created_at, updated_at) "
        "VALUES (?, 'recurring', 'r', 'hi', 'every 1h', 10000000000, 0, 0)", (project,)).lastrowid
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", "You've hit your limit")
    assert execute(store.run_now(conn, task_id)) == "limited"
    assert task_of(conn, task_id)["retry_at"] is None


# ----------------------------------------------------------- when it resets


def test_the_reset_comes_from_the_error_then_the_usage_seen_then_an_hour(conn):
    now = db.now()
    assert taskqueue.limit_until(conn, f"Claude AI usage limit reached|{now + 900}", now) == now + 900
    assert taskqueue.limit_until(conn, "You've hit your limit", now) == now + taskqueue.LIMIT_PAUSE_SEC
    usage.save(conn, {"windows": {"five_hour": {"utilization": 1.0, "resets_at": now + 600, "status": "rejected"}}})
    assert taskqueue.limit_until(conn, "You've hit your limit", now) == now + 600


def test_a_reset_time_of_day_is_read_in_the_zone_the_error_names(conn):
    tz = ZoneInfo("Asia/Nicosia")
    at = int(datetime(2026, 12, 1, 17, 25, tzinfo=tz).timestamp())
    error = "You've hit your 5-hour limit · resets 8:50pm (Asia/Nicosia)"
    assert taskqueue.reset_time(error, at) == int(datetime(2026, 12, 1, 20, 50, tzinfo=tz).timestamp())
    # a time that already passed today means tomorrow
    late = int(datetime(2026, 12, 1, 21, 0, tzinfo=tz).timestamp())
    assert taskqueue.reset_time(error, late) == int((datetime(2026, 12, 1, 20, 50, tzinfo=tz) + timedelta(days=1)).timestamp())
    assert taskqueue.reset_time("resets 12am (Asia/Nicosia)", at) == int(datetime(2026, 12, 2, 0, 0, tzinfo=tz).timestamp())
    # no zone, an unknown zone or nonsense: no guess
    for text in ("resets 6pm", "resets 8:50pm (Not/AZone)", "resets 13pm (Asia/Nicosia)", "resets 3:99pm (Asia/Nicosia)", None, ""):
        assert taskqueue.reset_time(text, at) is None
    assert taskqueue.limit_until(conn, error, at) == taskqueue.reset_time(error, at)


def test_the_pause_follows_a_limited_run_and_ends_with_its_reset(conn, repo, monkeypatch):
    until = db.now() + 3600
    task, run_id = hit_limit(conn, repo, monkeypatch, until)
    assert taskqueue.limit_pause(conn)["until"] == until
    assert taskqueue.limit_pause(conn, until + 1) is None


# --------------------------------------------------------------- continuing


def test_after_the_reset_the_same_session_continues_in_the_same_worktree(conn, repo, env, monkeypatch):
    until = db.now() + 3600
    task, first = hit_limit(conn, repo, monkeypatch, until)
    one = run_of(conn, first)
    keep_session(Path(one["worktree"]), one["session_id"])  # what Claude Code leaves behind

    assert taskqueue.continue_limited(conn, 4, now=until - 1) == []  # not yet
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    queued = run_of(conn, second)
    assert (queued["trigger"], queued["resume_session"]) == ("limit", one["session_id"])
    assert task_of(conn, task)["status"] == "in_progress"

    seen = env / "seen.jsonl"
    argv = env / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_TIMES", str(seen))
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv))
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["session_id"] == one["session_id"]
    assert (two["worktree"], two["branch"], two["base_commit"]) == (one["worktree"], one["branch"], one["base_commit"])
    args = json.loads(argv.read_text())
    assert args[args.index("--resume") + 1] == one["session_id"]
    assert json.loads(seen.read_text().splitlines()[-1])["prompt"] == runner.LIMIT_RESUME_NOTE.strip()
    assert "limit has been reset" in runner.LIMIT_RESUME_NOTE
    assert task_of(conn, task)["status"] == "review"  # finished: now a person looks
    assert taskqueue.continue_limited(conn, 4, now=until + 99) == []  # nothing waits any more


def test_a_session_that_cannot_be_continued_starts_a_new_agent_in_the_same_worktree(conn, repo, env, monkeypatch):
    until = db.now() + 3600
    task, first = hit_limit(conn, repo, monkeypatch, until)  # no session file is kept
    one = run_of(conn, first)
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)

    seen = env / "seen.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_TIMES", str(seen))
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["session_id"] != one["session_id"]  # a new agent
    assert (two["worktree"], two["branch"]) == (one["worktree"], one["branch"])  # in the same worktree
    prompt = json.loads(seen.read_text().splitlines()[-1])["prompt"]
    assert prompt.startswith("WRITE it")  # the task's prompt
    assert "git status" in prompt and "git diff --stat" in prompt  # and a note about the partial work
    assert len((Path(one["worktree"]) / "agent.txt").read_text().splitlines()) == 2  # the first run's file is there
    assert len(list(Path(one["worktree"]).parent.iterdir())) == 1


def test_a_worktree_that_is_gone_is_checked_out_again_from_its_branch(conn, repo, monkeypatch):
    from vibetrack import housekeeping

    until = db.now() + 3600
    task, first = hit_limit(conn, repo, monkeypatch, until)
    one = run_of(conn, first)
    # the work is committed on the branch, then housekeeping removes the folder
    assert housekeeping.prune_worktrees(conn, now=db.now() + 40 * 86400, days=14) == 1
    assert not Path(one["worktree"]).exists()
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["worktree"] == one["worktree"]
    assert len((Path(two["worktree"]) / "agent.txt").read_text().splitlines()) == 2


def test_a_run_that_hits_the_limit_again_waits_for_the_next_reset(conn, repo, monkeypatch):
    until = db.now() + 3600
    task, first = hit_limit(conn, repo, monkeypatch, until)
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    again = db.now() + 7200
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", f"Claude AI usage limit reached|{again}")
    assert execute(second) == "limited"
    assert task_of(conn, task)["status"] == "in_progress"
    assert taskqueue.waiting_until(conn) == {task: again}
    assert taskqueue.continue_limited(conn, 4, now=until + 2) == []


def test_a_task_a_person_moved_is_not_continued(conn, repo, monkeypatch):
    until = db.now() + 3600
    task, _ = hit_limit(conn, repo, monkeypatch, until)
    store.set_status(conn, task, "backlog")
    assert taskqueue.waiting(conn) == []
    assert taskqueue.continue_limited(conn, 4, now=until + 1) == []


# ---------------------------------------------- order, workers, agents, folders


def limited(conn, project, title, at, until, agent=None, session="s"):
    """A one-off task whose last run stopped on the limit `at` (without running anything)."""
    task = store.create_task(conn, project, title, "do it", agent_id=agent, status="in_progress")
    run_id = db.queue_run(conn, task, "manual")
    conn.execute(
        "UPDATE runs SET status = 'limited', started_at = ?, finished_at = ?, limit_until = ?, session_id = ?, "
        "error = 'You''ve hit your limit' WHERE id = ?", (at - 5, at, until, f"{session}-{task}", run_id))
    return task


def project(conn, env, key, folders=None):
    paths = []
    for name in folders or [key.lower()]:
        folder = env / name
        folder.mkdir(exist_ok=True)
        paths.append(str(folder))
    return store.create_project(conn, key, key, paths)


def active(conn):
    return [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM runs WHERE status IN ('queued', 'running') ORDER BY id")]


def test_tasks_continue_in_the_order_they_stopped_two_per_tick(conn, env):
    now = db.now()
    tasks = []
    for index, key in enumerate(("AA", "BB", "CC", "DD", "EE")):
        agent = store.create_agent(conn, f"Agent {key}")
        # the later the index, the earlier it stopped: the order is by when, not by id
        tasks.append(limited(conn, project(conn, env, key), key, at=now - 100 * index, until=now + 10, agent=agent))
    by_time = list(reversed(tasks))
    assert taskqueue.continue_limited(conn, 10, now=now + 11) and active(conn) == by_time[:2]
    assert len(taskqueue.continue_limited(conn, 10, now=now + 12)) == 2 and active(conn) == by_time[:4]
    assert len(taskqueue.continue_limited(conn, 10, now=now + 13)) == 1 and active(conn) == by_time
    assert taskqueue.continue_limited(conn, 10, now=now + 14) == []


def test_high_usage_slows_it_to_one_per_tick(conn, env):
    now = db.now()
    for key in ("AA", "BB", "CC"):
        limited(conn, project(conn, env, key), key, at=now - 50, until=now + 10, agent=store.create_agent(conn, key))
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.85, "resets_at": now + 3600}}})
    assert len(taskqueue.continue_limited(conn, 10, now=now + 11)) == 1


def test_no_more_tasks_continue_than_there_are_free_workers(conn, env):
    now = db.now()
    for key in ("AA", "BB"):
        limited(conn, project(conn, env, key), key, at=now - 50, until=now + 10, agent=store.create_agent(conn, key))
    assert len(taskqueue.continue_limited(conn, 1, now=now + 11)) == 1  # one worker: one task
    assert taskqueue.continue_limited(conn, 1, now=now + 12) == []  # and it is busy
    assert len(taskqueue.continue_limited(conn, 2, now=now + 12)) == 1


def test_an_agent_takes_one_task_at_a_time_and_a_busy_folder_waits(conn, env):
    now = db.now()
    agent = store.create_agent(conn, "Solo")
    shared = project(conn, env, "AA")
    first = limited(conn, shared, "first", at=now - 90, until=now + 10, agent=agent)
    second = limited(conn, shared, "second", at=now - 80, until=now + 10, agent=agent)  # same agent: waits
    assert taskqueue.continue_limited(conn, 10, now=now + 11) != [] and active(conn) == [first]
    assert taskqueue.continue_limited(conn, 10, now=now + 12) == []
    conn.execute("UPDATE runs SET status = 'ok' WHERE task_id = ?", (first,))
    assert len(taskqueue.continue_limited(conn, 10, now=now + 13)) == 1 and active(conn) == [second]


def test_a_task_waits_for_a_folder_another_run_changes_in_place(conn, env):
    now = db.now()
    folder = project(conn, env, "AA")  # not a git repository: runs change it in place
    busy = store.create_task(conn, folder, "busy", "x", agent_id=store.create_agent(conn, "A"), status="in_progress")
    db.queue_run(conn, busy, "manual")
    conn.execute("UPDATE runs SET status = 'running', repo_keys = ? WHERE task_id = ?",
                 (json.dumps({"isolated": [], "exclusive": [str(env / "aa")]}), busy))
    waits = limited(conn, folder, "waits", at=now - 50, until=now + 10, agent=store.create_agent(conn, "B"))
    assert taskqueue.continue_limited(conn, 10, now=now + 11) == [] and active(conn) == [busy]
    conn.execute("UPDATE runs SET status = 'ok' WHERE task_id = ?", (busy,))
    assert len(taskqueue.continue_limited(conn, 10, now=now + 12)) == 1 and active(conn) == [waits]


def test_the_scheduler_continues_before_to_do_and_to_do_waits_its_turn(conn, env):
    now = db.now()
    for key in ("AA", "BB", "CC"):
        limited(conn, project(conn, env, key), key, at=now - 50, until=now - 1, agent=store.create_agent(conn, key))
    todo = [store.create_task(conn, project(conn, env, key), key, "x", agent_id=store.create_agent(conn, f"T{key}"))
            for key in ("DD", "EE", "FF")]

    class Recording(scheduler.Daemon):
        def __init__(self):
            super().__init__(workers=10)
            self.sent = []

        def dispatch(self, run_id):
            self.sent.append(run_id)

    daemon = Recording()
    daemon.tick(conn)
    # two continue; the limit left them no room for To do this tick
    assert [run_of(conn, r)["trigger"] for r in daemon.sent] == ["limit", "limit"]
    assert not set(todo) & set(active(conn))
    conn.execute("UPDATE runs SET status = 'ok' WHERE status = 'queued'")
    daemon.sent.clear()
    daemon.tick(conn)  # the last one continues and To do starts for the one place left
    assert [run_of(conn, r)["trigger"] for r in daemon.sent] == ["limit", "manual"]
    conn.execute("UPDATE runs SET status = 'ok' WHERE status = 'queued'")
    daemon.sent.clear()
    daemon.tick(conn)  # nothing waits for the limit now: To do goes on as usual
    assert len(daemon.sent) == 2


def test_the_queue_in_to_do_says_why_it_waits(conn, env):
    now = db.now()
    limited(conn, project(conn, env, "AA"), "a", at=now - 50, until=now - 1)
    store.create_task(conn, project(conn, env, "BB"), "b", "x")
    entry = taskqueue.plan(conn, 4, now, cap=0)["entries"][0]
    assert entry["reason"] == "resume" and "continue first" in taskqueue.describe(entry)
    assert taskqueue.plan(conn, 4, now)["entries"][0]["take"] is True


# ------------------------------------------------------------ continue now


def test_continue_now_ends_the_wait_before_the_reset(conn, env, client):
    now = db.now()
    task = limited(conn, project(conn, env, "AA"), "a", at=now - 50, until=now + 7200)
    assert taskqueue.continue_limited(conn, 4, now=now) == []
    assert taskqueue.limit_pause(conn, now) is not None
    page = client.get("/")
    assert "Subscription limit: 1 task will continue at" in page.text and "Continue now" in page.text
    response = client.post("/limit/continue", data={"_token": client.app.state.token, "next": "/", "ctx": "home"},
                           follow_redirects=False)
    assert response.status_code in (302, 303)
    now = db.now()  # the page may have answered a second later
    assert taskqueue.limit_pause(conn, now) is None
    assert len(taskqueue.continue_limited(conn, 4, now=now)) == 1 and active(conn) == [task]
    assert "Subscription limit" not in client.get("/").text or "continue" in client.get("/").text


def test_continue_now_also_frees_a_queue_paused_by_a_run_from_before(conn, env):
    now = db.now()
    todo = store.create_task(conn, project(conn, env, "AA"), "a", "x")
    run_id = db.queue_run(conn, store.create_task(conn, project(conn, env, "BB"), "b", "x", status="backlog"), "manual")
    conn.execute("UPDATE runs SET status = 'failed', error = 'Claude AI usage limit reached|%d', finished_at = ? "
                 "WHERE id = ?" % (now + 7200), (now - 5, run_id))
    assert taskqueue.claim(conn, 4, now=now) == []
    assert taskqueue.release_limit(conn, now) == 0
    assert len(taskqueue.claim(conn, 4, now=now)) == 1 and active(conn) == [todo]


# ---------------------------------------------------------------- the pages


def test_home_has_one_block_for_all_the_waiting_tasks(conn, env, client):
    now = db.now()
    until = now + 3600
    for key in ("AA", "BB", "CC"):
        limited(conn, project(conn, env, key), f"task {key}", at=now - 60, until=until)
    attn = dashboard.attention(conn, now, ALIVE)
    assert [row["kind"] for row in attn["rows"]] == ["limit"] and attn["count"] == 1
    block = attn["rows"][0]
    assert block["title"] == f"Subscription limit: 3 tasks will continue at {views.clock_time(until, now)}"
    assert [t["title"] for t in block["tasks"]] == ["task AA", "task BB", "task CC"]
    assert block["action"] == "limit_continue" and block["until"] == until
    page = client.get("/").text
    assert "task AA" in page and "task CC" in page and 'action="/limit/continue"' in page


def test_after_the_reset_the_block_says_they_are_continuing(conn, env):
    now = db.now()
    limited(conn, project(conn, env, "AA"), "a", at=now - 7300, until=now - 100)
    (block,) = dashboard.attention(conn, now, ALIVE)["rows"]
    assert block["title"] == "Subscription limit has reset: 1 task continues" and block["action"] is None


def test_the_card_and_the_task_page_say_what_the_task_waits_for(conn, env, client):
    now = db.now()
    until = now + 3600
    task = limited(conn, project(conn, env, "AA"), "a", at=now - 60, until=until)
    when = views.clock_time(until)
    board = client.get("/tasks").text
    assert f"Waits for the usage limit to reset until {when}" in board
    page = client.get(f"/tasks/{task}").text
    assert f"Waits for the usage limit to reset until {when}" in page and 'action="/limit/continue"' in page
    # a task with an ordinary last run shows nothing of the kind
    plain = store.create_task(conn, project(conn, env, "BB"), "plain", "x", status="in_progress")
    assert "usage limit to reset" not in client.get(f"/tasks/{plain}").text


def test_a_limited_run_is_shown_as_a_usage_limit_not_a_failure(conn, env, client):
    now = db.now()
    task = limited(conn, project(conn, env, "AA"), "a", at=now - 60, until=now + 3600)
    run_id = run_id_of(conn, task)
    page = client.get(f"/runs/{run_id}").text
    assert "Stopped by the usage limit" in page and "s-limited" in page
    assert views.run_label("limited") == "usage limit"
    assert dashboard.result("limited", None) == "interrupted"  # charted with the runs that were cut off


def run_id_of(conn, task):
    return conn.execute("SELECT max(id) FROM runs WHERE task_id = ?", (task,)).fetchone()[0]


# ------------------------------------ what is not a limit, and what ends one


@pytest.mark.parametrize("text", [
    "Claude AI usage limit reached|1767225600", "5-hour limit reached ∙ resets 3pm",
    "You've hit your limit · resets 6pm", "You've hit your 5-hour limit", "Weekly limit reached",
    "You've hit your weekly limit",
])
def test_the_subscriptions_limit_is_recognised(text):
    assert taskqueue.hit_limit(text)


@pytest.mark.parametrize("text", [
    "Added rate limiting to the API", "the rate limiter counts per user", "Context limit reached · /compact or /clear to continue",
    "The turn limit reached", "output token limit exceeded",
])
def test_other_limits_are_not_the_subscriptions(text):
    assert not taskqueue.hit_limit(text)


def test_an_agents_own_words_about_limits_do_not_make_its_run_limited(conn, env, repo, monkeypatch):
    fake = env / "words.py"
    fake.write_text("import json, sys\nsys.stdin.read()\n"
                    "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'The usage limit page works.'}))\n"
                    "sys.exit(1)\n")
    launcher = env / "words"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    run_id = store.run_now(conn, store.create_task(conn, project, "Change", "x"))
    assert execute(run_id) == "failed"
    assert taskqueue.limit_pause(conn) is None


def test_only_a_run_that_started_after_the_limit_and_worked_ends_the_pause(conn, env):
    now = db.now()
    limited(conn, project(conn, env, "AA"), "a", at=now - 50, until=now + 7200)
    other = store.create_task(conn, project(conn, env, "BB"), "b", "x", status="backlog")
    todo = store.create_task(conn, project(conn, env, "CC"), "c", "x")
    waiting = store.run_now(conn, other)
    assert runner.cancel_run(conn, waiting, wait=0) == "cancelled"  # it never started: it says nothing
    for status, started in (("interrupted", now - 10), ("failed", now - 10), ("ok", now - 90)):
        run_id = db.queue_run(conn, other, "manual")
        conn.execute("UPDATE runs SET status = ?, error = 'boom', started_at = ?, finished_at = ? WHERE id = ?",
                     (status, started, now - 1, run_id))
        assert taskqueue.limit_pause(conn, now) is not None, status
        assert taskqueue.claim(conn, 4, now=now) == []
    run_id = db.queue_run(conn, other, "manual")
    conn.execute("UPDATE runs SET status = 'ok', started_at = ?, finished_at = ? WHERE id = ?", (now - 10, now, run_id))
    assert taskqueue.limit_pause(conn, now) is None
    assert len(taskqueue.claim(conn, 4, now=now)) == 1 and active(conn) == [todo]


def test_a_task_the_limit_stops_again_and_again_comes_to_a_person(conn, repo, monkeypatch):
    monkeypatch.setattr(taskqueue, "MAX_LIMIT_REPEATS", 2)
    until = db.now() + 3600
    task, _ = hit_limit(conn, repo, monkeypatch, until)
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", f"Claude AI usage limit reached|{until}")
    assert execute(second) == "limited"
    assert task_of(conn, task)["status"] == "review"
    assert taskqueue.continue_limited(conn, 4, now=until + 1) == []
    note = conn.execute("SELECT body FROM comments WHERE task_id = ? ORDER BY id DESC", (task,)).fetchone()[0]
    assert "2 times in a row" in note
    # a reply begins a new count
    assert execute(store.send_to_agent(conn, task, "go on")) == "limited"
    assert task_of(conn, task)["status"] == "in_progress"


def test_a_review_the_limit_stopped_starts_again_after_the_reset(conn, repo, monkeypatch):
    until = db.now() + 3600
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    agent = store.create_agent(conn, "Reviewer")
    reviewer = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (agent,)).fetchone()[0]
    task = store.create_task(conn, project, "Change", "x", reviewer_id=reviewer, status="in_progress")
    store.set_status(conn, task, "review")
    (first,) = [r["id"] for r in conn.execute("SELECT id FROM runs WHERE trigger = 'review'")]
    monkeypatch.setenv("FAKE_CLAUDE_LIMIT", f"Claude AI usage limit reached|{until}")
    assert execute(first) == "limited"
    assert conn.execute("SELECT count(*) FROM comments WHERE task_id = ?", (task,)).fetchone()[0] == 0
    assert taskqueue.continue_limited(conn, 4, now=until - 1) == []
    assert taskqueue.continue_limited(conn, 0, now=until + 1) == []  # no free worker
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    again = run_of(conn, second)
    assert (again["trigger"], again["agent_id"], again["task_id"]) == ("review", agent, task)
    # past the cap a person gives the verdict
    monkeypatch.setattr(taskqueue, "MAX_LIMIT_REPEATS", 2)
    assert execute(second) == "limited"
    assert "without a verdict" in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task,)).fetchone()[0]
    assert taskqueue.continue_limited(conn, 4, now=until + 1) == []


# ------------------------------------------------------------- the migration


def test_the_upgrade_keeps_every_column_of_runs(tmp_path):
    path = tmp_path / "old" / "vibetrack.db"
    path.parent.mkdir()
    before = next(i for i, m in enumerate(db.MIGRATIONS) if isinstance(m, db.Rebuild) and "limit_until" in m)
    old = sqlite3.connect(path, isolation_level=None)
    for script in db.MIGRATIONS[:before]:
        for statement in db.split_statements(script):
            old.execute(statement)
    old.execute(f"PRAGMA user_version = {before}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                "VALUES (1, 'once', 't', 'p', 1, 1)")
    old.execute(
        "INSERT INTO runs (task_id, trigger, attempt, status, scheduled_for, queued_at, started_at, finished_at, pid, "
        "session_id, exit_code, cost_usd, summary, error, log_path, outcome, resume_session, message, worktree, "
        "branch, base_commit, cancel_requested, repo_keys) VALUES (1, 'retry', 2, 'failed', 5, 1, 2, 3, 4, 'sess', 1, "
        "0.5, 'sum', 'err', '/log', 'blocked', 'res', 'msg', '/wt', 'br', 'abc', 1, '[\"/r\"]')")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (1, 'manual', 'queued', 9)")
    old.execute("INSERT INTO comments (task_id, run_id, sent_run_id, author, body, created_at) VALUES (1, 1, 1, 'you', 'n', 1)")
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert db.foreign_key_problems(conn) == set()
    row = conn.execute("SELECT * FROM runs WHERE id = 1").fetchone()
    assert tuple(row[k] for k in (
        "task_id", "trigger", "attempt", "status", "scheduled_for", "queued_at", "started_at", "finished_at", "pid",
        "session_id", "exit_code", "cost_usd", "summary", "error", "log_path", "outcome", "resume_session", "message",
        "worktree", "branch", "base_commit", "cancel_requested", "repo_keys", "limit_until",
    )) == (1, "retry", 2, "failed", 5, 1, 2, 3, 4, "sess", 1, 0.5, "sum", "err", "/log", "blocked", "res", "msg",
           "/wt", "br", "abc", 1, '["/r"]', None)
    assert tuple(conn.execute("SELECT run_id, sent_run_id FROM comments").fetchone()) == (1, 1)
    # the new status and trigger are allowed, and one active run per task still holds
    conn.execute("UPDATE runs SET status = 'limited', limit_until = 7 WHERE id = 2")
    assert db.queue_run(conn, 1, "limit") is not None
    assert db.queue_run(conn, 1, "limit") is None
    indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'runs'")}
    assert {"runs_one_active", "runs_by_task", "runs_by_queued", "runs_by_finished"} <= indexes
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE runs SET status = 'nonsense' WHERE id = 1")
    conn.close()


def test_a_task_handed_to_a_person_after_the_limit_is_not_continued_by_an_agent(conn, repo, monkeypatch):
    until = db.now() + 3600
    task, first = hit_limit(conn, repo, monkeypatch, until)
    assert [r["id"] for r in taskqueue.waiting(conn)] == [task]
    # the limited run is not active, so the task may go to a person now
    ann = store.create_person(conn, "Ann")
    store.set_task_assignee(conn, task, ann)
    assert taskqueue.waiting(conn) == []
    assert taskqueue.continue_limited(conn, 4, now=until + 1) == []
    assert store.queue_after_limit(conn, store.get_task(conn, task)) is None
    assert not store.has_active_run(conn, task) and task_of(conn, task)["status"] == "in_progress"
    # back on an agent: it continues after the reset as before
    store.set_task_assignee(conn, task, conn.execute(
        "SELECT actor_id FROM agents WHERE is_default = 1").fetchone()[0])
    (second,) = taskqueue.continue_limited(conn, 4, now=until + 1)
    assert run_of(conn, second)["trigger"] == "limit"
