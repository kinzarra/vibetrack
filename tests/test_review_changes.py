"""The Review panel shows what the agent changed in its git worktree, and lets
the person accept (merge) or discard it.

Real git in a temporary repository, the fake `claude` of tests/fake_claude.py
(a prompt with WRITE appends to `agent.txt` in the folder it runs in), a
temporary VIBETRACK_HOME. The real `claude` is never started."""

import argparse
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import logged_in
from fastapi.testclient import TestClient

from vibetrack import actors, cli, db, mergequeue, runchanges, runner, store, worktree
from vibetrack.web import views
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
    # no git identity and no hooks from the developer's machine: the merge must cope without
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
    path = env / "repo"
    path.mkdir()
    git(path, "init", "--quiet", "-b", "main")
    (path / "app.py").write_text("print('hello')\n")
    commit_all(path, "first")
    return path


@pytest.fixture
def app(env):
    return create_app(7878)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


def worked(conn, repo, prompt="WRITE it"):
    """A task whose agent ran in a worktree and waits in Review: (task, run, worktree folder)."""
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Change the site", prompt)
    store.set_status(conn, task, "in_progress")
    run_id = db.queue_run(conn, task, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    assert store.get_task(conn, task)["status"] == "review"
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    return task, run, Path(run["worktree"])


def main_state(folder):
    """The user's working copy: its HEAD and its uncommitted changes (the queue may commit what the agent left)."""
    return git(folder, "rev-parse", "HEAD"), git(folder, "status", "--porcelain")


def user_state(folder):
    """Everything about the user's working copy that accepting must not change on a refusal."""
    branches = git(folder, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return git(folder, "rev-parse", "HEAD"), git(folder, "status", "--porcelain"), branches, worktree_list(folder)


def worktree_list(folder):
    return git(folder, "worktree", "list", "--porcelain")


def keep_session(run) -> None:
    """The session file Claude Code leaves for the run's folder (see agents.session_exists)."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(run["worktree"]).resolve()))
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{run['session_id']}.jsonl").write_text("{}\n")


def post(client, token, task, action, **extra):
    return client.post(f"/tasks/{task}/{action}", data={"_token": token, **extra}, follow_redirects=False)


# ------------------------------------------------------------ the panel


def test_review_shows_the_stat_and_the_full_diff_of_the_run(client, conn, repo):
    task, run, root = worked(conn, repo)
    (root / "app.py").write_text("print('changed')\n")
    git(root, *IDENT, "commit", "--quiet", "-am", "agent commit")  # committed ...
    (root / "notes.md").write_text("new file\n")  # ... and not committed
    page = client.get(f"/tasks/{task}").text
    assert 'id="review-changes"' in page and run["branch"] in page
    assert "3 files" in page and "agent.txt" in page and "notes.md" in page and "app.py" in page
    assert "+1" in page and "&minus;1" in page  # app.py: one line out, one in
    assert '<details class="rc-diff">' in page
    assert '<span class="d-add">+print(&#39;changed&#39;)</span>' in page
    assert '<span class="d-del">-print(&#39;hello&#39;)</span>' in page
    assert 'class="d-hunk"' in page and 'class="d-head"' in page
    assert "Accept (merge)" in page and "Discard" in page
    assert f'hx-post="/tasks/{task}/accept"' in page and f'hx-post="/tasks/{task}/discard"' in page
    assert 'name="_token"' in page
    # reading the changes did not touch the user's working copy
    assert git(repo, "status", "--porcelain") == ""


def test_review_and_the_board_say_which_tasks_change_the_same_files(client, conn, repo):
    first, _, root = worked(conn, repo)  # both agents write agent.txt
    project = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (first,)).fetchone()["project_id"]
    second = store.create_task(conn, project, "Another change", "WRITE it")
    store.set_status(conn, second, "in_progress")
    run_id = db.queue_run(conn, second, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    runchanges._files.clear()
    page = client.get(f"/tasks/{first}").text
    assert "rc-overlap" in page and f'<a href="/tasks/{second}">SITE-{second}</a>' in page and "agent.txt" in page
    board = client.get("/tasks").text
    assert board.count("Overlaps with") == 2 and f"SITE-{first}" in board
    # a task whose branch shares nothing is left out
    other = store.create_task(conn, project, "Docs", "just read")
    store.set_status(conn, other, "in_progress")
    run = db.queue_run(conn, other, "manual")
    assert runner.execute(run, threading.Event(), runner.Registry()) == "ok"
    runchanges._files.clear()
    assert "SITE-%d</a>" % other not in client.get(f"/tasks/{first}").text


def test_review_without_changes_says_so(client, conn, repo):
    task, run, root = worked(conn, repo, prompt="just look around")  # no WRITE: the agent changes nothing
    page = client.get(f"/tasks/{task}").text
    assert "The agent changed nothing" in page
    assert "rc-diff" not in page and "rc-stat" not in page


def test_html_in_a_diff_is_escaped(client, conn, repo):
    task, run, root = worked(conn, repo)
    evil = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    (root / "a<b>.txt").write_text(evil + "\n")
    page = client.get(f"/tasks/{task}").text
    assert "<script>alert" not in page and "<img src=x" not in page
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in page
    assert "a&lt;b&gt;.txt" in page and "a<b>.txt" not in page


def test_a_diff_that_is_too_big_shows_the_stat_and_names_the_branch(client, conn, repo, monkeypatch):
    task, run, root = worked(conn, repo)
    (root / "big.txt").write_text("x\n" * 5000)
    monkeypatch.setattr(worktree, "CHANGES_BYTES", 2000)
    page = client.get(f"/tasks/{task}").text
    assert "The diff is too large to show here." in page and f"<code>{run['branch']}</code>" in page
    assert "big.txt" in page and "+5000" in page  # the summary is still there
    assert "rc-diff" not in page and 'class="d-add"' not in page


def test_too_many_files_show_a_part_of_the_stat(client, conn, repo, monkeypatch):
    task, run, root = worked(conn, repo)
    for n in range(7):
        (root / f"f{n}.txt").write_text("x\n")
    monkeypatch.setattr(worktree, "CHANGES_FILES", 3)
    page = client.get(f"/tasks/{task}").text
    assert "8 files" in page and "… and 5 more files" in page  # 7 new ones and agent.txt
    assert "The diff is too large to show here." in page


def test_changes_are_read_from_the_branch_when_the_worktree_is_gone(conn, repo):
    task, run, root = worked(conn, repo)
    (root / "later.txt").write_text("kept\n")
    worktree.save_changes(root, "kept before cleanup")  # what housekeeping does
    worktree.remove(root)  # the branch stays
    found = runchanges.inspect(conn, run)
    assert found["error"] is None
    assert {f.path for f in found["changes"].files} == {"agent.txt", "later.txt"}
    assert "+kept" in found["changes"].diff


def test_the_panel_hides_changes_while_the_agent_works(client, conn, repo):
    task, run, root = worked(conn, repo)
    db.queue_run(conn, task, "manual")
    detail = views.task_detail(conn, task)
    assert detail["review"]["changes"] is None
    assert "review-changes" not in client.get(f"/tasks/{task}").text


def test_a_task_without_a_worktree_has_no_changes_block(client, conn, env):
    plain = env / "plain"
    plain.mkdir()
    project = store.create_project(conn, "Plain", "PLAIN", [str(plain)])
    store.set_project_allow_no_git(conn, project, True)
    task = store.create_task(conn, project, "Do", "WRITE it")
    store.set_status(conn, task, "in_progress")
    run_id = db.queue_run(conn, task, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    page = client.get(f"/tasks/{task}").text
    assert 'id="review"' in page and "review-changes" not in page


def test_diff_lines_tell_a_removed_dashes_line_from_a_file_header():
    text = "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n--- old\n+++ new\n ctx\n"
    kinds = [kind for kind, _ in views.diff_lines(text)]
    assert kinds == ["d-head", "d-meta", "d-file", "d-file", "d-hunk", "d-del", "d-add", "d-ctx"]


# ---------------------------------------------------------------- accept
# Accept only puts the run in the merge queue; the merging itself (dirty
# working copy, conflicts, checks, auto-merge, restarts) is tests/test_mergequeue.py.


def test_accept_queues_the_run_and_touches_nothing(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    before = user_state(repo)
    response = post(client, token, task, "accept")
    assert response.status_code == 303 and response.headers["location"] == f"/tasks/{task}"
    assert user_state(repo) == before and root.exists()  # no git ran: the daemon merges
    queued = conn.execute("SELECT * FROM merge_queue").fetchall()
    assert len(queued) == 1 and queued[0]["status"] == "queued" and queued[0]["run_id"] == run["id"]
    assert store.get_task(conn, task)["status"] == "review"
    page = client.get(f"/tasks/{task}").text
    assert "Queued for merge (1st)" in page and "Accept (merge)" not in page
    # a second press does not queue it twice
    assert post(client, token, task, "accept").status_code == 303
    assert conn.execute("SELECT count(*) FROM merge_queue").fetchone()[0] == 1


def test_accept_htmx_answers_with_a_redirect(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    response = client.post(f"/tasks/{task}/accept", data={"_token": token}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and response.headers["HX-Redirect"] == f"/tasks/{task}"


# --------------------------------------------------------------- discard


def test_discard_removes_the_worktree_and_branch_and_leaves_the_working_copy(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    (root / "later.txt").write_text("never saved\n")
    (repo / "app.py").write_text("print('my edit in progress')\n")  # a dirty copy does not matter here
    head = git(repo, "rev-parse", "HEAD")
    response = post(client, token, task, "discard")
    assert response.status_code == 303 and response.headers["location"] == f"/tasks/{task}"
    assert not root.exists() and run["branch"] not in git(repo, "branch", "--list")
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "branch", "--list").split() == ["*", "main"]
    assert git(repo, "status", "--porcelain") == "M app.py"
    assert (repo / "app.py").read_text() == "print('my edit in progress')\n" and not (repo / "agent.txt").exists()
    row = conn.execute("SELECT worktree, branch FROM runs WHERE id = ?", (run["id"],)).fetchone()
    assert row["worktree"] is None and row["branch"] is None
    # the task stays in Review (To do would queue the agent again); the feed says what happened
    assert store.get_task(conn, task)["status"] == "review"
    assert not store.has_active_run(conn, task)
    comment = conn.execute("SELECT * FROM comments WHERE task_id = ?", (task,)).fetchone()
    assert comment["actor_id"] == actors.system_id(conn) and comment["author"] == "VibeTrack"
    assert "Discarded" in comment["body"] and run["branch"] in comment["body"]
    page = client.get(f"/tasks/{task}").text
    assert "review-changes" not in page and 'id="review"' in page
    # nothing left to discard or accept
    assert post(client, token, task, "discard").status_code == 422
    assert post(client, token, task, "accept").status_code == 422


# ---------------------------------------------------- active run and CSRF


@pytest.mark.parametrize("action", ["accept", "discard"])
def test_nothing_happens_while_the_agent_has_an_active_run(client, conn, repo, token, action):
    task, run, root = worked(conn, repo)
    queued = db.queue_run(conn, task, "manual")  # the agent is (about to be) at work again
    assert store.has_active_run(conn, task) and queued
    before = user_state(repo)
    response = post(client, token, task, action)
    assert response.status_code == 422 and "Wait for the run to finish" in response.text
    assert user_state(repo) == before and root.exists()
    assert store.get_task(conn, task)["status"] == "review"
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0
    with pytest.raises(store.Invalid):
        getattr(runchanges, action)(conn, task)


@pytest.mark.parametrize("action", ["accept", "discard"])
def test_the_actions_need_the_token_a_login_and_a_same_site_post(app, client, conn, repo, token, action):
    task, run, root = worked(conn, repo)
    before = user_state(repo)
    url = f"/tasks/{task}/{action}"
    assert client.post(url, follow_redirects=False).status_code == 403  # no token
    assert client.post(url, data={"_token": "wrong"}, follow_redirects=False).status_code == 403
    assert client.post(url, headers={"X-VT-Token": "wrong"}, follow_redirects=False).status_code == 403
    anon = TestClient(app, base_url=BASE, headers={"Origin": BASE})  # never logged in
    assert anon.post(url, data={"_token": token}, headers={"X-VT-Token": token}).status_code == 401
    bare = TestClient(app, base_url=BASE, cookies=dict(client.cookies))  # no Origin, like a cross-site form
    assert bare.post(url, data={"_token": token}, follow_redirects=False).status_code == 403
    assert bare.post(url, data={"_token": token}, headers={"Origin": "http://evil.example"},
                     follow_redirects=False).status_code == 403
    assert user_state(repo) == before and root.exists()
    assert store.get_task(conn, task)["status"] == "review"
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0
    assert client.get(url).status_code == 405  # a link cannot trigger it


def test_an_unknown_task_is_a_404(client, token):
    assert post(client, token, 9999, "accept").status_code == 404
    assert post(client, token, 9999, "discard").status_code == 404


# ------------------------------------------------------------------- CLI


def test_show_prints_the_stat_of_the_run(conn, repo, capsys):
    task, run, root = worked(conn, repo)
    cli.cmd_show(argparse.Namespace(run=run["id"]))
    out = capsys.readouterr().out
    assert f"branch:      {run['branch']}" in out and "1 file(s), +1 -0" in out and "agent.txt" in out
    worktree.remove(root, repo=repo, branch=run["branch"])
    conn.execute("UPDATE runs SET branch = ?, worktree = NULL WHERE id = ?", (run["branch"], run["id"]))
    cli.cmd_show(argparse.Namespace(run=run["id"]))
    out = capsys.readouterr().out
    assert "cannot be read" in out and "no longer exists" in out


# ------------------------------------------------- a run that changed nothing


def test_an_empty_run_shows_the_notice_not_accept_and_loses_its_worktree(client, conn, repo, token):
    task, run, root = worked(conn, repo, prompt="just look around")  # no WRITE, and no RESULT line
    assert not root.exists()  # the folder went at once
    assert run["branch"] in git(repo, "branch", "--list")  # the branch stays until the task is closed
    # no verdict and no change: the agent stopped, so the task shows blocked
    assert run["outcome"] == "blocked"
    page = client.get(f"/tasks/{task}").text
    assert "The agent changed nothing" in page and "st-blocked" in page
    assert "Accept (merge)" not in page and "Discard" not in page and f"/tasks/{task}/accept" not in page
    assert "Close" in page and "Return to agent" in page
    assert f"/tasks/{task}/close-empty" in page and f"/tasks/{task}/send-back" in page


def test_an_empty_run_that_says_done_stays_done(conn, repo):
    task, run, root = worked(conn, repo, prompt="VERDICT just answer")
    assert run["outcome"] == "done" and not root.exists()


def test_closing_an_empty_run_removes_its_branch_and_moves_the_task_to_done(client, conn, repo, token):
    task, run, root = worked(conn, repo, prompt="nothing")
    assert post(client, token, task, "close-empty").status_code == 303
    assert run["branch"] not in git(repo, "branch", "--list") and git(repo, "branch", "--list").split() == ["*", "main"]
    assert store.get_task(conn, task)["status"] == "done"
    assert "worktree" in worktree_list(repo) and run["branch"] not in worktree_list(repo)
    row = conn.execute("SELECT worktree, branch FROM runs WHERE id = ?", (run["id"],)).fetchone()
    assert row["worktree"] is None and row["branch"] is None


def test_a_run_with_changes_cannot_be_closed_as_empty(client, conn, repo, token):
    task, run, root = worked(conn, repo)  # WRITE: agent.txt is new
    response = post(client, token, task, "close-empty")
    assert response.status_code == 422
    assert root.exists() and store.get_task(conn, task)["status"] == "review"


def test_sending_an_empty_run_back_continues_the_session_in_the_same_worktree(client, conn, repo, token):
    task, run, root = worked(conn, repo, prompt="nothing")
    keep_session(run)
    response = post(client, token, task, "send-back", reason="empty")
    assert response.status_code == 303
    assert store.get_task(conn, task)["status"] == "in_progress"
    queued = conn.execute("SELECT * FROM runs WHERE task_id = ? AND status = 'queued'", (task,)).fetchone()
    assert queued["resume_session"] == run["session_id"] and "without changing any file" in queued["message"]
    assert runner.execute(queued["id"], threading.Event(), runner.Registry()) == "ok"
    again = conn.execute("SELECT * FROM runs WHERE id = ?", (queued["id"],)).fetchone()
    assert again["branch"] == run["branch"] and again["worktree"] == run["worktree"]
    assert post(client, token, task, "send-back", reason="nope").status_code == 422


# ------------------------------------- why the merge queue could not merge
# Accept only queues; the daemon's merge worker (`drain` here) merges. Why it
# could not is shown in the Review panel by the merge problem panel.


def drain(conn, rounds=20) -> None:
    """What the daemon does, without its threads (see tests/test_mergequeue.py)."""
    stopping = threading.Event()
    for _ in range(rounds):
        mergequeue.settle(conn)
        waiting = [r["id"] for r in conn.execute("SELECT id FROM runs WHERE status = 'queued' ORDER BY id")]
        for run_id in waiting:
            runner.execute(run_id, stopping, runner.Registry())
        moved = mergequeue.process_next(conn, stopping)
        if moved is None and not waiting and not mergequeue.has_work(conn):
            return


def accepted(client, conn, token, task):
    assert post(client, token, task, "accept").status_code == 303
    drain(conn)
    return mergequeue.latest_item(conn, task)


def dirty_case(conn, repo):
    task, run, root = worked(conn, repo)  # the agent adds agent.txt
    (repo / "app.py").write_text("print('my edit in progress')\n")
    (repo / "scratch.txt").write_text("untracked, never listed\n")
    return task, run, root


def refusing_hook(repo, text="lint failed: no tabs please"):
    hook = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho '{text}'\nexit 1\n")
    hook.chmod(0o755)
    return hook


def test_a_dirty_working_copy_is_saved_as_a_wip_commit_and_merged(client, conn, repo, token):
    task, run, root = dirty_case(conn, repo)
    row = accepted(client, conn, token, task)
    assert row["status"] == "merged" and store.get_task(conn, task)["status"] == "done"
    assert git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert (repo / "app.py").read_text() == "print('my edit in progress')\n" and (repo / "agent.txt").exists()
    subjects = git(repo, "log", "--format=%s", "--first-parent", "-3").split("\n")
    assert subjects[1].startswith("WIP before merging SITE-") and subjects[0].startswith("Merge SITE-")
    assert git(repo, "rev-list", "--merges", "--count", "HEAD") == "1"


def test_a_hook_that_refuses_the_wip_commit_shows_the_files_the_output_and_the_choices(client, conn, repo, token):
    task, run, root = dirty_case(conn, repo)
    refusing_hook(repo)
    before = main_state(repo)
    row = accepted(client, conn, token, task)
    assert row["status"] == "failed" and row["problem"] == "dirty"
    assert main_state(repo) == before and not (repo / "agent.txt").exists()
    assert git(repo, "diff", "--cached", "--name-only") == ""  # nothing left staged
    assert store.get_task(conn, task)["status"] == "review" and root.exists()
    text = client.get(f"/tasks/{task}").text
    assert 'id="merge-problem"' in text and "uncommitted changes" in text
    assert " M app.py" in text and "scratch.txt" not in text and "lint failed: no tabs please" in text
    assert "Commit my changes and merge" in text
    assert "Stash my changes, merge, and bring them back" in text
    assert 'name="dirty" value="commit"' in text and 'name="dirty" value="stash"' in text
    assert f"/merge/{row['id']}/retry" in text and "WIP before merging SITE-" in text
    # the polled part of the panel says the same
    assert "lint failed: no tabs please" in client.get(f"/partials/tasks/{task}/merge").text


def test_the_list_of_dirty_files_stops_at_twenty(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    for index in range(25):
        (repo / f"f{index:02}.txt").write_text("x\n")
    git(repo, "add", "-A")  # staged, so they count
    refusing_hook(repo)
    accepted(client, conn, token, task)
    text = client.get(f"/tasks/{task}").text
    assert text.count("A  f") == 20 and "and 5 more" in text


def test_stash_merge_and_restore_finishes_the_merge_and_brings_the_changes_back(client, conn, repo, token):
    task, run, root = dirty_case(conn, repo)
    refusing_hook(repo)
    row = accepted(client, conn, token, task)
    head = git(repo, "rev-parse", "HEAD")
    response = client.post(f"/merge/{row['id']}/retry", data={"_token": token, "dirty": "stash"},
                           follow_redirects=False)
    assert response.status_code == 303
    drain(conn)
    assert mergequeue.latest_item(conn, task)["status"] == "merged"
    assert store.get_task(conn, task)["status"] == "done"
    assert git(repo, "status", "--porcelain", "--untracked-files=no") == "M app.py"  # back, uncommitted
    assert (repo / "app.py").read_text() == "print('my edit in progress')\n" and (repo / "agent.txt").exists()
    assert git(repo, "stash", "list") == ""  # not left behind
    assert git(repo, "rev-list", "--count", f"{head}..HEAD") == "2"  # the agent's commit and the merge
    assert "WIP" not in git(repo, "log", "--format=%s")
    body = " ".join(c["body"] for c in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task,)))
    assert "stashed for the merge and put back" in body


def test_a_stash_that_cannot_come_back_stays_and_the_feed_says_how_to_get_it(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    (root / "app.py").write_text("print('the agent')\n")
    git(root, *IDENT, "commit", "--quiet", "-am", "agent edits app.py")
    (repo / "app.py").write_text("print('the user')\n")  # the same line, uncommitted
    refusing_hook(repo)
    row = accepted(client, conn, token, task)
    assert row["problem"] == "dirty"
    assert client.post(f"/merge/{row['id']}/retry", data={"_token": token, "dirty": "stash"},
                       follow_redirects=False).status_code == 303
    drain(conn)
    assert store.get_task(conn, task)["status"] == "done"  # the merge itself went through
    assert git(repo, "status", "--porcelain") == "" and (repo / "app.py").read_text() == "print('the agent')\n"
    assert not (Path(git(repo, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").exists()
    assert len(git(repo, "stash", "list").split("\n")) == 1  # kept
    body = " ".join(c["body"] for c in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task,)))
    assert "stash" in body and "git stash pop" in body
    assert git(repo, "stash", "show", "-p", "stash@{0}").count("the user") == 1


def test_an_unknown_choice_for_the_changes_is_refused(client, conn, repo, token):
    task, run, root = dirty_case(conn, repo)
    refusing_hook(repo)
    row = accepted(client, conn, token, task)
    response = client.post(f"/merge/{row['id']}/retry", data={"_token": token, "dirty": "nope"},
                           follow_redirects=False)
    assert response.status_code == 422 and mergequeue.get_item(conn, row["id"])["status"] == "failed"


# ------------------------------------------------------ a conflict, a stale base


def conflicting_case(conn, repo):
    task, run, root = worked(conn, repo)
    (root / "app.py").write_text("print('the agent')\n")
    git(root, *IDENT, "commit", "--quiet", "-am", "agent edits app.py")
    (repo / "app.py").write_text("print('main moved on')\n")
    commit_all(repo, "the user changed the same line")
    return task, run, root


def test_a_conflict_the_agent_cannot_settle_shows_the_files_and_the_button_and_leaves_main_clean(
        client, conn, repo, token, monkeypatch):
    monkeypatch.setattr(mergequeue, "MAX_ROUNDS", 0)  # the agent is not asked: it fails at once
    task, run, root = conflicting_case(conn, repo)
    before = main_state(repo)
    row = accepted(client, conn, token, task)
    assert row["status"] == "failed" and row["problem"] == "conflict"
    text = client.get(f"/tasks/{task}").text
    assert "Merge conflict in main" in text and "app.py" in text
    assert "Return to agent: update the branch from main and settle the conflicts" in text
    assert f"/merge/{row['id']}/return" in text
    assert main_state(repo) == before and git(repo, "status", "--porcelain") == ""
    assert not (Path(git(repo, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").exists()
    assert store.get_task(conn, task)["status"] == "review" and root.exists()


def test_returning_a_conflict_continues_the_session_with_a_note(client, conn, repo, token, monkeypatch):
    monkeypatch.setattr(mergequeue, "MAX_ROUNDS", 0)
    task, run, root = conflicting_case(conn, repo)
    keep_session(run)
    row = accepted(client, conn, token, task)
    assert client.post(f"/merge/{row['id']}/return", data={"_token": token},
                       follow_redirects=False).status_code == 303
    assert store.get_task(conn, task)["status"] == "in_progress"
    queued = conn.execute("SELECT * FROM runs WHERE task_id = ? AND status = 'queued'", (task,)).fetchone()
    assert queued["resume_session"] == run["session_id"]
    assert "app.py" in queued["message"] and "git merge main" in queued["message"]
    assert runner.execute(queued["id"], threading.Event(), runner.Registry()) == "ok"
    # the agent resolves it in its own worktree (here: by hand), and accepting then works
    done = conn.execute("SELECT * FROM runs WHERE id = ?", (queued["id"],)).fetchone()
    assert done["worktree"] == run["worktree"] and store.get_task(conn, task)["status"] == "review"
    proc = subprocess.run(["git", "-C", str(root), *IDENT, "merge", "main"], capture_output=True, text=True)
    assert proc.returncode != 0
    (root / "app.py").write_text("print('both')\n")
    git(root, "add", "app.py")
    git(root, *IDENT, "commit", "--quiet", "-m", "resolved")
    assert accepted(client, conn, token, task)["status"] == "merged"
    assert (repo / "app.py").read_text() == "print('both')\n" and store.get_task(conn, task)["status"] == "done"


@pytest.mark.parametrize("moved, words", [(1, "1 commit behind"), (2, "2 commits behind"), (5, "5 commits behind")])
def test_a_base_that_main_left_behind_is_shown(client, conn, repo, moved, words):
    task, run, root = worked(conn, repo)
    for index in range(moved):
        (repo / f"later{index}.txt").write_text("x\n")
        commit_all(repo, f"main moves on {index}")
    page = client.get(f"/tasks/{task}").text
    assert f"The branch was made from an older version of main ({words})" in page


def test_a_current_base_shows_no_stale_note(client, conn, repo):
    task, run, root = worked(conn, repo)
    assert "The branch was made from an older version" not in client.get(f"/tasks/{task}").text


def test_a_planning_run_leaves_no_branch_to_merge(client, conn, repo):
    """The Product Owner only reads: its worktree and branch go with the run,
    and Review of the epic offers no changes to accept."""
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    epic = store.create_task(conn, project, "Big thing", "plan it")
    store.set_status(conn, epic, "in_progress")
    run_id = db.queue_run(conn, epic, "manual", purpose="plan")
    runner.execute(run_id, threading.Event(), runner.Registry())
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert (run["worktree"], run["branch"], run["base_commit"]) == (None, None, None)
    assert "vibetrack/" not in git(repo, "branch", "--list") and "worktrees" not in worktree_list(repo)
    assert runchanges.latest_run(conn, epic) is None
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (epic,))
    page = client.get(f"/tasks/{epic}").text
    assert 'id="review-changes"' not in page and "cannot be read" not in page
    with pytest.raises(store.Invalid):
        runchanges.accept(conn, epic)


def test_the_cli_takes_a_task_by_its_project_and_number(conn, repo, capsys):
    """`vibetrack run SHOP-1` is task 1 of SHOP, not the task whose global id is 1."""
    site = store.create_project(conn, "Site", "SITE", [str(repo)])
    shop = store.create_project(conn, "Shop", "SHOP", [str(repo)])
    first = store.create_task(conn, site, "Site work", "do it")
    other = store.create_task(conn, shop, "Shop work", "do it")
    assert (first, other) == (1, 2) and store.ref_of(conn, other) == "SHOP-1"
    cli.main(["run", "SHOP-1"])
    assert [r["task_id"] for r in conn.execute("SELECT task_id FROM runs")] == [other]
    with pytest.raises(SystemExit):
        cli.main(["run", "NOPE-1"])


# ------------------------------------------------- files opened in the dashboard


def test_a_file_of_the_run_opens_in_the_dashboard(client, conn, repo):
    task, run, root = worked(conn, repo)
    (root / "docs").mkdir()
    (root / "docs" / "brief.md").write_text("# Brief\n\n| a | b |\n|---|---|\n| 1 | <i>2</i> |\n")
    (root / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "page.html").write_text("<script>alert(1)</script>")
    store.add_comment(conn, task, "Read `brief.md` and `app.py:1`, not `nothing.md`.", actors.system_id(conn))
    page = client.get(f"/tasks/{task}").text
    # the changes list and the mentions in the feed link to the file
    assert f'href="/runs/{run["id"]}/files/docs/brief.md" title="Open the file">docs/brief.md</a>' in page
    assert f'<a class="file-link" href="/runs/{run["id"]}/files/docs/brief.md"><code>brief.md</code></a>' in page
    assert f'href="/runs/{run["id"]}/files/app.py"><code>app.py:1</code></a>' in page
    assert "<code>nothing.md</code>" in page
    doc = client.get(f"/runs/{run['id']}/files/docs/brief.md")
    assert doc.status_code == 200 and "<th>a</th>" in doc.text and "&lt;i&gt;2&lt;/i&gt;" in doc.text
    source = client.get(f"/runs/{run['id']}/files/docs/brief.md?view=source").text
    assert '<pre class="file-text"' in source and "| a | b |" in source
    # a picture is shown in the page and served as a picture; HTML never as HTML
    assert f'<img src="/runs/{run["id"]}/raw/shot.png"' in client.get(f"/runs/{run['id']}/files/shot.png").text
    raw = client.get(f"/runs/{run['id']}/raw/shot.png")
    assert raw.status_code == 200 and raw.headers["content-type"] == "image/png"
    assert "&lt;script&gt;" in client.get(f"/runs/{run['id']}/files/page.html").text
    assert client.get(f"/runs/{run['id']}/raw/page.html").status_code == 404
    # a folder lists what lies in it, and the top of the repository too
    store.add_comment(conn, task, "All of it is in `docs/`.", actors.system_id(conn))
    assert f'href="/runs/{run["id"]}/files/docs"><code>docs/</code></a>' in client.get(f"/tasks/{task}").text
    listed = client.get(f"/runs/{run['id']}/files/docs").text
    assert f'href="/runs/{run["id"]}/files/docs/brief.md"' in listed and "1 item" in listed
    top = client.get(f"/runs/{run['id']}/files/").text
    assert f'href="/runs/{run["id"]}/files/docs"' in top and "shot.png" in top
    for bad in ("../repo/app.py", "nothing.md", ".git/config", "nodir/"):
        assert client.get(f"/runs/{run['id']}/files/{bad}").status_code == 404


def test_a_pdf_of_the_reports_is_shown_and_any_file_can_be_downloaded(client, conn, repo):
    """A PDF the agent wrote to the project's reports folder shows in the
    browser's own viewer and downloads; other binaries download only."""
    from vibetrack import reports
    task, run, root = worked(conn, repo)
    project = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task,)).fetchone()[0]
    kept = reports.folder(conn, project)
    (kept / "\u041e\u0442\u0447\u0451\u0442 guide.pdf").write_bytes(b"%PDF-1.4\n\0binary")
    (root / "data.bin").write_bytes(b"\0\1\2")
    worktree.save_changes(root, "a binary")
    name = "%40reports/%D0%9E%D1%82%D1%87%D1%91%D1%82%20guide.pdf"  # as the page writes it
    page = client.get(f"/runs/{run['id']}/files/{name}")
    assert page.status_code == 200 and f'<iframe class="file-pdf" src="/runs/{run["id"]}/raw/{name}"' in page.text
    assert "frame-src 'self'" in page.headers["content-security-policy"]
    assert f'href="/runs/{run["id"]}/download/{name}" download' in page.text
    raw = client.get(f"/runs/{run['id']}/raw/{name}")
    assert raw.status_code == 200 and raw.headers["content-type"] == "application/pdf"
    policy = raw.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "frame-ancestors 'self'" in policy and "script" not in policy
    saved = client.get(f"/runs/{run['id']}/download/{name}")
    assert saved.status_code == 200 and saved.content.startswith(b"%PDF")
    assert saved.headers["content-disposition"].startswith("attachment;")
    assert saved.headers["content-type"] == "application/octet-stream"
    # a binary file of the branch: not shown, not sent raw, but downloadable
    assert "Download it to open it" in client.get(f"/runs/{run['id']}/files/data.bin").text
    assert client.get(f"/runs/{run['id']}/raw/data.bin").status_code == 404
    worktree.remove(root)
    got = client.get(f"/runs/{run['id']}/download/data.bin")
    assert got.status_code == 200 and got.content == b"\0\1\2"
    assert got.headers["content-disposition"] == "attachment; filename*=utf-8''data.bin"
    for bad in ("../repo/app.py", "nothing.bin", ".git/config", "@reports/../x", "@reports"):
        assert client.get(f"/runs/{run['id']}/download/{bad}").status_code == 404


def test_a_file_is_read_from_the_branch_when_the_worktree_is_gone(client, conn, repo):
    task, run, root = worked(conn, repo)
    (root / "later.txt").write_text("kept\n")
    worktree.save_changes(root, "kept before cleanup")
    worktree.remove(root)
    page = client.get(f"/runs/{run['id']}/files/later.txt")
    assert page.status_code == 200 and "kept" in page.text and f"branch {run['branch']}" in page.text


def test_review_offers_approve_and_merge_when_approve_alone_would_be_refused(client, conn, repo, token):
    task, run, root = worked(conn, repo)
    page = client.get(f"/tasks/{task}").text
    head = page.split('id="review"', 1)[1].split("</header>", 1)[0]
    assert "Approve and merge" in head and f'action="/tasks/{task}/accept"' in head
    assert f'action="/tasks/{task}/review"' not in head
    assert runchanges.must_accept(conn, task)
    post(client, token, task, "accept")
    assert not runchanges.must_accept(conn, task)  # in the merge queue now


def test_a_folder_with_a_server_still_running_from_it_is_not_cleaned_away(conn, repo):
    """The agent was asked to leave a local server up: its run changed
    nothing, but the folder the server runs from stays until it stops."""
    task, run, root = worked(conn, repo)
    git(root, "checkout", "--quiet", "--", ".")
    (root / "agent.txt").unlink(missing_ok=True)  # the run changed nothing after all
    script = root / "server.py"
    created = worktree.Created(root, run["branch"], run["base_commit"])
    place = worktree.locate(repo)
    assert worktree.processes_in(root) == []
    script.write_text("import time\ntime.sleep(60)\n")
    server = subprocess.Popen([sys.executable, str(script)])
    try:
        for _ in range(100):
            if server.pid in worktree.processes_in(root):
                break
            __import__("time").sleep(0.05)
        assert server.pid in worktree.processes_in(root)
        script.unlink()  # the server keeps running; the folder holds no change again
        assert runner.settle_empty(created, place, "done") == "done" and root.is_dir()
    finally:
        server.kill()
        server.wait()
    assert runner.settle_empty(created, place, None) == "blocked" and not root.exists()


def test_a_task_closes_without_merging_and_keeps_its_branch(client, conn, repo, token):
    """The result is not the code (a render, an answer): the person closes the
    task, nothing is merged, the branch stays and nothing warns about it."""
    task, run, root = worked(conn, repo)
    head = client.get(f"/tasks/{task}").text.split('id="review"', 1)[1].split("</header>", 1)[0]
    assert "Close without merging" in head and f'action="/tasks/{task}/close-unmerged"' in head
    before = git(repo, "rev-parse", "HEAD")
    post(client, token, task, "close-unmerged")
    assert store.get_task(conn, task)["status"] == "done"
    assert git(repo, "rev-parse", "HEAD") == before  # nothing merged
    assert worktree.branch_exists(repo, run["branch"]) and mergequeue.active_item(conn, task) is None
    assert runchanges.stranded(conn, [task]) == {}
    page = client.get(f"/tasks/{task}").text
    assert "Closed without merging, as you chose" in page and "never merged" not in page
    assert "Closed without merging: nothing was merged" in page
    post(client, token, task, "accept")  # a change of mind: the branch is still there to merge
    assert mergequeue.active_item(conn, task) is not None
