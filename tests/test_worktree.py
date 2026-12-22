"""A run works in its own git worktree, never in the user's working copy.

Real git in temporary repositories, the fake `claude` of tests/fake_claude.py
(a prompt with WRITE makes it append to `agent.txt` in the folder it runs in),
a temporary VIBETRACK_HOME. The real `claude` is never started."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import logged_in

from vibetrack import db, housekeeping, paths, runner, store, worktree
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
BASE = "http://127.0.0.1:7878"
SESSION = "0b0e6f0e-1111-4222-8333-444455556666"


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
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    # the tests must not depend on (or touch) the developer's git configuration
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


def project_task(conn, folder, prompt="WRITE it", key="SITE"):
    project = store.create_project(conn, "Site", key, [str(folder)])
    task = store.create_task(conn, project, "Change", prompt)
    return project, task


def execute(run_id):
    return runner.execute(run_id, threading.Event(), runner.Registry())


def run_of(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def start(conn, task, **kwargs) -> int:
    return db.queue_run(conn, task, "manual", **kwargs)


def user_state(folder):
    """Everything about the user's working copy a run must not change."""
    branches = set(git(folder, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())
    return git(folder, "rev-parse", "HEAD"), git(folder, "status", "--porcelain"), branches


# --------------------------------------------------------------- isolation


def test_a_run_works_in_its_own_worktree_and_leaves_the_users_copy_alone(conn, repo):
    (repo / "app.py").write_text("print('my uncommitted edit')\n")  # the user is in the middle of work
    head = git(repo, "rev-parse", "HEAD")
    before = user_state(repo)
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"

    run = run_of(conn, run_id)
    root = Path(run["worktree"])
    assert root == paths.worktrees_dir() / str(run_id)
    assert run["branch"] == f"vibetrack/SITE-{task}-run-{run_id}"
    assert run["base_commit"] == head
    # the agent started in the worktree and wrote there ...
    assert (root / "agent.txt").read_text().strip() == str(root.resolve())
    # ... from the committed HEAD, without the user's uncommitted edit
    assert (root / "app.py").read_text() == "print('hello')\n"
    assert git(root, "rev-parse", "--abbrev-ref", "HEAD") == run["branch"]
    # the user's folder: no new file, same edit, same HEAD and branches except the run's own
    assert not (repo / "agent.txt").exists()
    assert (repo / "app.py").read_text() == "print('my uncommitted edit')\n"
    assert git(repo, "rev-parse", "HEAD") == head
    after = user_state(repo)
    assert after[:2] == before[:2]
    assert after[2] == before[2] | {run["branch"]}


def test_the_agent_is_told_where_it_works(conn, repo, monkeypatch, env):
    argv = env / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv))
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    system = json.loads(argv.read_text())
    system = system[system.index("--append-system-prompt") + 1]
    assert run["worktree"] in system and run["branch"] in system and run["base_commit"][:12] in system


def test_the_diff_shows_what_the_run_changed(conn, repo):
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    root = Path(run["worktree"])
    (root / "app.py").write_text("print('changed')\n")
    git(root, "-c", "user.name=A", "-c", "user.email=a@example.com", "commit", "--quiet", "-am", "agent commit")
    (root / "notes.md").write_text("new file\n")
    text = worktree.diff(root, run["base_commit"])
    assert "+print('changed')" in text and "+++ b/notes.md" in text and "+++ b/agent.txt" in text
    assert "agent.txt" not in git(repo, "status", "--porcelain")


def test_a_project_folder_inside_a_repository_runs_in_the_same_folder_of_the_worktree(conn, env):
    repo = make_repo(env / "mono")
    (repo / "api").mkdir()
    (repo / "api" / "main.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "api")
    project, task = project_task(conn, repo / "api")
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    root = Path(run_of(conn, run_id)["worktree"])
    assert (root / "api" / "agent.txt").read_text().strip() == str((root / "api").resolve())
    assert not (repo / "api" / "agent.txt").exists()


def test_two_runs_get_two_worktrees(conn, repo):
    project, task = project_task(conn, repo)
    other = store.create_task(conn, project, "Other", "WRITE too")
    first, second = start(conn, task), start(conn, other)
    assert execute(first) == "ok" and execute(second) == "ok"
    a, b = run_of(conn, first), run_of(conn, second)
    assert a["worktree"] != b["worktree"] and a["branch"] != b["branch"]
    assert a["base_commit"] == b["base_commit"]


# ----------------------------------------------------- folders without git


def test_a_folder_without_git_is_refused(conn, env):
    plain = env / "plain"
    plain.mkdir()
    project, task = project_task(conn, plain)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task,))
    run_id = start(conn, task)
    assert execute(run_id) == "failed"
    run = run_of(conn, run_id)
    assert run["error"] == f"repository is not a git repository: {plain}"
    assert run["worktree"] is None and not (plain / "agent.txt").exists()
    assert not list(paths.worktrees_dir().iterdir())
    assert store.get_task(conn, task)["status"] == "review"  # the error is on the run's page


def test_a_project_can_allow_runs_without_git(conn, env):
    plain = env / "plain"
    plain.mkdir()
    project, task = project_task(conn, plain)
    store.set_project_allow_no_git(conn, project, True)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    assert run["worktree"] is None and run["branch"] is None and run["base_commit"] is None
    assert (plain / "agent.txt").exists()  # the folder itself: that is what was allowed
    store.set_project_allow_no_git(conn, project, False)
    run_id = start(conn, task)
    assert execute(run_id) == "failed"


def test_the_allowance_does_not_turn_isolation_off_for_a_git_repository(conn, repo):
    project, task = project_task(conn, repo)
    store.set_project_allow_no_git(conn, project, True)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    assert run_of(conn, run_id)["worktree"] and not (repo / "agent.txt").exists()


def test_project_settings_page_sets_the_allowance_and_the_card_says_so(conn, env):
    plain = env / "plain"
    plain.mkdir()
    project = store.create_project(conn, "Site", "SITE", [str(plain)])
    app = create_app(7878)
    client = logged_in(app, BASE)
    card = client.get("/projects").text
    assert "not a git repository" in card and "runs are blocked" in card
    page = client.get(f"/projects/{project}/edit")
    assert page.status_code == 200 and "Allow runs in folders without git" in page.text
    token = app.state.token
    response = client.post(f"/projects/{project}/git", data={"_token": token, "allow_no_git": "1",
                                                              "next": f"/projects/{project}/edit"},
                           follow_redirects=False)
    assert response.status_code in (200, 303)
    assert store.get_project(conn, project)["allow_no_git"] == 1
    assert "runs change it directly" in client.get("/projects").text
    # an unchecked box sends nothing: off again
    client.post(f"/projects/{project}/git", data={"_token": token, "next": f"/projects/{project}/edit"})
    assert store.get_project(conn, project)["allow_no_git"] == 0


# --------------------------------------------------------------- failures


def fake_git(env, monkeypatch, script: str) -> None:
    """A `git` in front of the real one that runs `script` first."""
    real = shutil.which("git")
    bin_dir = env / "bin"
    bin_dir.mkdir(exist_ok=True)
    wrapper = bin_dir / "git"
    wrapper.write_text(f'#!/bin/sh\n{script}\nexec "{real}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_a_failing_worktree_add_fails_the_run_and_never_falls_back_to_the_folder(conn, repo, env, monkeypatch):
    fake_git(env, monkeypatch, 'for a in "$@"; do if [ "$a" = add ]; then echo "fatal: disk is on fire" >&2; exit 128; fi; done')
    before = user_state(repo)
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "failed"
    run = run_of(conn, run_id)
    assert "cannot create a git worktree" in run["error"] and "disk is on fire" in run["error"]
    assert run["worktree"] is None and run["pid"] is None  # claude never started
    assert not (repo / "agent.txt").exists()
    assert user_state(repo) == before


def test_a_repository_without_commits_gets_its_first_commit(conn, env):
    """A folder fresh from `git init` (a new user's first project): the run
    does not fail, VibeTrack makes the first commit itself and says so."""
    empty = env / "empty"
    empty.mkdir()
    git(empty, "init", "--quiet")
    (empty / "notes.txt").write_text("mine\n")
    (empty / ".env").write_text("TOKEN=secret\n")
    project, task = project_task(conn, empty)
    run_id = start(conn, task)
    assert execute(run_id) != "failed", run_of(conn, run_id)["error"]
    assert git(empty, "ls-files").split() == ["notes.txt"]  # the secrets file stays untracked, in place
    assert (empty / ".env").read_text() == "TOKEN=secret\n"
    assert git(empty, "log", "--format=%s").splitlines()[-1] == worktree.FIRST_COMMIT_MESSAGE
    said = [c["body"] for c in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task,))]
    assert any("had no commits yet" in body and "1 file;" in body for body in said)
    assert worktree.first_commit(empty) is None  # only once

    bare = env / "bare"
    bare.mkdir()
    git(bare, "init", "--quiet")
    assert worktree.first_commit(bare) == 0 and worktree.head_commit(bare)  # nothing in it: an empty commit


def test_a_taken_branch_name_fails_the_run(conn, repo):
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    git(repo, "branch", f"vibetrack/SITE-{task}-run-{run_id}")
    assert execute(run_id) == "failed"
    assert "branch already exists" in run_of(conn, run_id)["error"]
    assert not (repo / "agent.txt").exists()


def test_git_that_hangs_times_out(env, monkeypatch, repo):
    fake_git(env, monkeypatch, "sleep 30")
    started = time.time()
    with pytest.raises(worktree.WorktreeError, match="timed out"):
        worktree.run_git(repo, "status", timeout=1)
    assert time.time() - started < 10


def test_git_missing_is_an_error_not_a_crash(monkeypatch, repo):
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(worktree.WorktreeError, match="git not found"):
        worktree.run_git(repo, "status")


def test_the_environment_cannot_point_git_at_another_repository(conn, repo, env, monkeypatch):
    other = make_repo(env / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert worktree.locate(repo).top.resolve() == repo.resolve()


# ------------------------------------------------------------------ resume


def keep_session(root: Path, session: str) -> None:
    """The session file Claude Code leaves for a folder (see agents.session_exists)."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root.resolve()))
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text("{}\n")


def test_a_resumed_run_continues_in_the_same_worktree(conn, repo, env, monkeypatch):
    project, task = project_task(conn, repo)
    first = start(conn, task)
    assert execute(first) == "ok"
    one = run_of(conn, first)
    session = one["session_id"]
    keep_session(Path(one["worktree"]), session)  # what Claude Code leaves behind

    argv = env / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv))
    second = start(conn, task, resume_session=session)
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["session_id"] == session
    assert (two["worktree"], two["branch"], two["base_commit"]) == (one["worktree"], one["branch"], one["base_commit"])
    args = json.loads(argv.read_text())
    assert args[args.index("--resume") + 1] == session
    # both runs wrote in the one worktree; still nothing in the user's folder
    assert len((Path(one["worktree"]) / "agent.txt").read_text().splitlines()) == 2
    assert not (repo / "agent.txt").exists()
    assert len(list(paths.worktrees_dir().iterdir())) == 1


def test_a_resume_checks_the_worktree_out_again_when_its_folder_is_gone(conn, repo):
    project, task = project_task(conn, repo)
    first = start(conn, task)
    assert execute(first) == "ok"
    one = run_of(conn, first)
    keep_session(Path(one["worktree"]), one["session_id"])
    # housekeeping removes it after a while, saving what the agent left on its branch
    old = time.time() + 40 * 86400
    assert housekeeping.prune_worktrees(conn, now=old, days=14) == 1
    assert not Path(one["worktree"]).exists()
    assert "agent.txt" in git(repo, "show", "--stat", one["branch"])

    second = start(conn, task, resume_session=one["session_id"])
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["session_id"] == one["session_id"] and two["worktree"] == one["worktree"]
    assert two["base_commit"] == one["base_commit"]
    assert len((Path(two["worktree"]) / "agent.txt").read_text().splitlines()) == 2  # the first run's work is back


def test_a_session_from_before_worktrees_is_not_resumed_into_a_new_worktree(conn, repo):
    """The old session lives under the repository folder; from a worktree
    `claude --resume` would not find it, so a fresh session starts."""
    project, task = project_task(conn, repo)
    keep_session(repo, SESSION)
    run_id = start(conn, task, resume_session=SESSION)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    assert run["session_id"] != SESSION and run["worktree"]


def test_a_resume_whose_branch_is_gone_starts_fresh_in_a_new_worktree(conn, repo):
    project, task = project_task(conn, repo)
    first = start(conn, task)
    assert execute(first) == "ok"
    one = run_of(conn, first)
    keep_session(Path(one["worktree"]), one["session_id"])
    worktree.remove(one["worktree"], branch=one["branch"])  # thrown away by hand
    second = start(conn, task, resume_session=one["session_id"])
    assert execute(second) == "ok"
    two = run_of(conn, second)
    assert two["session_id"] != one["session_id"]
    assert two["worktree"] == str(paths.worktrees_dir() / str(second)) and two["branch"] != one["branch"]
    assert run_of(conn, second)["session_id"] == two["session_id"]


# --------------------------------------------------------------- cleaning


def test_removing_a_worktree_can_keep_or_drop_its_branch(conn, repo):
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    worktree.remove(run["worktree"])
    assert not Path(run["worktree"]).exists()
    assert run["branch"] in git(repo, "branch", "--list")
    assert git(repo, "worktree", "list").count("\n") == 0  # only the main one is left
    # a branch with nothing in it: restore, then discard everything
    worktree.restore(repo, Path(run["worktree"]), run["branch"])
    assert Path(run["worktree"]).is_dir()
    worktree.remove(run["worktree"], branch=run["branch"])
    assert not Path(run["worktree"]).exists() and run["branch"] not in git(repo, "branch", "--list")


def test_housekeeping_removes_only_old_unused_worktrees(conn, repo):
    project, task = project_task(conn, repo)
    runs = []
    for _ in range(3):
        run_id = start(conn, task)
        assert execute(run_id) == "ok"
        runs.append(run_of(conn, run_id))
    # the third is running again, the second is recent, the first is old
    conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (runs[2]["id"],))
    long_ago = time.time() - 30 * 86400
    for run in (runs[0], runs[2]):
        os.utime(run["worktree"], (long_ago, long_ago))
    conn.execute("UPDATE runs SET finished_at = ?, started_at = ? WHERE id IN (?, ?)",
                 (int(long_ago), int(long_ago), runs[0]["id"], runs[2]["id"]))
    (paths.worktrees_dir() / "999").mkdir()  # a stray folder that is no worktree
    os.utime(paths.worktrees_dir() / "999", (long_ago, long_ago))

    assert housekeeping.prune_worktrees(conn, days=0) == 0  # 0 keeps everything
    assert housekeeping.prune_worktrees(conn, days=14) == 1
    assert not Path(runs[0]["worktree"]).exists()
    assert Path(runs[1]["worktree"]).is_dir() and Path(runs[2]["worktree"]).is_dir()
    assert (paths.worktrees_dir() / "999").is_dir()
    # its work is kept on the branch, and the user's copy was not touched
    assert "agent.txt" in git(repo, "show", "--stat", runs[0]["branch"])
    assert not (repo / "agent.txt").exists()


def test_housekeeping_removes_a_closed_tasks_worktree_at_once(conn, repo):
    project, task = project_task(conn, repo)
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    assert housekeeping.prune_worktrees(conn, days=14) == 0  # open and recent: kept
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task,))
    conn.execute("INSERT INTO merge_queue (task_id, run_id, kind, status, queued_at) VALUES (?, ?, 'merge', 'queued', 0)",
                 (task, run_id))
    assert housekeeping.prune_worktrees(conn, days=14) == 0  # the merge queue still needs it
    conn.execute("UPDATE merge_queue SET status = 'merged' WHERE task_id = ?", (task,))
    assert housekeeping.prune_worktrees(conn, days=0) == 0  # 0 still keeps everything
    assert housekeeping.prune_worktrees(conn, days=14) == 1
    assert not Path(run["worktree"]).exists()
    assert "agent.txt" in git(repo, "show", "--stat", run["branch"])  # the work stays on the branch


def test_housekeeping_keeps_the_worktree_a_queued_resume_is_about_to_use(conn, repo):
    project, task = project_task(conn, repo)
    first = start(conn, task)
    assert execute(first) == "ok"
    one = run_of(conn, first)
    start(conn, task, resume_session=one["session_id"])
    assert housekeeping.prune_worktrees(conn, now=time.time() + 90 * 86400, days=14) == 0
    assert Path(one["worktree"]).is_dir()


def test_housekeeping_run_reports_and_survives_a_missing_folder(conn, env):
    out = housekeeping.run(conn)
    assert out["worktrees_removed"] == 0


def test_worktree_days_is_a_setting(env):
    from vibetrack import settings
    assert housekeeping.worktree_days() == settings.SETTINGS["worktree_days"].default
    settings.save("worktree_days", 3)
    assert housekeeping.worktree_days() == 3


def test_deny_rules_leave_the_worktrees_editable(conn, repo):
    paths.worktrees_dir()
    (paths.home() / "vibetrack.db").touch()
    root = "/" + str(paths.home().resolve())
    deny = runner.deny_rules(1)
    assert f"Edit({root}/vibetrack.db*)" in deny
    assert not any("worktrees" in rule or rule == f"Edit({root}/**)" for rule in deny)


def test_the_migration_adds_the_columns(conn):
    runs = {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}
    projects = {r["name"]: r for r in conn.execute("PRAGMA table_info(projects)")}
    assert {"worktree", "branch", "base_commit"} <= runs
    assert projects["allow_no_git"]["dflt_value"] == "0"


# ------------------------------------------- empty runs, verdicts, merge choices


def test_the_verdict_line_may_carry_a_reason():
    split = runner.split_verdict
    assert split("Stopped.\nRESULT: BLOCKED - no VIBETR-7 to build on") == ("blocked", "Stopped.")
    assert split("Ok.\n**RESULT: DONE** (all checks pass)") == ("done", "Ok.")
    assert split("RESULT: DONEZO")[0] is None


def test_a_run_that_changed_nothing_and_gave_no_verdict_is_blocked_and_its_worktree_goes(conn, repo):
    project, task = project_task(conn, repo, prompt="look around")
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    assert run["outcome"] == "blocked"
    assert not Path(run["worktree"]).exists()
    assert worktree.branch_exists(repo, run["branch"])  # kept until the person closes the task
    assert store.get_task(conn, task)["status"] in ("todo", "review")


def test_a_run_that_changed_files_keeps_its_worktree_and_its_missing_verdict(conn, repo):
    project, task = project_task(conn, repo)  # WRITE
    run_id = start(conn, task)
    assert execute(run_id) == "ok"
    run = run_of(conn, run_id)
    assert run["outcome"] is None and Path(run["worktree"]).exists()


def ident(*args):
    return ("-c", "user.name=T", "-c", "user.email=t@example.com", *args)


def test_park_commit_saves_the_tracked_changes_as_a_wip_commit(repo):
    (repo / "app.py").write_text("print('mine')\n")
    (repo / "scratch.txt").write_text("untracked\n")
    parked = worktree.park(repo, "commit", "WIP before merging SITE-1")
    assert parked is not None and git(repo, "log", "-1", "--format=%s") == "WIP before merging SITE-1"
    assert git(repo, "status", "--porcelain") == "?? scratch.txt"  # new files are never touched
    assert worktree.park(repo, "commit", "WIP") is None  # nothing left to save


def test_park_commit_refused_by_a_hook_lists_the_files_and_stages_nothing(repo):
    hook = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'no tabs'\nexit 1\n")
    hook.chmod(0o755)
    (repo / "app.py").write_text("print('mine')\n")
    with pytest.raises(worktree.MergeBlocked) as caught:
        worktree.park(repo, "commit", "WIP")
    assert caught.value.kind == "dirty" and caught.value.files == [" M app.py"] and caught.value.into == "main"
    assert "no tabs" in caught.value.detail
    assert git(repo, "status", "--porcelain") == "M app.py"


def test_park_stash_puts_the_changes_back_and_leaves_the_stash_of_other_sessions_alone(repo):
    (repo / "app.py").write_text("print('someone elses stash')\n")
    git(repo, *ident("stash", "push", "-m", "not ours"))
    (repo / "app.py").write_text("print('mine')\n")
    parked = worktree.park(repo, "stash", "", tag="vibetrack-merge-q1-1")
    assert git(repo, "status", "--porcelain") == ""
    assert parked.finish() == ""
    assert (repo / "app.py").read_text() == "print('mine')\n"
    assert git(repo, "stash", "list").count("not ours") == 1 and len(git(repo, "stash", "list").split("\n")) == 1


def test_the_branch_moved_on_is_counted(repo):
    (repo / "app.py").write_text("print('main')\n")
    git(repo, *ident("commit", "--quiet", "-am", "main"))
    assert worktree.commits_behind(repo, git(repo, "rev-parse", "HEAD~1")) == 1
    assert worktree.commits_behind(repo, "not-a-commit") == 0


def test_a_merge_worktree_is_made_anew_from_a_commit(repo):
    head = git(repo, "rev-parse", "HEAD")
    root = worktree.merge_dir("SITE-1")
    assert root.name == "merge-SITE-1" and worktree.merge_branch_name("SITE-1") == "merge/SITE-1"
    worktree.fresh_worktree(repo, root, "merge/SITE-1", head)
    (root / "left.txt").write_text("from an earlier try\n")
    worktree.fresh_worktree(repo, root, "merge/SITE-1", head)  # again: whatever it held goes
    assert not (root / "left.txt").exists() and worktree.current_branch(root) == "merge/SITE-1"
    assert git(repo, "status", "--porcelain") == ""


def test_the_place_in_a_repository_is_found_without_git(tmp_path):
    top = tmp_path / "mono"
    (top / "web" / "app").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(top)], check=True)
    for folder in (top, top / "web", top / "web" / "app"):
        assert worktree.prefix_on_disk(folder) == worktree.locate(folder).prefix
    assert worktree.prefix_on_disk(tmp_path) is None and worktree.prefix_on_disk(top / "gone") is None
