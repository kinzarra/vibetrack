"""Folder locks (repolock.py): runs in git worktrees of one repository go
side by side; a folder the agent changes in place (no git, `--add-dir`)
takes one run at a time.

The fake `claude` of tests/fake_claude.py (a prompt with PAUSE takes a
moment; FAKE_CLAUDE_TIMES collects when each run started and ended), plain
folders or small real git repositories, and a temporary VIBETRACK_HOME. The
real `claude` is never started."""

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import logged_in, plain_project

from vibetrack import db, repolock, runner, scheduler, store, taskqueue
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
BASE = "http://127.0.0.1:7878"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("FAKE_CLAUDE_TIMES", str(tmp_path / "times.jsonl"))
    monkeypatch.setenv("FAKE_CLAUDE_PAUSE", "0.8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


@pytest.fixture
def conn(env):
    connection = db.connect()
    yield connection
    connection.close()


def folder(env, name) -> str:
    path = env / name
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def project(conn, env, key, *names) -> int:
    """A project of plain folders (no git): every folder is changed in place."""
    return plain_project(conn, key, key, [folder(env, n) for n in names])


def git_repo(env, name) -> str:
    path = folder(env, name)
    for args in (("init", "--quiet", "-b", "main"),
                 ("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--quiet", "--allow-empty",
                  "-m", "first")):
        subprocess.run(["git", "-C", path, *args], check=True, capture_output=True)
    return path


def git_project(conn, env, key, *folders) -> int:
    """A project whose first folder is a git repository (runs get a worktree
    of it); `folders` are names under env, the first one made a repository."""
    first, *rest = folders
    return plain_project(conn, key, key, [git_repo(env, first)] + [folder(env, n) for n in rest])


def stored(conn, run_id) -> dict:
    return json.loads(run_row(conn, run_id)["repo_keys"])


def started(conn, project_id, prompt) -> int:
    """A task started with Run (outside the To do queue): its queued run id."""
    task = store.create_task(conn, project_id, prompt, prompt)
    return store.run_now(conn, task)


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def times(env) -> dict[str, dict]:
    path = env / "times.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return {row["prompt"]: row for row in rows}


def overlapped(a: dict, b: dict) -> bool:
    return a["start"] < b["end"] and b["start"] < a["end"]


@contextmanager
def daemon(workers=scheduler.WORKERS):
    """The scheduler's loop in a thread, ticking fast."""
    running = scheduler.Daemon(tick_sec=0.1, workers=workers)
    thread = threading.Thread(target=running.loop, daemon=True)
    thread.start()
    try:
        yield running
    finally:
        running.stop()
        thread.join(timeout=20)


def wait_until(check, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def all_ended(conn, run_ids) -> bool:
    return all(run_row(conn, r)["status"] not in db.ACTIVE for r in run_ids)


def execute(run_id):
    return runner.execute(run_id, threading.Event(), runner.Registry())


# ------------------------------------------------------------- the keys


def test_the_key_is_the_real_path(env):
    real = Path(folder(env, "code/site"))
    (env / "link").symlink_to(real)
    assert repolock.key(env / "link") == repolock.key(real) == str(real.resolve())
    assert repolock.key(f"{real}/../site/") == str(real.resolve())
    assert repolock.keys([real, env / "link", real]) == (str(real.resolve()),)


def test_folders_collide_when_equal_or_nested():
    assert repolock.overlap(["/code/site"], ["/code/site"])
    assert repolock.overlap(["/code/mono"], ["/x", "/code/mono/web"])
    assert repolock.overlap(["/code/mono/web"], ["/code/mono"])
    assert not repolock.overlap(["/code/site"], ["/code/site2"])  # a prefix is not a parent
    assert not repolock.overlap(["/code/a"], ["/code/b"])
    assert not repolock.overlap([], ["/code/a"])


def test_worktrees_collide_only_with_work_in_place():
    wt = repolock.Layout(isolated=("/code/site",))
    other_wt = repolock.Layout(isolated=("/code/site",))
    in_place = repolock.Layout(exclusive=("/code/site",))
    nested = repolock.Layout(exclusive=("/code/site/docs",))
    assert not wt.collides(other_wt)  # two worktrees of one repository
    assert wt.collides(in_place) and in_place.collides(wt)  # its worktree is made from that folder
    assert in_place.collides(repolock.Layout(exclusive=("/code/site",)))
    assert wt.collides(nested) and nested.collides(in_place)
    assert not in_place.collides(repolock.Layout(isolated=("/code/other",), exclusive=("/code/lib",)))


def test_a_layout_names_the_worktree_source_and_the_folders_changed_in_place(env):
    api, web = git_repo(env, "api"), folder(env, "web")
    assert repolock.arrange([api, web], api) == repolock.Layout((repolock.key(api),), (repolock.key(web),))
    assert repolock.arrange([web, api], None) == repolock.Layout((), (repolock.key(web), repolock.key(api)))
    # a folder inside a repository: the worktree is made from the repository's top
    sub = folder(env, "api/src")
    assert repolock.arrange([sub], api).isolated == (repolock.key(sub), repolock.key(api))
    assert repolock.arrange([], None) == repolock.Layout()


def test_the_layout_of_the_version_before_is_still_read():
    assert repolock.stored_layout('["/a", "/b"]', has_worktree=True) == repolock.Layout(("/a",), ("/b",))
    assert repolock.stored_layout('["/a", "/b"]', has_worktree=False) == repolock.Layout((), ("/a", "/b"))
    assert repolock.stored_layout('{"isolated": ["/a"], "exclusive": []}', False) == repolock.Layout(("/a",), ())
    for bad in (None, "", "x", "{}", '{"isolated": 1, "exclusive": []}', "[1]"):
        assert repolock.stored_layout(bad, False) is None


# ---------------------------------------------- the claim in the runner


def test_a_run_waits_while_another_run_works_in_its_repository(conn, env):
    site = project(conn, env, "SITE", "site")
    first = started(conn, site, "first PAUSE")
    second = started(conn, site, "second")
    worker = threading.Thread(target=execute, args=(first,))
    worker.start()
    try:
        assert wait_until(lambda: run_row(conn, first)["status"] == "running")
        # taken by a worker anyway: it is not started, not failed, still queued
        assert execute(second) == runner.DEFERRED
        row = run_row(conn, second)
        assert (row["status"], row["started_at"], row["error"], row["pid"]) == ("queued", None, None, None)
        assert store.get_task(conn, row["task_id"])["status"] == "in_progress"
        assert repolock.describe(repolock.waiting(conn)[second]) == f"Waits: repository busy with SITE-{run_row(conn, first)['task_id']}"
    finally:
        worker.join(timeout=20)
    assert run_row(conn, first)["status"] == "ok"
    assert stored(conn, first) == {"isolated": [], "exclusive": [repolock.key(env / "site")]}
    # the repository is free: the run that waited starts
    assert execute(second) == "ok"


def test_a_younger_run_does_not_overtake_an_older_one(conn, env):
    site = project(conn, env, "SITE", "site")
    older = started(conn, site, "older")
    younger = started(conn, site, "younger")
    # nothing runs, but the older run of the repository goes first
    assert execute(younger) == runner.DEFERRED
    assert repolock.describe(repolock.waiting(conn)[younger]).endswith("goes first")
    assert execute(older) == "ok"
    assert execute(younger) == "ok"


def test_a_project_of_folders_without_git_holds_all_of_them(conn, env):
    both = project(conn, env, "APP", "api", "web")  # web reaches the agent with --add-dir
    web_only = project(conn, env, "WEB", "web")
    inside = project(conn, env, "SUB", "api/docs")  # a folder inside one of them
    elsewhere = project(conn, env, "ELSE", "other")
    holder = started(conn, both, "holder PAUSE")
    worker = threading.Thread(target=execute, args=(holder,))
    worker.start()
    try:
        assert wait_until(lambda: run_row(conn, holder)["status"] == "running")
        assert stored(conn, holder) == {"isolated": [], "exclusive": [repolock.key(env / "api"), repolock.key(env / "web")]}
        assert execute(started(conn, web_only, "web")) == runner.DEFERRED
        assert execute(started(conn, inside, "docs")) == runner.DEFERRED
        assert execute(started(conn, elsewhere, "other")) == "ok"
    finally:
        worker.join(timeout=20)


def test_the_lock_is_what_the_run_claimed(conn, env):
    """Editing the project's repositories while a run works does not move its lock."""
    site = project(conn, env, "SITE", "site")
    other = project(conn, env, "OTHER", "other")
    run_id = started(conn, site, "x")
    conn.execute("UPDATE runs SET status = 'running', repo_keys = ? WHERE id = ?",
                 (json.dumps([repolock.key(env / "site")]), run_id))
    conn.execute("UPDATE repos SET path = ? WHERE project_id = ?", (folder(env, "moved"), site))
    assert execute(started(conn, other, "o")) == "ok"
    waiting = started(conn, plain_project(conn, "S2", "S2", [str(env / "site")]), "s")
    assert execute(waiting) == runner.DEFERRED


def test_a_run_in_a_worktree_does_not_wait_for_another_one_of_its_repository(conn, env):
    site = git_project(conn, env, "SITE", "site")
    first = started(conn, site, "first PAUSE")
    worker = threading.Thread(target=execute, args=(first,))
    worker.start()
    try:
        assert wait_until(lambda: run_row(conn, first)["status"] == "running")
        assert stored(conn, first) == {"isolated": [repolock.key(env / "site")], "exclusive": []}
        second = started(conn, site, "second")
        assert repolock.waiting(conn) == {}
        assert execute(second) == "ok"  # Run outside the queue: claimed while the first one works
        assert run_row(conn, second)["worktree"] != run_row(conn, first)["worktree"]
    finally:
        worker.join(timeout=20)
    assert run_row(conn, first)["status"] == "ok"


def test_the_add_dir_folder_of_a_git_project_is_locked(conn, env):
    """Only the first repository gets a worktree: the next ones are changed in
    place, and so is a folder without git; both keep other runs out."""
    app = git_project(conn, env, "APP", "api", "web")  # web reaches the agent with --add-dir
    holder = started(conn, app, "holder PAUSE")
    worker = threading.Thread(target=execute, args=(holder,))
    worker.start()
    try:
        assert wait_until(lambda: run_row(conn, holder)["status"] == "running")
        assert stored(conn, holder) == {"isolated": [repolock.key(env / "api")], "exclusive": [repolock.key(env / "web")]}
        # another task of the same project changes web in place too
        assert execute(started(conn, app, "same project")) == runner.DEFERRED
        # web in place elsewhere, and a worktree of api: api is only a worktree source
        assert execute(started(conn, project(conn, env, "WEB", "web"), "web")) == runner.DEFERRED
        assert execute(started(conn, git_project(conn, env, "API", "api"), "api")) == "ok"
        # a project that changes api in place (its --add-dir) waits for the worktree run of api
        assert execute(started(conn, project(conn, env, "LIB", "lib", "api"), "lib")) == runner.DEFERRED
    finally:
        worker.join(timeout=20)


# ------------------------------------------------------ the scheduler


def test_two_tasks_of_a_folder_without_git_run_one_after_the_other(conn, env):
    site = project(conn, env, "SITE", "site")
    runs = [started(conn, site, f"job{n} PAUSE") for n in range(3)]
    with daemon():
        assert wait_until(lambda: all_ended(conn, runs))
    assert [run_row(conn, r)["status"] for r in runs] == ["ok", "ok", "ok"]
    seen = times(env)
    jobs = [seen[f"job{n} PAUSE"] for n in range(3)]
    for a, b in zip(jobs, jobs[1:]):
        assert not overlapped(a, b)
    assert [j["start"] for j in jobs] == sorted(j["start"] for j in jobs)  # in the order they were queued


def test_two_tasks_of_one_git_repository_run_in_parallel_in_worktrees(conn, env):
    site = git_project(conn, env, "SITE", "site")
    runs = [started(conn, site, f"job{n} PAUSE") for n in range(2)]
    with daemon(workers=2):
        assert wait_until(lambda: all_ended(conn, runs))
    assert [run_row(conn, r)["status"] for r in runs] == ["ok", "ok"]
    seen = times(env)
    first, second = seen["job0 PAUSE"], seen["job1 PAUSE"]
    assert overlapped(first, second)
    # each in a worktree of its own, never in the user's folder
    assert first["cwd"] != second["cwd"] and str(env / "site") not in (first["cwd"], second["cwd"])


def test_the_to_do_queue_starts_tasks_of_one_git_repository_side_by_side(conn, env):
    site = git_project(conn, env, "SITE", "site")
    agent = store.create_agent(conn, "Backend", max_parallel=2)
    tasks = [store.create_task(conn, site, f"t{n}", "x", agent_id=agent) for n in range(2)]
    for task in tasks:
        store.set_status(conn, task, "todo")
    assert len(taskqueue.claim(conn, workers=4)) == 2


def test_the_to_do_queue_keeps_a_folder_without_git_to_one_task(conn, env):
    site = project(conn, env, "SITE", "site")
    agent = store.create_agent(conn, "Backend", max_parallel=2)
    tasks = [store.create_task(conn, site, f"t{n}", "x", agent_id=agent) for n in range(2)]
    for task in tasks:
        store.set_status(conn, task, "todo")
    assert len(taskqueue.claim(conn, workers=4)) == 1
    entry = next(e for e in taskqueue.plan(conn, 4)["entries"] if e["task_id"] == tasks[1])
    assert (entry["reason"], entry["blocker"]) == ("repo", f"SITE-{tasks[0]}")


def test_tasks_of_different_repositories_run_in_parallel(conn, env):
    one = started(conn, project(conn, env, "ONE", "one"), "one PAUSE")
    two = started(conn, project(conn, env, "TWO", "two"), "two PAUSE")
    with daemon(workers=2):
        assert wait_until(lambda: all_ended(conn, [one, two]))
    assert run_row(conn, one)["status"] == run_row(conn, two)["status"] == "ok"
    seen = times(env)
    assert overlapped(seen["one PAUSE"], seen["two PAUSE"])


def test_the_scheduler_skips_waiting_runs_and_keeps_workers_free(conn, env):
    site = project(conn, env, "SITE", "site")
    busy = started(conn, site, "busy")
    conn.execute("UPDATE runs SET status = 'running', started_at = ? WHERE id = ?", (db.now(), busy))
    waiting = started(conn, site, "waiting")
    free = started(conn, project(conn, env, "FREE", "free"), "free")
    daemon_ = scheduler.Daemon()
    seen = []
    daemon_.dispatch = seen.append
    daemon_.tick(conn)
    assert seen == [free]  # the waiting run is not handed to a worker
    assert run_row(conn, waiting)["status"] == "queued"
    conn.execute("UPDATE runs SET status = 'ok', finished_at = ? WHERE id = ?", (db.now(), busy))
    seen.clear()
    daemon_.tick(conn)
    assert seen == [waiting, free]  # both still queued here (dispatch is stubbed), in queue order


def test_a_project_with_several_repositories_waits_for_each_of_them(conn, env):
    first = started(conn, project(conn, env, "WEB", "web"), "web PAUSE")
    both = started(conn, project(conn, env, "APP", "api", "web"), "both PAUSE")
    api = started(conn, project(conn, env, "API", "api"), "api PAUSE")
    with daemon(workers=2):
        assert wait_until(lambda: all_ended(conn, [first, both, api]))
    assert {run_row(conn, r)["status"] for r in (first, both, api)} == {"ok"}
    seen = times(env)
    # APP holds web and api: it runs alone, after WEB and before API (queue order)
    assert not overlapped(seen["web PAUSE"], seen["both PAUSE"])
    assert not overlapped(seen["both PAUSE"], seen["api PAUSE"])
    assert seen["web PAUSE"]["end"] <= seen["both PAUSE"]["start"] <= seen["both PAUSE"]["end"] <= seen["api PAUSE"]["start"]


def test_the_to_do_queue_sees_the_same_repository_under_another_name(conn, env):
    real = folder(env, "site")
    (env / "alias").symlink_to(real)
    one = store.create_agent(conn, "One")
    two = store.create_agent(conn, "Two")
    first = store.create_task(conn, plain_project(conn, "A", "AA", [real]), "a", "a", agent_id=one)
    second = store.create_task(conn, plain_project(conn, "B", "BB", [str(env / "alias")]), "b", "b", agent_id=two)
    for task in (first, second):
        store.set_status(conn, task, "todo")
    assert len(taskqueue.claim(conn, workers=5)) == 1
    entry = next(e for e in taskqueue.plan(conn, 5)["entries"] if e["task_id"] == second)
    assert (entry["reason"], entry["blocker"]) == ("repo", f"AA-{first}")


# ------------------------------------------------- after a restart


def test_recover_keeps_waiting_runs_and_the_interrupted_one_goes_first(conn, env):
    site = project(conn, env, "SITE", "site")
    interrupted = started(conn, site, "interrupted")
    waiting = started(conn, site, "waiting")
    conn.execute("UPDATE runs SET queued_at = queued_at - 10 WHERE id = ?", (interrupted,))
    conn.execute("UPDATE runs SET status = 'running', pid = 999999, session_id = 'sid', repo_keys = ? WHERE id = ?",
                 (repolock.Layout((), (repolock.key(env / "site"),)).dumps(), interrupted))
    assert scheduler.recover(conn) == 1
    assert run_row(conn, interrupted)["status"] == "interrupted"
    follow = conn.execute("SELECT * FROM runs WHERE id > ? AND task_id = ?",
                          (waiting, run_row(conn, interrupted)["task_id"])).fetchone()
    # the continuation keeps its place in the line; the waiting run is untouched
    assert follow["queued_at"] == run_row(conn, interrupted)["queued_at"]
    assert run_row(conn, waiting)["status"] == "queued" and run_row(conn, waiting)["error"] is None
    assert repolock.ready(conn, [waiting, follow["id"]]) == [follow["id"]]
    assert execute(waiting) == runner.DEFERRED
    with daemon():
        assert wait_until(lambda: all_ended(conn, [follow["id"], waiting]))
    assert run_row(conn, follow["id"])["status"] == run_row(conn, waiting)["status"] == "ok"
    assert run_row(conn, follow["id"])["started_at"] <= run_row(conn, waiting)["started_at"]


def test_recover_leaves_runs_that_wait_for_a_repository_queued(conn, env):
    site = project(conn, env, "SITE", "site")
    waiting = [started(conn, site, f"w{n}") for n in range(2)]
    assert scheduler.recover(conn) == 0
    assert [run_row(conn, r)["status"] for r in waiting] == ["queued", "queued"]
    assert repolock.ready(conn, waiting) == [waiting[0]]


# ----------------------------------------------------- the dashboard


def test_the_dashboard_says_which_task_holds_the_repository(conn, env):
    site = project(conn, env, "SITE", "site")
    busy = started(conn, site, "busy")
    conn.execute("UPDATE runs SET status = 'running', started_at = ? WHERE id = ?", (db.now(), busy))
    waiting = started(conn, site, "waiting")
    holder = f"SITE-{run_row(conn, busy)['task_id']}"
    client = logged_in(create_app(7878), BASE)
    home = client.get("/partials/home/working").text
    assert f"Waits: repository busy with {holder}" in home
    page = client.get(f"/runs/{waiting}").text
    assert f"Waits: repository busy with {holder}" in page and "Waiting for a free agent" not in page
    # a queued run that waits for nothing keeps the usual line
    free = started(conn, project(conn, env, "FREE", "free"), "free")
    assert "Waiting for a free agent" in client.get(f"/runs/{free}").text


# ---------------------------------------------------------- merges


def test_a_merge_waits_only_for_runs_that_work_in_the_folder_directly(conn, env):
    api, web = repolock.key(folder(env, "api")), repolock.key(folder(env, "web"))
    run_id = started(conn, project(conn, env, "APP", "api", "web"), "x")
    conn.execute("UPDATE runs SET status = 'running', repo_keys = ? WHERE id = ?",
                 (repolock.Layout((api,), (web,)).dumps(), run_id))
    assert repolock.direct_holder(conn, api) is None  # it works in a worktree of api
    assert repolock.direct_holder(conn, web).run_id == run_id  # web is its --add-dir folder
    assert repolock.direct_holder(conn, folder(env, "other")) is None
    # a run of the version before (a list of keys): direct until its worktree is recorded
    conn.execute("UPDATE runs SET repo_keys = ? WHERE id = ?", (json.dumps([api, web]), run_id))
    assert repolock.direct_holder(conn, api).run_id == run_id
    conn.execute("UPDATE runs SET worktree = '/somewhere/wt' WHERE id = ?", (run_id,))
    assert repolock.direct_holder(conn, api) is None
    assert repolock.direct_holder(conn, web).run_id == run_id
