"""The merge queue: Accept only queues, the daemon merges one branch at a time.

Real git in a temporary repository, the fake `claude` of tests/fake_claude.py
(a prompt with `[merge-queue]` plays the script in FAKE_CLAUDE_MERGE_DIR), a
temporary VIBETRACK_HOME. The real `claude` is never started."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import logged_in

from vibetrack import cli, db, housekeeping, mergequeue, repolock, runner, scheduler, store, worktree
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
BASE = "http://127.0.0.1:7878"
IDENT = ("-c", "user.name=T", "-c", "user.email=t@example.com")


def git(folder, *args) -> str:
    done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commit_all(folder, message) -> None:
    git(folder, "add", "-A")
    git(folder, *IDENT, "commit", "--quiet", "-m", message)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)  # no identity, no hooks from the developer's machine
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    steps = tmp_path / "steps"
    steps.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_MERGE_DIR", str(steps))
    return tmp_path


@pytest.fixture
def conn(env):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def repo(env):
    path = env / "repo"
    path.mkdir()
    git(path, "init", "--quiet", "-b", "main")
    (path / "app.py").write_text("line one\nshared line\nline three\n")
    (path / "other.py").write_text("other\n")
    commit_all(path, "first")
    return path


@pytest.fixture
def project(conn, repo):
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def script(env, *steps: dict) -> None:
    """What the agent does when the merge queue asks it for help: one entry per call."""
    for number, files in enumerate(steps, 1):
        (env / "steps" / f"{number}.json").write_text(json.dumps({"files": files}))


def prompts(env) -> list[str]:
    return [p.read_text() for p in sorted((env / "steps").glob("seen-*"), key=lambda p: int(p.name[5:]))]


def work(conn, project, title, edits: dict, prompt="nothing", commit=False):
    """A task whose agent ran in a worktree, left `edits` there, and waits in Review: (task, run row)."""
    task = store.create_task(conn, project, title, prompt)
    store.set_status(conn, task, "in_progress")
    run_id = db.queue_run(conn, task, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    root = Path(run["worktree"])
    if edits and not root.exists():  # a run that changed nothing loses its folder at once: bring it back
        worktree.restore(Path(project_repo(conn, project)), root, run["branch"])
    for name, text in edits.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    if commit:
        commit_all(root, "agent work")
    return task, run


def project_repo(conn, project) -> str:
    return conn.execute("SELECT path FROM repos WHERE project_id = ? ORDER BY id LIMIT 1", (project,)).fetchone()["path"]


def drain(conn, stopping=None, rounds=40) -> None:
    """What the daemon does, without its threads: settle items, start the agent
    runs the queue asked for, merge the next item; until nothing moves."""
    stopping = stopping or threading.Event()
    for _ in range(rounds):
        mergequeue.settle(conn)
        waiting = [r["id"] for r in conn.execute("SELECT id FROM runs WHERE status = 'queued' ORDER BY id")]
        ran = [runner.execute(run_id, stopping, runner.Registry()) for run_id in repolock.ready(conn, waiting)]
        moved = mergequeue.process_next(conn, stopping)
        busy = conn.execute("SELECT 1 FROM merge_queue WHERE status IN ('queued', 'merging', 'resolving')").fetchone()
        if not busy or (moved is None and not ran and not waiting):
            return


def item(conn, task):
    return mergequeue.latest_item(conn, task)


def no_merge_head(repo) -> bool:
    return not (Path(git(repo, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").exists()


# ------------------------------------------------------------- the queue


def test_accept_only_writes_a_row_and_answers_with_the_place_in_line(conn, project, repo, monkeypatch):
    first, _ = work(conn, project, "First", {"other.py": "first\n"})
    second, _ = work(conn, project, "Second", {"new.py": "second\n"})

    def no_git(*args, **kwargs):
        raise AssertionError("accepting must not run git")

    monkeypatch.setattr(worktree, "run_git", no_git)
    a = mergequeue.enqueue(conn, first)
    b = mergequeue.enqueue(conn, second)
    assert (a["position"], b["position"]) == (1, 2)
    assert mergequeue.describe(conn, mergequeue.get_item(conn, b["id"])) == "Queued for merge (2nd)"
    # pressing it again is harmless: same entry, same place
    again = mergequeue.enqueue(conn, second)
    assert again["id"] == b["id"] and not again["new"] and again["position"] == 2
    assert store.get_task(conn, first)["status"] == "review"  # nothing happened to the task yet


def test_two_accepts_at_once_are_merged_in_turn_without_errors(conn, project, repo):
    first, _ = work(conn, project, "First", {"other.py": "first\n"})
    second, _ = work(conn, project, "Second", {"new.py": "second\n"})
    errors = []

    def accept(task):
        connection = db.connect()
        try:
            mergequeue.enqueue(connection, task)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=accept, args=(t,)) for t in (first, second)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    drain(conn)
    assert item(conn, first)["status"] == "merged" and item(conn, second)["status"] == "merged"
    assert (repo / "other.py").read_text() == "first\n" and (repo / "new.py").read_text() == "second\n"
    assert git(repo, "status", "--porcelain") == "" and no_merge_head(repo)
    assert store.get_task(conn, first)["status"] == "done" and store.get_task(conn, second)["status"] == "done"
    assert len(git(repo, "log", "--merges", "--format=%s").splitlines()) >= 2


def test_two_branches_on_one_line_the_second_is_settled_by_the_agent(conn, project, repo, env):
    first, _ = work(conn, project, "Add retries", {"app.py": "line one\nshared line A\nline three\n"})
    second, second_run = work(conn, project, "Add timeouts", {"app.py": "line one\nshared line B\nline three\n"})
    script(env, {"app.py": "line one\nshared line A and B\nline three\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    drain(conn)

    assert item(conn, first)["status"] == "merged" and item(conn, second)["status"] == "merged"
    assert (repo / "app.py").read_text() == "line one\nshared line A and B\nline three\n"  # both sides kept
    assert no_merge_head(repo) and git(repo, "status", "--porcelain") == ""
    # the agent was resumed in the merge worktree of the second task, as a run of the queue
    resolve = conn.execute("SELECT * FROM runs WHERE task_id = ? AND purpose = 'merge_conflict'", (second,)).fetchone()
    assert resolve is not None and resolve["branch"] is None  # it worked in the merge worktree, not a branch of its own
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ?", (first,)).fetchone()[0] == 1  # no agent needed
    # the message names the files, the commits and the task that came into main
    (message,) = prompts(env)
    assert "[merge-queue]" in message and "app.py" in message
    assert f"SITE-{first}: Add retries" in message  # the goal of the other task, not only its text
    assert "git commit --no-edit" in message and f"merge/SITE-{second}" in message
    # both tasks end Done and the feed says what happened
    assert store.get_task(conn, second)["status"] == "done"
    bodies = [c["body"] for c in conn.execute("SELECT body FROM comments WHERE task_id = ?", (second,))]
    assert any("conflicts in app.py" in b for b in bodies) and any("Merged" in b for b in bodies)
    # merged work is in main's history, the worktrees are gone and the run's branch is kept
    assert not Path(second_run["worktree"]).exists()
    assert worktree.branch_exists(repo, second_run["branch"])
    assert not worktree.merge_dir(f"SITE-{second}").exists() and not worktree.branch_exists(repo, f"merge/SITE-{second}")


def test_a_dirty_main_is_saved_as_a_wip_commit_and_the_merge_goes_through(conn, project, repo):
    task, _ = work(conn, project, "Change other", {"other.py": "from the agent\n"})
    (repo / "app.py").write_text("line one\nedited by hand\nline three\n")  # Codex or a manual session
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged"
    log = git(repo, "log", "--format=%s").splitlines()
    assert f"WIP before merging SITE-{task}" in log
    assert (repo / "app.py").read_text() == "line one\nedited by hand\nline three\n"  # kept, not lost
    assert (repo / "other.py").read_text() == "from the agent\n"
    assert git(repo, "status", "--porcelain") == "" and no_merge_head(repo)
    wip = git(repo, "log", "--format=%H", "--grep=WIP before merging").splitlines()[0]
    assert git(repo, "show", "--stat", "--format=", wip).split()[0] == "app.py"  # only the person's change


def test_a_refusing_commit_hook_fails_the_item_and_leaves_main_alone(conn, project, repo):
    task, _ = work(conn, project, "Change other", {"other.py": "from the agent\n"})
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'lint: trailing whitespace'\nexit 1\n")
    hook.chmod(0o755)
    (repo / "app.py").write_text("line one\nedited by hand\nline three\n")
    head = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed"
    assert "commit hook" in row["reason"] and "WIP before merging" in row["reason"] and "nothing was merged" in row["reason"]
    assert row["problem"] == "dirty" and mergequeue.problem_files(row) == ([" M app.py"], 1)
    assert "trailing whitespace" in row["detail"]
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == "M app.py"  # unstaged, as it was
    assert no_merge_head(repo) and not (repo / "other.py").read_text() == "from the agent\n"
    assert store.get_task(conn, task)["status"] == "review"
    # the person fixes the hook and presses Retry
    hook.unlink()
    mergequeue.retry(conn, row["id"])
    drain(conn)
    assert item(conn, task)["status"] == "merged"


def test_a_run_that_changed_nothing_merges_nothing(conn, project, repo):
    task, _ = work(conn, project, "Looked and found nothing", {})
    head = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "merged" and row["merge_sha"] is None
    assert git(repo, "rev-parse", "HEAD") == head
    assert "nothing" in mergequeue.describe(conn, row)


# ------------------------------------------------------------ the check


CHECK = "grep -q good app.py || { echo 'check output: app.py is not good'; exit 1; }"


def with_check(conn, project, command=CHECK, auto=None):
    store.set_project_merge(conn, project, command, auto)


def test_a_failing_check_resumes_the_agent_with_the_output_then_fails_and_main_is_untouched(conn, project, repo, env):
    with_check(conn, project, auto="0")
    task, run = work(conn, project, "Change app", {"app.py": "bad one\n"})
    script(env, {"app.py": "bad two\n"}, {"app.py": "bad three\n"})
    head = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and row["fixes"] == 2
    assert "still fails" in row["reason"] and "check output: app.py is not good" in row["detail"]
    fixes = conn.execute("SELECT * FROM runs WHERE task_id = ? AND purpose = 'merge_checks'", (task,)).fetchall()
    assert len(fixes) == 2 and all(f["branch"] is None for f in fixes)  # they worked in the merge worktree
    first, second = prompts(env)
    assert "check output: app.py is not good" in first and "attempt 1 of 2" in first and CHECK in first
    assert f"merge/SITE-{task}" in first
    assert "attempt 2 of 2" in second
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == "" and no_merge_head(repo)
    assert (repo / "app.py").read_text().startswith("line one")
    assert store.get_task(conn, task)["status"] == "review"


def test_a_check_the_agent_fixes_lets_the_merge_through(conn, project, repo, env):
    with_check(conn, project, auto="0")
    task, _ = work(conn, project, "Change app", {"app.py": "bad\n"})
    script(env, {"app.py": "this is good\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged" and item(conn, task)["fixes"] == 1
    assert (repo / "app.py").read_text() == "this is good\n"


def test_a_check_that_never_ends_is_stopped_after_its_timeout(conn, project, repo, env, monkeypatch):
    monkeypatch.setattr(mergequeue, "CHECK_TIMEOUT_SEC", 1)
    monkeypatch.setattr(mergequeue, "MAX_FIXES", 0)
    with_check(conn, project, "sleep 30", auto="0")
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    mergequeue.enqueue(conn, task)
    started = time.monotonic()
    drain(conn)
    assert time.monotonic() - started < 20
    row = item(conn, task)
    assert row["status"] == "failed" and "was stopped after" in row["detail"]


def test_a_semantic_conflict_is_caught_by_the_check(conn, project, repo, env):
    """Both branches merge cleanly, and still contradict each other: only the check sees it."""
    with_check(conn, project, "test \"$(grep -c 'mode = ' app.py)\" = 1 || { echo 'two modes defined'; exit 1; }", auto="0")
    (repo / "app.py").write_text("line one\n")
    commit_all(repo, "simplify")
    first, _ = work(conn, project, "Mode A", {"app.py": "line one\nmode = 'a'\n"})
    second, _ = work(conn, project, "Mode B", {"app.py": "mode = 'b'\nline one\n"})
    script(env, {"app.py": "line one\nmode = 'a-and-b'\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    drain(conn)
    assert item(conn, first)["status"] == "merged" and item(conn, second)["status"] == "merged"
    assert (repo / "app.py").read_text() == "line one\nmode = 'a-and-b'\n"
    (message,) = prompts(env)  # the branches merged without a text conflict: the agent was asked for the check
    assert "two modes defined" in message and "check" in message
    assert conn.execute("SELECT count(*) FROM runs WHERE purpose = 'merge_checks'").fetchone()[0] == 1


# ------------------------------------------------------------ auto-merge


def finish_with_verdict(conn, project, title="Add a file"):
    task = store.create_task(conn, project, title, "VERDICT WRITE")
    store.set_status(conn, task, "in_progress")
    run_id = db.queue_run(conn, task, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    return task, run_id


def test_auto_merge_brings_the_task_to_review_already_merged_and_revert_undoes_it(conn, project, repo, env):
    with_check(conn, project, "true")  # a check, and nothing said about auto-merge: on by default
    task, run_id = finish_with_verdict(conn, project)
    assert item(conn, task)["source"] == "auto" and item(conn, task)["status"] == "queued"
    assert store.get_task(conn, task)["status"] == "review"
    drain(conn)
    merged = item(conn, task)
    assert merged["status"] == "merged" and merged["merge_sha"]
    assert store.get_task(conn, task)["status"] == "review"  # a person checks the result
    assert (repo / "agent.txt").exists()
    assert git(repo, "rev-parse", "HEAD") == merged["merge_sha"]

    app = create_app(7878)
    client = logged_in(app, BASE)
    page = client.get(f"/tasks/{task}").text
    assert f"Merged into main ({merged['merge_sha'][:7]})" in page and "Revert" in page
    assert "Accept (merge)" not in page
    response = client.post(f"/tasks/{task}/revert", data={"_token": app.state.token}, follow_redirects=False)
    assert response.status_code == 303
    assert item(conn, task)["kind"] == "revert" and item(conn, task)["status"] == "queued"
    drain(conn)
    assert item(conn, task)["status"] == "merged" and item(conn, task)["kind"] == "revert"
    assert not (repo / "agent.txt").exists()
    assert git(repo, "log", "-1", "--format=%s").startswith("Revert")
    assert mergequeue.get_item(conn, merged["id"])["status"] == "reverted"
    assert git(repo, "status", "--porcelain") == "" and no_merge_head(repo)


def test_auto_merge_defaults_and_switches(conn, project, repo):
    # no check command: off by default
    task, _ = finish_with_verdict(conn, project, "No check")
    assert item(conn, task) is None
    # a check, switched off
    with_check(conn, project, "true", auto="0")
    task, _ = finish_with_verdict(conn, project, "Switched off")
    assert item(conn, task) is None
    # switched on without a check
    with_check(conn, project, "", auto="1")
    task, _ = finish_with_verdict(conn, project, "Switched on")
    assert item(conn, task)["source"] == "auto"
    # a run that was blocked is never merged by itself
    with_check(conn, project, "true", auto="")
    blocked = store.create_task(conn, project, "Blocked", "VERDICT BLOCKED")
    store.set_status(conn, blocked, "in_progress")
    run_id = db.queue_run(conn, blocked, "manual")
    runner.execute(run_id, threading.Event(), runner.Registry())
    assert item(conn, blocked) is None


def test_a_revert_that_conflicts_with_later_work_fails_in_plain_words(conn, project, repo):
    with_check(conn, project, "true")
    task, _ = finish_with_verdict(conn, project)
    drain(conn)
    (repo / "agent.txt").write_text("someone else changed it afterwards\n")
    commit_all(repo, "later change")
    mergequeue.revert(conn, task)
    head = git(repo, "rev-parse", "HEAD")
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and "touch the same lines" in row["reason"]
    assert git(repo, "rev-parse", "HEAD") == head and no_merge_head(repo)
    assert not (Path(git(repo, "rev-parse", "--absolute-git-dir")) / "REVERT_HEAD").exists()


# ------------------------------------------------- the daemon and restarts


def test_a_stop_in_the_middle_of_a_merge_takes_it_back_and_it_is_repeated(conn, project, repo, env):
    gate = env / "gate"
    with_check(conn, project, f"while [ ! -f {gate} ]; do sleep 0.1; done", auto="0")
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    (repo / "app.py").write_text("line one\nshared line\nmain moved\n")
    commit_all(repo, "main moved on")  # so the branch gets main merged in first
    mergequeue.enqueue(conn, task)
    head = git(repo, "rev-parse", "HEAD")
    stopping = threading.Event()
    box = {}

    def work_it():
        connection = db.connect()
        try:
            box["result"] = mergequeue.process_next(connection, stopping)
        finally:
            connection.close()

    thread = threading.Thread(target=work_it)
    thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and (item(conn, task)["step"] != "check"):
        time.sleep(0.05)
    assert item(conn, task)["step"] == "check"
    stopping.set()  # the daemon is stopping
    thread.join(20)
    assert not thread.is_alive()
    row = item(conn, task)
    assert row["status"] == "queued" and row["step"] is None
    assert git(repo, "rev-parse", "HEAD") == head and no_merge_head(repo) and git(repo, "status", "--porcelain") == ""
    # the next daemon repeats it
    gate.write_text("go")
    drain(conn)
    assert item(conn, task)["status"] == "merged"
    assert (repo / "other.py").read_text() == "x\n" and (repo / "app.py").read_text().endswith("main moved\n")


def test_recover_aborts_a_merge_a_killed_daemon_left_open_in_the_merge_worktree(conn, project, repo):
    """A daemon killed (not stopped) while it merged: after the start no merge of ours is open,
    stashed changes are back, and the item is in the queue again. A merge the person has open
    in their own working copy is theirs and stays."""
    task, run = work(conn, project, "Change app", {"app.py": "line one\nbranch\nline three\n"}, commit=True)
    (repo / "app.py").write_text("line one\nmain\nline three\n")
    commit_all(repo, "main changed the same line")
    item_id = mergequeue.enqueue(conn, task)["id"]
    mroot = worktree.merge_dir(f"SITE-{task}")
    worktree.fresh_worktree(repo, mroot, f"merge/SITE-{task}", git(repo, "rev-parse", "HEAD"))
    subprocess.run(["git", "-C", str(mroot), *IDENT, "merge", "--no-ff", run["branch"]], capture_output=True)
    assert worktree.in_merge(mroot)
    (repo / "other.py").write_text("mine, uncommitted\n")
    git(repo, *IDENT, "stash", "push", "--quiet", "-m", f"{worktree.STASH_TAG}q{item_id}-1")
    conn.execute("UPDATE merge_queue SET status = 'merging', step = 'integrate' WHERE id = ?", (item_id,))
    assert mergequeue.recover(conn) == 1
    assert item(conn, task)["status"] == "queued"
    assert not worktree.in_merge(mroot) and no_merge_head(repo)
    assert (repo / "other.py").read_text() == "mine, uncommitted\n" and git(repo, "stash", "list") == ""


def test_recover_leaves_a_merge_of_the_person_alone(conn, project, repo):
    task, run = work(conn, project, "Change app", {"app.py": "line one\nbranch\nline three\n"}, commit=True)
    (repo / "app.py").write_text("line one\nmain\nline three\n")
    commit_all(repo, "main changed the same line")
    subprocess.run(["git", "-C", str(repo), *IDENT, "merge", "--no-ff", run["branch"]], capture_output=True)
    assert not no_merge_head(repo)
    mergequeue.enqueue(conn, task)
    conn.execute("UPDATE merge_queue SET status = 'merging', step = 'integrate' WHERE task_id = ?", (task,))
    assert mergequeue.recover(conn) == 1
    assert not no_merge_head(repo)  # still there: never ours


def test_the_daemon_tick_hands_the_queue_to_one_worker_and_stops_cleanly(conn, project, repo):
    first, _ = work(conn, project, "First", {"other.py": "first\n"})
    second, _ = work(conn, project, "Second", {"new.py": "second\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    daemon = scheduler.Daemon(workers=2)
    try:
        daemon.tick(conn)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and (daemon.merging or mergequeue.has_work(conn)):
            time.sleep(0.1)
        assert item(conn, first)["status"] == "merged" and item(conn, second)["status"] == "merged"
        assert not daemon.merging
    finally:
        daemon.stop()
    assert git(repo, "status", "--porcelain") == "" and no_merge_head(repo)


def test_a_restart_waits_for_the_merge_in_flight(conn, project, repo):
    daemon = scheduler.Daemon(workers=1)
    try:
        daemon.merging = True
        assert daemon.stop_reason is None
        daemon.drain(conn, {"requested_by": "test"})
        assert daemon.stop_reason is None  # a merge is working: no stop yet
        daemon.merging = False
    finally:
        daemon.stop()


# ----------------------------------------- failures a person sees in plain words


def test_a_failed_merge_can_be_returned_to_the_agent_with_the_reason(conn, project, repo, env):
    task, run = work(conn, project, "Change other", {"other.py": "x\n"})
    git(repo, "checkout", "--quiet", "--detach")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and "detached HEAD" in row["reason"] and "Nothing was merged" in row["reason"]
    run_id = mergequeue.return_to_agent(conn, row["id"])
    queued = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert queued["purpose"] == "merge_return" and "detached HEAD" in queued["message"]
    assert mergequeue.get_item(conn, row["id"])["status"] == "cancelled"
    assert store.get_task(conn, task)["status"] == "in_progress"
    runner.execute(run_id, threading.Event(), runner.Registry())
    done = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert done["status"] == "ok" and done["branch"] == run["branch"]  # the same worktree and branch
    assert store.get_task(conn, task)["status"] == "review"


@pytest.mark.parametrize("state", ["detached", "on the run's branch", "merge in progress"])
def test_a_working_copy_that_cannot_take_a_merge_fails_the_item_and_stays_as_it_was(conn, project, repo, state):
    task, run = work(conn, project, "Change other", {"other.py": "x\n"}, commit=True)
    if state == "detached":
        git(repo, "checkout", "--quiet", "--detach")
    elif state == "merge in progress":
        git(repo, "checkout", "--quiet", "-b", "other")
        (repo / "app.py").write_text("other\n")
        commit_all(repo, "other")
        git(repo, "checkout", "--quiet", "main")
        (repo / "app.py").write_text("main\n")
        commit_all(repo, "main")
        subprocess.run(["git", "-C", str(repo), *IDENT, "merge", "other"], capture_output=True)
    else:
        worktree.remove(Path(run["worktree"]))
        git(repo, "checkout", "--quiet", run["branch"])
    before = (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"))
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "failed"
    assert (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")) == before
    if state == "merge in progress":  # the person's own merge is theirs: not aborted
        assert not no_merge_head(repo)
    assert store.get_task(conn, task)["status"] == "review"


def test_the_queue_waits_while_a_run_works_in_the_folder_itself(conn, project, repo, env):
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    other = env / "other"
    other.mkdir()
    git(other, "init", "--quiet", "-b", "main")
    git(other, *IDENT, "commit", "--quiet", "--allow-empty", "-m", "first")
    second = store.create_project(conn, "Other", "OTH", [str(other), str(repo)])
    holder = store.run_now(conn, store.create_task(conn, second, "Uses the site too", "x"))
    conn.execute("UPDATE runs SET status = 'running', repo_keys = ?, worktree = ? WHERE id = ?",
                 (json.dumps([repolock.key(other), repolock.key(repo)]), str(env / "home" / "worktrees" / "x"), holder))
    mergequeue.enqueue(conn, task)
    assert mergequeue.process_next(conn, threading.Event()) is None
    assert "waiting for OTH-" in item(conn, task)["reason"] and item(conn, task)["status"] == "queued"
    conn.execute("UPDATE runs SET status = 'ok', finished_at = ? WHERE id = ?", (db.now(), holder))
    drain(conn)
    assert item(conn, task)["status"] == "merged"


def test_the_agent_that_cannot_settle_a_conflict_fails_the_item_with_the_worktree_clean(conn, project, repo, env):
    first, _ = work(conn, project, "Add retries", {"app.py": "line one\nshared line A\nline three\n"})
    second, run = work(conn, project, "Add timeouts", {"app.py": "line one\nshared line B\nline three\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)  # no script: the agent does nothing, the conflict stays
    drain(conn)
    row = item(conn, second)
    assert row["status"] == "failed" and row["rounds"] == mergequeue.MAX_ROUNDS
    assert "could not settle" in row["reason"] and "app.py" in row["reason"]
    assert row["problem"] == "conflict" and mergequeue.problem_files(row)[0] == ["app.py"]
    assert not worktree.in_merge(Path(run["worktree"])) and not worktree.merge_dir(f"SITE-{second}").exists()
    assert (repo / "app.py").read_text() == "line one\nshared line A\nline three\n" and no_merge_head(repo)
    assert item(conn, first)["status"] == "merged"


# --------------------------------------------------------------- the pages


@pytest.fixture
def app(env):
    return create_app(7878)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


def test_review_and_home_show_the_queue_and_a_failure_in_plain_words(client, app, conn, project, repo):
    first, _ = work(conn, project, "First task", {"other.py": "first\n"})
    second, _ = work(conn, project, "Second task", {"new.py": "second\n"})
    token = app.state.token
    for task in (first, second):
        assert client.post(f"/tasks/{task}/accept", data={"_token": token}, follow_redirects=False).status_code == 303
    page = client.get(f"/tasks/{second}").text
    assert "Queued for merge (2nd)" in page and "Accept (merge)" not in page and "Remove from queue" in page
    home = client.get("/").text
    assert "Merge queue" in home and "Queued for merge (1st)" in home and f"SITE-{first}" in home

    git(repo, "checkout", "--quiet", "--detach")
    drain(conn)
    failed = item(conn, first)
    assert failed["status"] == "failed"
    page = client.get(f"/tasks/{first}").text
    assert "Merge failed" in page and "detached HEAD" in page
    assert f"/merge/{failed['id']}/retry" in page and f"/merge/{failed['id']}/return" in page
    home = client.get("/").text
    assert "Return to agent" in home and "Retry" in home and "detached HEAD" in home
    # Retry from the page puts it back in line
    git(repo, "checkout", "--quiet", "main")
    response = client.post(f"/merge/{failed['id']}/retry", data={"_token": token}, follow_redirects=False)
    assert response.status_code == 303
    drain(conn)
    assert item(conn, first)["status"] == "merged"


def test_an_empty_run_has_no_accept_button(client, conn, project, repo):
    task, _ = work(conn, project, "Nothing to see", {})
    page = client.get(f"/tasks/{task}").text
    assert "Accept (merge)" not in page and "Nothing to merge" in page


def test_a_run_of_the_queue_is_labelled_on_its_run_page(client, conn, project, repo, env):
    first, _ = work(conn, project, "Add retries", {"app.py": "line one\nshared line A\nline three\n"})
    second, _ = work(conn, project, "Add timeouts", {"app.py": "line one\nshared line B\nline three\n"})
    script(env, {"app.py": "merged\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    drain(conn)
    resolve = conn.execute("SELECT id FROM runs WHERE purpose = 'merge_conflict'").fetchone()
    assert "resolving merge conflict" in client.get(f"/runs/{resolve['id']}").text


def test_project_settings_save_the_check_and_auto_merge(client, app, conn, project):
    token = app.state.token
    response = client.post(f"/projects/{project}/merge",
                           data={"_token": token, "check_command": "uv run pytest -q", "auto_merge": "",
                                 "next": f"/projects/{project}/edit"}, follow_redirects=False)
    assert response.status_code == 303
    row = conn.execute("SELECT check_command, auto_merge FROM projects WHERE id = ?", (project,)).fetchone()
    assert row["check_command"] == "uv run pytest -q" and row["auto_merge"] is None
    assert mergequeue.auto_merge_on(conn.execute("SELECT * FROM projects WHERE id = ?", (project,)).fetchone())
    assert "uv run pytest -q" in client.get(f"/projects/{project}/edit").text
    with pytest.raises(store.Invalid):
        store.set_project_merge(conn, project, "one\ntwo", "")
    with pytest.raises(store.Invalid):
        store.set_project_merge(conn, project, "x" * 501, "")


# ---------------------------------------------------- CLI, cleanup, safety


def test_the_cli_merge_goes_through_the_same_queue(conn, project, repo, capsys):
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    cli.main(["merge", f"SITE-{task}"])
    out = capsys.readouterr().out
    assert f"SITE-{task} is in the merge queue (1st)" in out
    assert item(conn, task)["source"] == "cli" and git(repo, "log", "--format=%s").count("Merge SITE") == 0
    cli.main(["merge"])
    assert "Queued for merge (1st)" in capsys.readouterr().out
    drain(conn)
    assert item(conn, task)["status"] == "merged"
    with pytest.raises(SystemExit):
        cli.main(["merge", f"SITE-{task}"])  # not in Review with changes any more: a clear message, no traceback


def test_discard_is_refused_while_the_queue_works_on_the_changes(conn, project, repo):
    from vibetrack import runchanges

    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    mergequeue.enqueue(conn, task)
    with pytest.raises(store.Invalid, match="merge queue"):
        runchanges.discard(conn, task)


def test_the_branch_of_a_merged_run_goes_after_worktree_days(conn, project, repo):
    task, run = work(conn, project, "Change other", {"other.py": "x\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert worktree.branch_exists(repo, run["branch"])
    assert housekeeping.prune_merged_branches(conn, days=14) == 0  # just merged: kept
    assert housekeeping.prune_merged_branches(conn, now=time.time() + 15 * 86400, days=14) == 1
    assert not worktree.branch_exists(repo, run["branch"])
    assert git(repo, "status", "--porcelain") == ""


def test_merged_runs_are_not_listed_as_overlapping_branches(conn, project, repo):
    from vibetrack import runchanges

    first, _ = work(conn, project, "First", {"other.py": "first\n"})
    second, _ = work(conn, project, "Second", {"other.py": "second\n"})
    assert runchanges.overlaps(conn)  # two unmerged branches change other.py
    mergequeue.enqueue(conn, first)
    drain(conn)
    assert item(conn, first)["status"] == "merged"
    assert runchanges.overlaps(conn) == {}


# ------------------------------------- the merge worktree, the daemon's own code


def make_package(repo, text="VALUE = 1\n"):
    package = repo / "src" / "vibetrack"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("")
    (package / "db.py").write_text(text)
    commit_all(repo, "a package")
    return package


def importable(repo) -> subprocess.CompletedProcess:
    """`import vibetrack.db` from the working copy's own sources."""
    return subprocess.run([sys.executable, "-c", "import vibetrack.db, sys; print(vibetrack.db.__file__)"],
                          cwd=repo, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(repo / "src")})


def test_the_merge_is_built_in_its_own_worktree_and_main_only_moves_forward(conn, project, repo, env):
    make_package(repo)
    first, _ = work(conn, project, "A", {"src/vibetrack/db.py": "VALUE = 'a'\n"})
    second, run = work(conn, project, "B", {"src/vibetrack/db.py": "VALUE = 'b'\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    stopping = threading.Event()
    assert mergequeue.process_next(conn, stopping) is not None  # the first one merges cleanly
    head = git(repo, "rev-parse", "HEAD")
    assert mergequeue.process_next(conn, stopping) is not None  # the second one conflicts
    row = item(conn, second)
    assert row["status"] == "resolving"
    mroot = worktree.merge_dir(f"SITE-{second}")
    # the conflict is in the merge worktree, on merge/SITE-N made from main ...
    assert worktree.in_merge(mroot) and worktree.current_branch(mroot) == f"merge/SITE-{second}"
    assert "<<<<<<<" in (mroot / "src" / "vibetrack" / "db.py").read_text()
    # ... while the working copy is untouched and its code still imports
    assert no_merge_head(repo) and git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "HEAD") == head
    assert "<<<<<<<" not in (repo / "src" / "vibetrack" / "db.py").read_text()
    done = importable(repo)
    assert done.returncode == 0 and str(repo) in done.stdout
    script(env, {"src/vibetrack/db.py": "VALUE = 'a and b'\n"})
    drain(conn)
    merged = item(conn, second)
    assert merged["status"] == "merged" and merged["base_sha"] == head
    # main moved by a fast-forward to the finished merge commit, made from main as it was
    assert git(repo, "rev-parse", "HEAD") == merged["merge_sha"]
    assert git(repo, "rev-parse", f"{merged['merge_sha']}^1") == head
    assert "Fast-forward" in git(repo, "reflog", "-1", "--format=%gs", "main")
    assert (repo / "src" / "vibetrack" / "db.py").read_text() == "VALUE = 'a and b'\n"
    assert not mroot.exists() and not worktree.branch_exists(repo, f"merge/SITE-{second}")


def test_main_moving_on_during_the_check_rebuilds_the_merge_on_top(conn, project, repo, env):
    flag = env / "moved"
    # the check commits to main the first time it runs: main moves while the merge is checked
    check = env / "check.sh"
    check.write_text(f"test -f '{flag}' || {{ touch '{flag}'; cd '{repo}' && echo late > late.txt "
                     f"&& git add late.txt && git -c user.name=T -c user.email=t@x commit -qm late; }}\n")
    with_check(conn, project, f"sh '{check}'", auto="0")
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "merged" and row["loops"] == 1
    assert (repo / "late.txt").exists() and (repo / "other.py").read_text() == "x\n"
    assert git(repo, "rev-parse", "HEAD") == row["merge_sha"] and no_merge_head(repo)


def test_a_merge_of_the_daemons_own_code_asks_for_a_restart(conn, project, repo, monkeypatch):
    from vibetrack import restart

    package = make_package(repo)
    monkeypatch.setattr(restart, "package_dir", lambda: package)  # the daemon runs from this repository
    task, _ = work(conn, project, "Change the docs", {"README.md": "docs\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged" and restart.pending(conn) is None  # not its code
    task, _ = work(conn, project, "Change the code", {"src/vibetrack/db.py": "VALUE = 2\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged"
    pending = restart.pending(conn)
    assert pending is not None and f"merge SITE-{task}" in pending["command"]
    body = conn.execute("SELECT body FROM comments WHERE task_id = ? ORDER BY id DESC", (task,)).fetchone()["body"]
    assert "restart --wait" in body


def test_a_merge_in_another_repository_never_restarts_the_daemon(conn, project, repo, env, monkeypatch):
    from vibetrack import restart

    other = env / "elsewhere"
    other.mkdir()
    git(other, "init", "--quiet", "-b", "main")
    package = make_package(other)
    monkeypatch.setattr(restart, "package_dir", lambda: package)
    make_package(repo)
    task, _ = work(conn, project, "Change the code", {"src/vibetrack/db.py": "VALUE = 2\n"})
    mergequeue.enqueue(conn, task)
    drain(conn)
    assert item(conn, task)["status"] == "merged" and restart.pending(conn) is None


def test_the_merge_worker_takes_no_new_item_once_a_restart_is_pending(conn, project, repo):
    from vibetrack import restart

    first, _ = work(conn, project, "First", {"other.py": "first\n"})
    mergequeue.enqueue(conn, first)
    restart.request_soft(conn, "test")
    daemon = scheduler.Daemon(workers=1)
    try:
        daemon.merging = True  # what dispatch_merge sets before it hands the pass over
        daemon.merge_pass()
        assert item(conn, first)["status"] == "queued" and not daemon.merging
    finally:
        daemon.stop()


def test_the_agent_continues_its_session_in_the_merge_worktree(conn, project, repo, env):
    from vibetrack import agents

    first, _ = work(conn, project, "Add retries", {"app.py": "line one\nshared line A\nline three\n"})
    second, run = work(conn, project, "Add timeouts", {"app.py": "line one\nshared line B\nline three\n"})
    session = agents.session_file(run["session_id"], run["worktree"])
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_text("{}\n")
    script(env, {"app.py": "line one\nshared line A and B\nline three\n"})
    mergequeue.enqueue(conn, first)
    mergequeue.enqueue(conn, second)
    drain(conn)
    resolve = conn.execute("SELECT * FROM runs WHERE task_id = ? AND purpose = 'merge_conflict'", (second,)).fetchone()
    assert resolve["session_id"] == run["session_id"]  # resumed, not a new session
    assert agents.session_exists(run["session_id"], str(worktree.merge_dir(f"SITE-{second}")))
    assert item(conn, second)["status"] == "merged"


def test_housekeeping_removes_merge_worktrees_nobody_waits_for(conn, project, repo):
    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    mroot = worktree.merge_dir(f"SITE-{task}")
    worktree.fresh_worktree(repo, mroot, f"merge/SITE-{task}", git(repo, "rev-parse", "HEAD"))
    mergequeue.enqueue(conn, task)
    assert mergequeue.prune_worktrees(conn) == 0  # its item waits: kept
    mergequeue.cancel(conn, item(conn, task)["id"])
    assert mergequeue.prune_worktrees(conn) == 1
    assert not mroot.exists() and not worktree.branch_exists(repo, f"merge/SITE-{task}")


def test_pages_come_from_the_code_the_server_started_with(client, conn, project, repo):
    """A merge changes templates and views under a running daemon: until it restarts, the
    pages and static files are the ones it started with, not a mix that ends in a 500."""
    from vibetrack.web import app as web

    task, _ = work(conn, project, "Change other", {"other.py": "x\n"})
    templates, static = web.HERE / "templates", web.HERE / "static"
    pages = [f"/tasks/{task}", "/", "/static/app.css", "/static/app.js"]
    before = [client.get(url) for url in pages]
    assert all(r.status_code == 200 for r in before)
    moved = {folder: folder.with_name(folder.name + ".merge-test") for folder in (templates, static)}
    for folder, aside in moved.items():
        folder.rename(aside)
    try:
        # what the merged code would bring: templates that need context the old views never give
        (templates / "partials").mkdir(parents=True)
        for name in ("base.html", "task.html", "home.html", "partials/review_changes.html"):
            (templates / name).write_text("{{ a_variable_only_the_new_views_pass }}")
        static.mkdir()
        (static / "app.css").write_text("/* new */")
        after = [client.get(url) for url in pages]
        assert [r.status_code for r in after] == [200] * len(pages)
        assert [r.content for r in after[2:]] == [r.content for r in before[2:]]
        assert "a_variable_only_the_new_views_pass" not in after[0].text
        etag = after[2].headers["etag"]
        assert client.get("/static/app.css", headers={"If-None-Match": etag}).status_code == 304
    finally:
        for folder, aside in moved.items():
            shutil.rmtree(folder, ignore_errors=True)
            aside.rename(folder)
    assert all(name in sys.modules for name in ("vibetrack.mergequeue", "vibetrack.web.update_routes",
                                                "vibetrack.housekeeping", "vibetrack.runchanges"))


def test_a_task_handed_to_a_person_never_wakes_an_agent_in_the_merge_queue(conn, project, repo, env):
    # an agent did the work, then the task went to a person: the queue still merges it,
    # but a failing check is the person's to fix, not an agent's
    with_check(conn, project, auto="0")
    task, _ = work(conn, project, "Change app", {"app.py": "bad\n"})
    ann = store.create_person(conn, "Ann")
    store.set_task_assignee(conn, task, ann)
    head = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn)
    row = item(conn, task)
    assert row["status"] == "failed" and row["fixes"] == 0 and row["problem"] == "check"
    assert "assigned to Ann, a person" in row["reason"] and "nothing was merged" in row["reason"]
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ? AND purpose IS NOT NULL",
                        (task,)).fetchone()[0] == 0
    assert git(repo, "rev-parse", "HEAD") == head and no_merge_head(repo)
    with pytest.raises(store.Invalid, match="assigned to Ann, a person"):
        mergequeue.return_to_agent(conn, row["id"])


# ------------------------------------------------------------- owner's data


def test_values_of_an_attachment_stop_the_merge_and_go_back_to_the_agent(conn, project, repo):
    task, run = work(conn, project, "Load receipts", {"loader.py": "def load(): ...\n",
                                                     "fixture.py": "DOC = '00\u0426\u0411-000042'\n"})
    store.add_attachment(conn, task, "receipts.csv", "doc;qty\n00\u0426\u0411-000042;2\n".encode())
    before = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn, rounds=1)
    row = item(conn, task)
    assert row["status"] == "failed" and row["problem"] == "data"
    assert "fixture.py:1" in row["reason"] and "00\u0446\u0431-000042" in row["reason"]
    assert git(repo, "rev-parse", "HEAD") == before and not (repo / "fixture.py").exists()  # main untouched
    back = conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    assert back["id"] != run["id"] and back["purpose"] == "merge_return" and back["status"] == "queued"
    assert "made-up values" in back["message"] and "fixture.py:1" in back["message"]


def test_a_new_data_file_stops_the_merge(conn, project, repo):
    task, _ = work(conn, project, "Export", {"export.xlsx": "not really a workbook\n"})
    mergequeue.enqueue(conn, task)
    drain(conn, rounds=1)
    row = item(conn, task)
    assert row["status"] == "failed" and "`export.xlsx` is a data file" in row["reason"]
    assert not (repo / "export.xlsx").exists()


def test_an_untracked_copy_of_the_agents_new_file_does_not_stop_the_merge(conn, project, repo):
    """A file the owner's working copy holds untracked, byte for byte what the
    merge adds (a leftover of an earlier merge): git would refuse to overwrite
    it on every Retry. It is taken away and the merge goes through."""
    task, _ = work(conn, project, "Banner", {"banner.ts": "export const X = 1;\n", "other.ts": "y\n"})
    (repo / "banner.ts").write_text("export const X = 1;\n")
    mergequeue.enqueue(conn, task)
    drain(conn, rounds=1)
    assert item(conn, task)["status"] == "merged"
    assert (repo / "banner.ts").read_text() == "export const X = 1;\n"
    assert git(repo, "status", "--porcelain").strip() == ""


def test_an_untracked_file_that_differs_still_stops_the_merge_and_stays(conn, project, repo):
    task, _ = work(conn, project, "Banner", {"banner.ts": "export const X = 1;\n", "same.ts": "s\n"})
    (repo / "banner.ts").write_text("my own draft\n")
    (repo / "same.ts").write_text("s\n")  # identical, but the move fails anyway: it is put back
    before = git(repo, "rev-parse", "HEAD")
    mergequeue.enqueue(conn, task)
    drain(conn, rounds=1)
    row = item(conn, task)
    assert row["status"] == "failed" and "banner.ts" in row["detail"]
    assert git(repo, "rev-parse", "HEAD") == before
    assert (repo / "banner.ts").read_text() == "my own draft\n" and (repo / "same.ts").read_text() == "s\n"
