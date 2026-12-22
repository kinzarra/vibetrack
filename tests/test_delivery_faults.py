"""What delivery and the merge queue do when something goes wrong: work git
cannot save, a refused push, a host that is away, odd bytes, long lists. The
stub host, the repositories and the fake agent are those of test_delivery.py."""

import io
import json
import subprocess
import sys
import threading
import unittest.mock
import zipfile
from pathlib import Path

import pytest
from test_delivery import (  # noqa: F401  (fixtures)
    FAKE_CLAUDE, IDENT, TOKEN, commit_all, conn, env, git, land, make_repo, notes, origin, pr_project, repo, row_of,
    run_queued, run_task, squash_merge, stub, tick, two_repo_project, xlsx,
)

from vibetrack import (
    connections, datacheck, db, delivery, deploys, housekeeping, mergequeue, plans, prhost, repomrs, runchanges, runner,
    store, worktree,
)


def agent(env, script: str) -> None:  # noqa: F811
    """The agent runs `script` in its folder before it answers."""
    launcher = env / "claude"
    launcher.write_text(f'#!/bin/sh\n{script}\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)


def local_project(conn, repo):  # noqa: F811
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def merge(conn, task):  # noqa: F811
    mergequeue.enqueue(conn, task)
    mergequeue.process_next(conn, threading.Event())
    return mergequeue.latest_item(conn, task)


def last_run(conn, task):  # noqa: F811
    return conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task,)).fetchone()


def merge_request_task(conn, env, origin, edit=None, attachment=None):  # noqa: F811
    """An epic on GitLab whose subtask's branch goes in a merge request task: (repo, epic, task, branch)."""
    folder = make_repo(env, origin, url="https://gitlab.com/acme/site.git")
    project = local_project(conn, folder)
    connections.save("gitlab.com", "gitlab", TOKEN)
    epic = store.create_task(conn, project, "Big feature", "do it")
    plans.set_epic(conn, epic, True)
    store.set_status(conn, epic, "in_progress")
    sub = store.create_task(conn, project, "Part", "part", parent_id=epic)
    if attachment:
        store.add_attachment(conn, sub, "receipts.xlsx", attachment)
    branch = f"vibetrack/{store.ref_of(conn, sub)}-run-9"
    git(folder, "checkout", "--quiet", "-b", branch)
    for name, text in (edit or {"agent.txt": "work\n"}).items():
        (folder / name).write_text(text)
    commit_all(folder, "work")
    git(folder, "checkout", "--quiet", "main")
    store.set_status(conn, sub, "done")
    plans.settle_epics(conn)
    [task] = repomrs.tasks_of(conn, epic)
    return folder, epic, task["id"], branch


# ------------------------------------------------------- work git cannot save

NESTED = "git init --quiet widget && echo x > widget/a.txt"
LOCKED = 'touch "$(git rev-parse --git-path index.lock)"'
CLONE = ("git init --quiet web && echo precious > web/a.txt && git -C web add -A && "
         "git -C web -c user.name=a -c user.email=a@example.com commit --quiet -m x")


@pytest.mark.parametrize("trouble", [NESTED, LOCKED, CLONE], ids=["nested", "locked", "clone"])
@pytest.mark.parametrize("edit", ["", "echo edited > app.py\n"], ids=["new files", "edits too"])
def test_work_git_cannot_save_is_never_deleted(conn, env, repo, trouble, edit):  # noqa: F811
    """`git add` failed without a word: the run "changed nothing", Accept
    "had nothing to merge", and the folder with the work was deleted."""
    agent(env, f"echo precious > new.py\n{edit}{trouble}")
    task, run_id = run_task(conn, local_project(conn, repo), prompt="do")
    root = Path(last_run(conn, task)["worktree"])
    assert (root / "new.py").read_text() == "precious\n"
    assert runchanges.has_changes(conn, last_run(conn, task))  # closing the task by hand says so
    found = merge(conn, task)
    assert found["status"] == "failed" and str(root) in found["detail"], found["detail"]
    assert store.get_task(conn, task)["status"] == "review" and (root / "new.py").exists()
    assert git(repo, "ls-tree", "--name-only", "main") == "app.py"
    conn.execute("UPDATE tasks SET status = 'canceled'")
    conn.execute("UPDATE merge_queue SET status = 'cancelled'")
    assert housekeeping.prune_worktrees(conn) == 0 and (root / "new.py").exists()
    # once the trouble is out of the way everything is saved, the files of the inner repository too
    subprocess.run(["rm", "-rf", str(root / "widget/.git"), str(root / "web/.git"),
                    git(root, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")], check=True)
    assert worktree.save_changes(root, "saved")
    saved = git(root, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "new.py" in saved and ("widget/a.txt" in saved) == (trouble == NESTED) and ("web/a.txt" in saved) == (trouble == CLONE)


def test_unsaved_work_in_a_pull_request_project_is_said(conn, env, repo, stub):  # noqa: F811
    agent(env, f"echo precious > new.py\n{NESTED}")
    task, _ = run_task(conn, pr_project(conn, repo), prompt="do")
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "failed" and "widget" in row["error"] and not stub.pulls


def test_work_in_another_repository_git_cannot_save_is_kept(conn, env, origin, repo, stub):  # noqa: F811
    project, _ = two_repo_project(conn, env, origin, repo)
    agent(env, 'for a in "$@"; do case "$a" in --add-dir=*front*) d="${a#--add-dir=}"; echo precious > "$d/new.py"; '
               'git init --quiet "$d/w"; echo 1 > "$d/w/a";; esac; done')
    task, _ = run_task(conn, project, prompt="WRITE x")
    [side] = json.loads(last_run(conn, task)["side_worktrees"])
    assert (Path(side["root"]) / "new.py").exists() and side["root"] in notes(conn, task)
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id = ?", (task,)).fetchone()[0] == 0


def test_a_detached_worktree_is_not_saved_into_nowhere(repo, env):  # noqa: F811
    root = env / "wt"
    worktree.create(repo, root, "vibetrack/X-1-run-1")
    git(root, "checkout", "--quiet", "--detach")
    assert worktree.save_changes(root, "x") is False  # nothing to lose: its commit is on a branch
    (root / "new.py").write_text("1\n")
    with pytest.raises(worktree.WorktreeError, match="no branch checked out"):
        worktree.save_changes(root, "x")


def test_an_untouched_submodule_can_be_saved_and_a_changed_one_cannot(repo, env):  # noqa: F811
    lib = env / "lib"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(lib)], check=True)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(lib), "libs/\u043c\u043e\u0439 lib")
    commit_all(repo, "submodule")
    root = env / "wt"
    worktree.create(repo, root, "vibetrack/X-1-run-1")
    git(root, "-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init")
    (root / "new.py").write_text("1\n")
    assert worktree.save_changes(root, "x")
    (root / "libs/\u043c\u043e\u0439 lib" / "app.py").write_text("changed\n")
    with pytest.raises(worktree.WorktreeError, match="\u043c\u043e\u0439 lib"):
        worktree.save_changes(root, "x")


# --------------------------------------------------------------- owner's data


def test_a_merge_request_task_is_checked_for_the_files_of_its_epic(conn, env, origin, stub):  # noqa: F811
    _, _, task, branch = merge_request_task(conn, env, origin, {"fixture.py": "ART = '00\u0426\u0411-000042'\n"},
                                            xlsx(["00\u0426\u0411-000042"]))
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "failed" and "00\u0446\u0431-000042" in row["error"]
    assert not stub.pulls and stub.sha(branch) == ""


def test_added_lines_keep_a_lone_carriage_return_inside_its_line(repo):  # noqa: F811
    git(repo, "checkout", "--quiet", "-b", "vibetrack/X-1-run-1")
    (repo / "f.txt").write_bytes(b"intro\rART-010285\nplain\r\nART-020202\n")
    commit_all(repo, "x")
    assert datacheck.added_lines(repo, "main", "HEAD") == [
        ("f.txt", 1, "intro\rART-010285"), ("f.txt", 2, "plain"), ("f.txt", 3, "ART-020202")]


def damaged_xlsx() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr("xl/workbook.xml", "<workbook/>")
        book.writestr("xl/sharedStrings.xml", "<sst>" + "".join(f"<t>A-{i * 7919}</t>" for i in range(500)) + "</sst>")
    data = bytearray(out.getvalue())
    start = data.find(b"sharedStrings.xml") + len(b"sharedStrings.xml")
    data[start:start + 40] = b"\xff" * 40
    return bytes(data)


def test_a_damaged_attachment_does_not_stop_the_merge(conn, repo):  # noqa: F811
    task = store.create_task(conn, local_project(conn, repo), "T", "WRITE")
    store.add_attachment(conn, task, "a.xlsx", damaged_xlsx())
    store.set_status(conn, task, "in_progress")
    runner.execute(db.queue_run(conn, task, "manual"), threading.Event(), runner.Registry())
    assert merge(conn, task)["status"] == "merged"


# --------------------------------------------------------------- merge queue


def test_an_unexpected_error_fails_the_item_and_retry_works(conn, repo, monkeypatch):  # noqa: F811
    task, _ = run_task(conn, local_project(conn, repo))

    def broken(*args):
        conn.execute("BEGIN")
        raise KeyError("secret text")

    with monkeypatch.context() as patched:
        patched.setattr(datacheck, "scan", broken)
        found = merge(conn, task)
    assert found["status"] == "failed" and "KeyError" in found["reason"] and "secret" not in found["reason"]
    mergequeue.retry(conn, found["id"])
    mergequeue.process_next(conn, threading.Event())
    assert mergequeue.latest_item(conn, task)["status"] == "merged"


@pytest.mark.parametrize("moved", [True, False])
def test_stashed_changes_come_back_when_git_does_not_end(conn, repo, monkeypatch, moved):  # noqa: F811
    """A `post-merge` hook that ran too long: main had moved, the item said
    "nothing was merged", and the user's changes stayed in a stash nobody named."""
    (repo / "mine.py").write_text("old\n")
    commit_all(repo, "mine")
    task, _ = run_task(conn, local_project(conn, repo))
    (repo / "mine.py").write_text("MINE\n")
    mergequeue.enqueue(conn, task)
    conn.execute("UPDATE merge_queue SET dirty = 'stash'")
    real = worktree.run_git

    def slow(folder, *args, **kwargs):
        if args[:2] == ("merge", "--ff-only"):
            if moved:
                real(folder, *args, **kwargs)
            raise worktree.WorktreeError("git merge timed out after 300s")
        return real(folder, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_git", slow)
    mergequeue.process_next(conn, threading.Event())
    found = mergequeue.latest_item(conn, task)
    assert (repo / "mine.py").read_text() == "MINE\n" and git(repo, "stash", "list") == ""
    assert found["status"] == ("merged" if moved else "failed")
    assert (repo / "agent.txt").exists() == moved


@pytest.mark.parametrize("old", [b"a\r\nb\r\nc\r\n", "\u043f\u0440\u0438\u0432\u0435\u0442\n\u043c\u0438\u0440\n".encode("cp1251")], ids=["crlf", "cp1251"])
@pytest.mark.parametrize("change", ["rm w.txt", "printf 'new\\r\\n' >> w.txt"], ids=["deleted", "edited"])
def test_revert_brings_back_the_same_bytes(conn, env, repo, old, change):  # noqa: F811
    (repo / "w.txt").write_bytes(old)
    commit_all(repo, "w")
    git(repo, "config", "diff.noprefix", "true")
    agent(env, change)
    task, _ = run_task(conn, local_project(conn, repo), prompt="do")
    assert merge(conn, task)["status"] == "merged"
    mergequeue.revert(conn, task)
    mergequeue.process_next(conn, threading.Event())
    found = mergequeue.latest_item(conn, task)
    assert found["status"] == "merged", found["reason"]
    assert (repo / "w.txt").read_bytes() == old


def test_conflicted_files_are_named_as_they_are(repo):  # noqa: F811
    name = "\u043c\u043e\u0439 \u0444\u0430\u0439\u043b.py"
    (repo / name).write_text("1\n")
    commit_all(repo, "a")
    git(repo, "checkout", "--quiet", "-b", "other")
    (repo / name).write_text("2\n")
    commit_all(repo, "b")
    git(repo, "checkout", "--quiet", "main")
    (repo / name).write_text("3\n")
    commit_all(repo, "c")
    worktree.run_git(repo, *IDENT, "merge", "other", check=False)
    assert worktree.conflicted_files(repo) == [name]


# ------------------------------------------------- pull requests and branches


def epic_in_front(conn, env, origin, repo, prompt="WRITE"):  # noqa: F811
    """An epic whose only subtask worked in the project's second repository: (front, epic)."""
    project, front = two_repo_project(conn, env, origin, repo)
    second = conn.execute("SELECT id FROM repos WHERE path = ?", (str(front),)).fetchone()["id"]
    epic = store.create_task(conn, project, "Big", "plan", status="backlog")
    sub = store.create_task(conn, project, "One", prompt, parent_id=epic, status="backlog", repo_id=second)
    store.set_status(conn, sub, "in_progress")
    runner.execute(db.queue_run(conn, sub, "manual"), threading.Event(), runner.Registry())
    land(conn, sub)
    return front, epic


def test_an_epic_that_worked_in_the_second_repository_opens_its_pull_request(conn, env, origin, repo, stub):  # noqa: F811
    front, epic = epic_in_front(conn, env, origin, repo)
    tick(conn)
    row = row_of(conn, epic)
    assert row["state"] == "open", row["error"]
    assert stub.pulls[1]["head"] == "vibetrack/SITE-1" and stub.sha("vibetrack/SITE-1") == row["pushed_sha"]
    # a fix of its checks works on that branch, in that repository
    agent(env, "echo fix > fix.txt")
    stub.check_runs = [{"id": 5, "name": "lint", "status": "completed", "conclusion": "failure", "app": {}}]
    tick(conn)
    run_queued(conn)
    root = Path(last_run(conn, epic)["worktree"])
    assert worktree.is_worktree_of(root, front) and git(root, "rev-parse", "--abbrev-ref", "HEAD") == "vibetrack/SITE-1"


def test_new_work_after_a_merged_side_merge_request_gets_a_new_one(conn, env, origin, repo, stub):  # noqa: F811
    project, front = two_repo_project(conn, env, origin, repo)
    task, _ = run_task(conn, project, prompt="WRITE OTHERREPOS")
    tick(conn)
    [first] = conn.execute("SELECT * FROM tasks WHERE parent_id = ?", (task,)).fetchall()
    squash_merge(env, origin, stub, row_of(conn, first["id"])["number"])
    tick(conn)
    assert store.get_task(conn, first["id"])["status"] == "done"
    store.send_to_agent(conn, task, "OTHERREPOS once more")
    run_queued(conn)
    tick(conn)
    second = conn.execute("SELECT * FROM tasks WHERE parent_id = ? ORDER BY id DESC", (task,)).fetchone()
    row = row_of(conn, second["id"])
    # the host still had the merged branch of the same name: it is replaced
    assert second["id"] != first["id"] and row["state"] == "open", row["error"]
    assert stub.sha(second["delivers"]) == git(front, "rev-parse", second["delivers"])


def test_a_closed_side_merge_request_is_not_opened_again_for_the_same_work(conn, env, origin, repo, stub):  # noqa: F811
    project, _ = two_repo_project(conn, env, origin, repo)
    write = 'for a in "$@"; do case "$a" in --add-dir=*front*) echo 1 > "${a#--add-dir=}/side.txt";; esac; done'
    agent(env, write)
    task, _ = run_task(conn, project, prompt="WRITE")
    agent(env, "")
    tick(conn)
    [mr] = conn.execute("SELECT * FROM tasks WHERE parent_id = ?", (task,)).fetchall()
    stub.pulls[row_of(conn, mr["id"])["number"]]["state"] = "closed"
    tick(conn)
    store.send_to_agent(conn, task, "WRITE only here")
    run_queued(conn)
    assert last_run(conn, task)["side_worktrees"]  # the run had the same branch, with the work that was closed
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id = ?", (task,)).fetchone()[0] == 1


def test_a_merge_after_a_refused_push_is_noticed(conn, env, origin, repo, stub):  # noqa: F811
    """The owner pressed "Update branch" on the host: the next push is refused,
    and nobody looked at the pull request again."""
    task, _ = run_task(conn, pr_project(conn, repo))
    tick(conn)
    branch = row_of(conn, task)["head_branch"]
    clone = env / "clone"
    subprocess.run(["git", "clone", "--quiet", "-b", branch, str(origin), str(clone)], check=True)
    (clone / "up").write_text("u")
    commit_all(clone, "Update branch")
    git(clone, "push", "--quiet", "origin", branch)
    store.send_to_agent(conn, task, "WRITE more")
    run_queued(conn)
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "failed" and "it has commits there that the local branch lacks" in row["error"]
    squash_merge(env, origin, stub, 1)
    assert delivery.has_work(conn, db.now() + 10**6)
    tick(conn)
    assert row_of(conn, task)["state"] == "merged"
    assert "came after the merged version" in notes(conn, task) and worktree.branch_exists(repo, branch)


def test_data_is_taken_out_of_the_branch_a_merge_request_task_carries(conn, env, origin, stub):  # noqa: F811
    folder, _, task, branch = merge_request_task(conn, env, origin, {"export.csv": "a\n", "agent.txt": "work\n"})
    tick(conn)
    assert row_of(conn, task)["state"] == "failed" and last_run(conn, task)["purpose"] == delivery.PURPOSE
    run_queued(conn)
    assert Path(last_run(conn, task)["worktree"]).name == f"mr-{task}"
    git(Path(last_run(conn, task)["worktree"]), "add", "-A")
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "open", row["error"]
    assert "export.csv" not in git(folder, "ls-tree", "--name-only", branch).split()


def test_a_reply_on_a_failed_epic_works_on_the_epic_s_branch(conn, env, origin, repo, stub):  # noqa: F811
    _, epic = epic_in_front(conn, env, origin, repo)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    tick(conn)
    assert row_of(conn, epic)["state"] == "failed"
    store.set_status(conn, epic, "in_progress")
    db.queue_run(conn, epic, "manual", message="WRITE a fix")
    run_queued(conn)
    assert last_run(conn, epic)["worktree"] == str(delivery.integration_dir(conn, store.get_task(conn, epic)))


def test_gitlab_locked_is_still_open_and_closed_goes_to_review(conn, env, origin, stub):  # noqa: F811
    _, _, task, _ = merge_request_task(conn, env, origin)
    stub.pipeline = {"id": 5, "status": "running"}
    tick(conn)
    stub.pulls[1]["state"] = "locked"  # GitLab is merging it
    tick(conn)
    assert row_of(conn, task)["state"] == "open" and store.get_task(conn, task)["status"] == "in_progress"
    stub.pulls[1]["state"] = "closed"
    tick(conn)
    assert row_of(conn, task)["state"] == "closed" and store.get_task(conn, task)["status"] == "review"


# --------------------------------------------------- the host or network is away


def answers(monkeypatch, stub, status):  # noqa: F811
    monkeypatch.setattr(stub, "github", lambda *a: ("status", status))


@pytest.mark.parametrize("status", [429, 503])
def test_a_host_that_is_away_is_tried_again_by_itself(conn, repo, stub, monkeypatch, status):  # noqa: F811
    task, _ = run_task(conn, pr_project(conn, repo))
    with monkeypatch.context() as away:
        answers(away, stub, status)
        tick(conn)
        row = row_of(conn, task)
        assert row["state"] == "opening" and "tried again" in row["error"] and row["next_poll_at"] > db.now()
        assert "Could not deliver" not in notes(conn, task)
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "open" and row["error"] is None and row["poll_errors"] == 0


def test_a_push_without_network_is_tried_again_and_given_up_in_the_end(conn, repo, stub):  # noqa: F811
    task, _ = run_task(conn, pr_project(conn, repo))
    address = git(repo, "config", "--get-regexp", "insteadof").split()[0]
    git(repo, "config", "--unset", address)
    git(repo, "config", "url.http://127.0.0.1:1/.insteadOf", "https://github.com/")
    tick(conn)
    row = row_of(conn, task)
    assert row["state"] == "opening" and "could not be reached" in row["error"]
    for _ in range(delivery.MAX_WAITS):
        tick(conn)
    assert row_of(conn, task)["state"] == "failed"
    assert notes(conn, task).count("Could not deliver") == 1 and "tried 12 times" in notes(conn, task)


def test_rate_limits_are_told_from_missing_rights():
    limited = prhost.rate_limited
    assert limited(429, None, "") and limited(403, {"x-ratelimit-remaining": "0"}, "")
    assert limited(403, {"retry-after": "60"}, "") and limited(403, {}, "You have exceeded a secondary rate limit")
    assert not limited(403, {"x-ratelimit-remaining": "41"}, "Resource not accessible") and not limited(404, {}, "")


def merged_row(conn, env, origin, repo, stub):  # noqa: F811
    task, _ = run_task(conn, pr_project(conn, repo))
    tick(conn)
    squash_merge(env, origin, stub, 1)
    tick(conn)
    return task


def test_a_rate_limit_does_not_end_the_watch_of_a_deploy(conn, env, origin, repo, stub):  # noqa: F811
    task = merged_row(conn, env, origin, repo, stub)
    limit = prhost.HostError("limit", status=403, temporary=True)
    with unittest.mock.patch.object(prhost.GitHub, "commit_runs", side_effect=limit):
        delivery.process(conn, threading.Event(), now=db.now() + 90)
    row = row_of(conn, task)
    assert row["deploy_state"] == "waiting" and row["poll_errors"] == 1


def test_a_failed_deploy_that_is_due_again_wakes_the_worker(conn, env, origin, repo, stub):  # noqa: F811
    merged_row(conn, env, origin, repo, stub)
    now = db.now()
    conn.execute("UPDATE pull_requests SET deploy_state = 'failed', deploy_finished_at = ?, next_poll_at = ?",
                 (now, now + deploys.RECHECK_SEC))
    assert not delivery.has_work(conn, now)
    assert delivery.has_work(conn, now + deploys.RECHECK_SEC)
    assert not delivery.has_work(conn, now + deploys.RECHECK_FOR_SEC + 1)


# ---------------------------------------------------------- lists and feedback


def paged(stub):  # noqa: F811
    """The stub's lists come in pages, as the real hosts send them."""
    def page(answer, query):
        size, number = int(query.get("per_page", ["30"])[0]), int(query.get("page", ["1"])[0])
        cut = slice((number - 1) * size, number * size)
        if isinstance(answer, dict):
            return {k: v[cut] if isinstance(v, list) else v for k, v in answer.items()}
        return answer[cut] if isinstance(answer, list) else answer

    for name in ("github", "gitlab"):
        real = getattr(stub, name)
        setattr(stub, name, lambda m, p, q, b, real=real: page(real(m, p, q, b), q) if m == "GET" else real(m, p, q, b))


def test_every_page_of_checks_and_comments_is_read(conn, repo, stub):  # noqa: F811
    paged(stub)
    task, _ = run_task(conn, pr_project(conn, repo))
    tick(conn)
    ok = {"status": "completed", "conclusion": "success", "app": {}}
    stub.check_runs = [{"id": i, "name": f"c{i}", **ok} for i in range(100)]
    stub.statuses = [{"context": f"s{i}", "state": "success"} for i in range(40)] + [{"context": "last", "state": "failure"}]
    stub.comments = [{"id": i, "user": {"login": "owner"}, "author_association": "OWNER", "body": f"c{i}",
                      "created_at": "2030-01-01T00:00:00Z"} for i in range(230)]
    view = connections.provider_for(prhost.Remote("github.com", "acme/site", "github")).view("acme/site", 1)
    assert len(view.checks) == 141 and view.checks_state == "failing" and len(view.feedback) == 230


def test_gitlab_notes_past_the_first_page_are_read(conn, stub):  # noqa: F811
    paged(stub)
    connections.save("gitlab.com", "gitlab", TOKEN)
    stub.pulls[1] = {"head": "x", "state": "opened", "merge_sha": None, "url": "u"}
    stub.notes = [{"id": i, "system": True} for i in range(100)] + [
        {"id": 100, "body": "please", "author": {"username": "owner", "id": 1}, "created_at": "2030-01-01T00:00:00Z"}]
    view = connections.provider_for(prhost.Remote("gitlab.com", "acme/site", "gitlab")).view("acme/site", 1)
    assert [f["body"] for f in view.feedback] == ["please"]


def test_a_comment_drafted_before_the_last_look_is_handed_over_once_submitted(conn, repo, stub):  # noqa: F811
    task, _ = run_task(conn, pr_project(conn, repo))
    tick(conn)
    owner = {"user": {"login": "owner"}, "author_association": "OWNER"}
    line = {"id": 2, "body": "DRAFTED", "path": "a", "line": 1, "created_at": "2030-01-01T10:00:00Z",
            "pull_request_review_id": 3, **owner}
    stub.comments = [{"id": 1, "body": "later", "created_at": "2030-01-01T10:05:00Z", **owner}]
    stub.line_comments = [line]  # a review the list of reviews does not have yet: it waits
    tick(conn)
    assert "DRAFTED" not in last_run(conn, task)["message"] and "later" in last_run(conn, task)["message"]
    run_queued(conn)
    stub.reviews = [{"id": 3, "state": "CHANGES_REQUESTED", "body": "", "submitted_at": "2030-01-01T10:10:00Z", **owner}]
    for _ in range(4):
        tick(conn)
        run_queued(conn)
    said = [r["message"] or "" for r in conn.execute("SELECT message FROM runs ORDER BY id")]
    assert len(said) == 3 and "DRAFTED" in said[2] and "later" not in said[2]
