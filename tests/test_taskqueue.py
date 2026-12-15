"""The To do queue: an agent takes as many tasks at once as its `max_parallel`
allows, and runs in git worktrees of one repository go side by side."""

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from vibetrack import db, runchanges, runner, settings, store, taskqueue, usage

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
IDENT = ("-c", "user.name=T", "-c", "user.email=t@example.com")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def project(conn, tmp_path, key):
    folder = tmp_path / key
    folder.mkdir()
    return store.create_project(conn, key, key, [str(folder)])


def todo(conn, project_id, title="t", agent_id=None):
    return store.create_task(conn, project_id, title, "do it", agent_id=agent_id)


def active_runs(conn):
    return conn.execute("SELECT task_id, agent_id FROM runs WHERE status IN ('queued', 'running')").fetchall()


def test_one_agent_takes_one_task_at_a_time(conn, tmp_path):
    agent = store.create_agent(conn, "Backend")
    first = todo(conn, project(conn, tmp_path, "AA"), "first", agent)
    second = todo(conn, project(conn, tmp_path, "BB"), "second", agent)
    taken = taskqueue.claim(conn, workers=5)
    assert len(taken) == 1
    assert [r["task_id"] for r in active_runs(conn)] == [first]
    assert store.get_task(conn, second)["status"] == "todo"
    # still waiting on the next ticks while the agent is busy
    assert taskqueue.claim(conn, workers=5) == []
    entry = next(e for e in taskqueue.plan(conn, 5)["entries"] if e["task_id"] == second)
    assert (entry["reason"], entry["take"]) == ("agent", False)
    assert entry["blocker"].endswith(f"-{first}")
    assert taskqueue.describe(entry) == "Waits: agent Backend is busy (1 of 1)"


def test_the_next_task_starts_once_the_agent_is_free(conn, tmp_path):
    agent = store.create_agent(conn, "Backend")
    first = todo(conn, project(conn, tmp_path, "AA"), "first", agent)
    second = todo(conn, project(conn, tmp_path, "BB"), "second", agent)
    taskqueue.claim(conn, workers=5)
    conn.execute("UPDATE runs SET status = 'ok', finished_at = ? WHERE task_id = ?", (db.now(), first))
    assert len(taskqueue.claim(conn, workers=5)) == 1
    assert [r["task_id"] for r in active_runs(conn)] == [second]


def test_different_agents_work_in_parallel(conn, tmp_path):
    one, two = store.create_agent(conn, "Backend"), store.create_agent(conn, "Frontend")
    todo(conn, project(conn, tmp_path, "AA"), "first", one)
    todo(conn, project(conn, tmp_path, "BB"), "second", two)
    assert len(taskqueue.claim(conn, workers=5)) == 2
    assert {r["agent_id"] for r in active_runs(conn)} == {one, two}


def test_tasks_without_their_own_agent_share_the_default_one(conn, tmp_path):
    first = todo(conn, project(conn, tmp_path, "AA"), "first")
    todo(conn, project(conn, tmp_path, "BB"), "second")
    assert len(taskqueue.claim(conn, workers=5)) == 1
    assert [r["task_id"] for r in active_runs(conn)] == [first]


def test_a_manual_run_keeps_its_agent_busy(conn, tmp_path):
    agent = store.create_agent(conn, "Backend")
    manual = todo(conn, project(conn, tmp_path, "AA"), "manual", agent)
    store.run_now(conn, manual)
    waiting = todo(conn, project(conn, tmp_path, "BB"), "waiting", agent)
    assert taskqueue.claim(conn, workers=5) == []
    assert store.get_task(conn, waiting)["status"] == "todo"


def test_a_run_queued_without_an_agent_counts_for_the_tasks_agent(conn, tmp_path):
    agent = store.create_agent(conn, "Backend")
    running = todo(conn, project(conn, tmp_path, "AA"), "running", agent)
    db.queue_run(conn, running, "manual")  # agent_id left empty
    todo(conn, project(conn, tmp_path, "BB"), "waiting", agent)
    assert taskqueue.claim(conn, workers=5) == []


# ------------------------------------------------- git: parallel worktrees


def git(folder, *args) -> str:
    done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """The developer's git configuration and `claude` stay out of the tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))


def make_repo(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    git(folder, "init", "--quiet", "-b", "main")
    (folder / "app.py").write_text("print('hello')\n")
    git(folder, "add", "-A")
    git(folder, *IDENT, "commit", "--quiet", "-m", "first")
    return folder


def git_project(conn, tmp_path, key, *names):
    folders = [make_repo(tmp_path, name) for name in names]
    return store.create_project(conn, key, key, [str(f) for f in folders]), folders


def worktree_of(conn, run_id):
    return conn.execute("SELECT worktree, branch FROM runs WHERE id = ?", (run_id,)).fetchone()


def test_two_tasks_of_one_git_repository_start_together_in_their_own_worktrees(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend", max_parallel=2)
    project_id, (repo,) = git_project(conn, tmp_path, "AA", "repo")
    first = store.create_task(conn, project_id, "first", "WRITE one", agent_id=agent)
    second = store.create_task(conn, project_id, "second", "WRITE two", agent_id=agent)
    third = store.create_task(conn, project_id, "third", "WRITE three", agent_id=agent)
    taken = taskqueue.claim(conn, workers=5)  # one tick
    assert len(taken) == 2 and sorted(r["task_id"] for r in active_runs(conn)) == [first, second]
    # the third waits for the agent: both of its places are taken
    entry = next(e for e in taskqueue.plan(conn, 5)["entries"] if e["task_id"] == third)
    assert (entry["reason"], entry["busy"], entry["limit"]) == ("agent", 2, 2)
    assert taskqueue.describe(entry) == "Waits: agent Backend is busy (2 of 2)"
    # each run really works in a worktree of its own
    for run_id in taken:
        assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    roots = [Path(worktree_of(conn, run_id)["worktree"]) for run_id in taken]
    assert len(set(roots)) == 2 and all(root.is_dir() and root != repo for root in roots)
    assert [(root / "agent.txt").read_text().strip() for root in roots] == [str(r.resolve()) for r in roots]
    assert not (repo / "agent.txt").exists()


def test_the_default_of_one_task_per_agent_still_holds_in_a_git_repository(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend")  # max_parallel 1
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    store.create_task(conn, project_id, "first", "x", agent_id=agent)
    store.create_task(conn, project_id, "second", "x", agent_id=agent)
    assert len(taskqueue.claim(conn, workers=5)) == 1
    assert store.get_agent(conn, agent)["max_parallel"] == 1


def test_different_agents_share_a_git_repository(conn, tmp_path, isolated):
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    store.create_task(conn, project_id, "first", "x", agent_id=one)
    store.create_task(conn, project_id, "second", "x", agent_id=two)
    assert len(taskqueue.claim(conn, workers=5)) == 2


def test_workers_one_is_the_sequential_mode_again(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend", max_parallel=3)
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    for n in range(3):
        store.create_task(conn, project_id, f"t{n}", "x", agent_id=agent)
    assert len(taskqueue.claim(conn, workers=1)) == 1
    entries = taskqueue.plan(conn, 1)["entries"]
    assert [(e["reason"], e["position"]) for e in entries] == [("workers", 1), ("workers", 2)]
    assert taskqueue.describe(entries[0]) == "#1 in queue · waits: the only slot is busy"
    assert len(taskqueue.claim(conn, workers=1)) == 0


def test_a_card_says_when_every_slot_is_taken(conn, tmp_path, isolated):
    agents_ = [store.create_agent(conn, name) for name in ("A", "B", "C", "D")]
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    for agent in agents_:
        store.create_task(conn, project_id, "t", "x", agent_id=agent)
    assert len(taskqueue.claim(conn, workers=3)) == 3
    entry = taskqueue.plan(conn, 3)["entries"][0]
    assert (entry["reason"], entry["take"]) == ("workers", False)
    assert taskqueue.describe(entry) == "#1 in queue · waits: all 3 slots are busy"


def test_a_project_that_allows_runs_without_git_keeps_one_run_per_folder(conn, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    project_id = store.create_project(conn, "AA", "AA", [str(folder)])
    store.set_project_allow_no_git(conn, project_id, True)
    one, two = store.create_agent(conn, "One", max_parallel=2), store.create_agent(conn, "Two")
    first = store.create_task(conn, project_id, "first", "x", agent_id=one)
    second = store.create_task(conn, project_id, "second", "x", agent_id=two)
    assert len(taskqueue.claim(conn, workers=5)) == 1 and [r["task_id"] for r in active_runs(conn)] == [first]
    entry = next(e for e in taskqueue.plan(conn, 5)["entries"] if e["task_id"] == second)
    assert (entry["reason"], entry["blocker"]) == ("repo", f"AA-{first}")
    assert taskqueue.describe(entry) == f"Waits: repository without isolation is busy (AA-{first})"


def test_an_added_repository_is_isolated_too_so_both_run(conn, tmp_path, isolated):
    # AA works in `main` and gets a worktree of `shared` too (siderepos.py); BB uses `shared` as its first repository
    project_a, (main, shared) = git_project(conn, tmp_path, "AA", "main", "shared")
    project_b = store.create_project(conn, "BB", "BB", [str(shared)])
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    store.create_task(conn, project_a, "first", "x", agent_id=one)
    store.create_task(conn, project_b, "second", "x", agent_id=two)
    assert len(taskqueue.claim(conn, workers=5)) == 2


def test_two_projects_that_add_the_same_repository_run_together(conn, tmp_path, isolated):
    project_a, (main_a, shared) = git_project(conn, tmp_path, "AA", "main_a", "shared")
    project_b = store.create_project(conn, "BB", "BB", [str(make_repo(tmp_path, "main_b")), str(shared)])
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    store.create_task(conn, project_a, "first", "x", agent_id=one)
    store.create_task(conn, project_b, "second", "x", agent_id=two)
    assert len(taskqueue.claim(conn, workers=5)) == 2


def test_an_added_folder_outside_git_is_changed_in_place_and_stays_locked(conn, tmp_path, isolated):
    project_a, (main_a,) = git_project(conn, tmp_path, "AA", "main_a")
    plain = tmp_path / "plain"
    plain.mkdir()
    conn.execute("INSERT INTO repos (project_id, path, label) VALUES (?, ?, 'plain')", (project_a, str(plain)))
    project_b = store.create_project(conn, "BB", "BB", [str(make_repo(tmp_path, "main_b")), str(plain)])
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    store.create_task(conn, project_a, "first", "x", agent_id=one)
    store.create_task(conn, project_b, "second", "x", agent_id=two)
    assert len(taskqueue.claim(conn, workers=5)) == 1


def test_tasks_in_different_repositories_of_a_project_run_together(conn, tmp_path, isolated):
    project_id, (front, back) = git_project(conn, tmp_path, "AA", "front", "back")
    repo_ids = {r["path"]: r["id"] for r in conn.execute("SELECT id, path FROM repos WHERE project_id = ?", (project_id,))}
    one, two = store.create_agent(conn, "One"), store.create_agent(conn, "Two")
    store.create_task(conn, project_id, "first", "x", agent_id=one, repo_id=repo_ids[str(front)])
    store.create_task(conn, project_id, "second", "x", agent_id=two, repo_id=repo_ids[str(back)])
    # each run has worktrees of both repositories: nothing is changed in place
    assert len(taskqueue.claim(conn, workers=5)) == 2


# ------------------------------------------------------ the usage limit


def test_above_80_percent_one_new_run_starts_per_tick(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend", max_parallel=3)
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    for n in range(3):
        store.create_task(conn, project_id, f"t{n}", "x", agent_id=agent)
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.85, "resets_at": db.now() + 3600}}})
    assert len(taskqueue.claim(conn, workers=5)) == 1  # the first tick
    planned = taskqueue.plan(conn, 5)
    assert planned["throttle"] == 85
    assert len(taskqueue.claim(conn, workers=5)) == 1  # the next tick takes the next one
    assert len(active_runs(conn)) == 2
    assert taskqueue.plan(conn, 5)["entries"][0]["take"]  # the third is next, one tick later
    assert len(taskqueue.claim(conn, workers=5)) == 1 and len(active_runs(conn)) == 3


def test_the_throttle_names_itself_on_a_card_that_waits_for_the_next_tick(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend", max_parallel=3)
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    for n in range(2):
        store.create_task(conn, project_id, f"t{n}", "x", agent_id=agent)
    usage.save(conn, {"windows": {"seven_day": {"utilization": 0.9, "resets_at": db.now() + 3600}}})
    first, second = taskqueue.plan(conn, 5)["entries"]
    assert first["take"] and not second["take"] and second["reason"] == "throttle"
    assert taskqueue.describe(second) == "#2 in queue · waits: usage is over 90%, one new run per tick"


def test_below_80_percent_or_an_old_figure_does_not_throttle(conn, tmp_path, isolated):
    agent = store.create_agent(conn, "Backend", max_parallel=3)
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    for n in range(3):
        store.create_task(conn, project_id, f"t{n}", "x", agent_id=agent)
    now = db.now()
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.79, "resets_at": now + 3600}}})
    assert taskqueue.plan(conn, 5, now)["throttle"] is None
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.95, "resets_at": now - 10}}})  # reset since
    assert taskqueue.plan(conn, 5, now)["throttle"] is None
    assert len(taskqueue.claim(conn, workers=5, now=now)) == 3


# ------------------------------------------------------------ the workers


def test_workers_is_a_setting_from_1_to_8_with_the_default_4(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_WORKERS", raising=False)
    assert settings.lookup("workers") == (4, "default")
    settings.save("workers", 5)
    assert settings.lookup("workers") == (5, "file")
    monkeypatch.setenv("VIBETRACK_WORKERS", "2")
    assert settings.lookup("workers") == (2, "env") and settings.workers() == 2
    for bad in ("0", "9", "-1", "many", "2.5"):
        monkeypatch.setenv("VIBETRACK_WORKERS", bad)
        assert settings.lookup("workers") == (5, "file"), bad  # out of range: ignored
    assert settings.parse("workers", "8") == 8 and settings.parse("workers", "0") is None
    # retention settings still take 0 (keep everything)
    assert settings.parse("log_days", "0") == 0


def test_the_daemon_reads_workers_when_it_starts_and_records_them(conn, tmp_path, monkeypatch):
    from vibetrack import scheduler
    monkeypatch.setenv("VIBETRACK_WORKERS", "4")
    daemon = scheduler.Daemon()
    assert daemon.workers == 4 and daemon.pool._max_workers == 4
    assert scheduler.Daemon(workers=2).workers == 2
    daemon.pool.shutdown()
    db.set_meta(conn, taskqueue.WORKERS_KEY, "4")
    monkeypatch.setenv("VIBETRACK_WORKERS", "6")
    assert taskqueue.workers_now(conn) == 4  # what the running daemon was started with


def test_the_launchd_plist_carries_workers_from_the_environment(monkeypatch, tmp_path):
    from vibetrack import launchd
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VIBETRACK_WORKERS", "6")
    assert launchd.build_plist()["EnvironmentVariables"]["VIBETRACK_WORKERS"] == "6"
    monkeypatch.setenv("VIBETRACK_WORKERS", "99")
    assert "VIBETRACK_WORKERS" not in launchd.build_plist()["EnvironmentVariables"]


# ------------------------------------------------------------- overlaps


def run_in_worktree(conn, task_id, filename):
    run_id = db.queue_run(conn, task_id, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    root = Path(worktree_of(conn, run_id)["worktree"])
    # the agent wrote agent.txt so that its worktree is kept (an empty run's is removed)
    (root / "agent.txt").unlink()
    (root / filename).write_text(f"{task_id}\n")
    return run_id


def test_branches_that_change_the_same_files_point_at_each_other(conn, tmp_path, isolated):
    project_id, (repo,) = git_project(conn, tmp_path, "AA", "repo")
    first = store.create_task(conn, project_id, "first", "WRITE")
    second = store.create_task(conn, project_id, "second", "WRITE")
    third = store.create_task(conn, project_id, "third", "WRITE")
    for task_id, filename in ((first, "shared.py"), (second, "shared.py"), (third, "alone.py")):
        run_in_worktree(conn, task_id, filename)
        store.set_status(conn, task_id, "review")
    found = runchanges.overlaps(conn)
    assert [o["ref"] for o in found[first]] == [f"AA-{second}"]
    assert found[first][0]["files"] == ["shared.py"]
    assert [o["ref"] for o in found[second]] == [f"AA-{first}"]
    assert third not in found  # no shared file
    # once a branch is merged or discarded it no longer overlaps
    runchanges.discard(conn, second)
    runchanges._files.clear()
    assert runchanges.overlaps(conn) == {}


def test_runs_of_other_repositories_never_overlap(conn, tmp_path, isolated):
    project_a, _ = git_project(conn, tmp_path, "AA", "one")
    project_b, _ = git_project(conn, tmp_path, "BB", "two")
    first = store.create_task(conn, project_a, "first", "WRITE")
    second = store.create_task(conn, project_b, "second", "WRITE")
    for task_id in (first, second):
        run_in_worktree(conn, task_id, "shared.py")
    assert runchanges.overlaps(conn) == {}


def test_a_run_that_is_finished_and_closed_is_not_compared(conn, tmp_path, isolated):
    project_id, _ = git_project(conn, tmp_path, "AA", "repo")
    first = store.create_task(conn, project_id, "first", "WRITE")
    second = store.create_task(conn, project_id, "second", "WRITE")
    for task_id in (first, second):
        run_in_worktree(conn, task_id, "shared.py")
    store.set_status(conn, second, "done")
    assert runchanges.overlaps(conn) == {}
