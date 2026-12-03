"""Closing a task by hand must not strand the work on its run's branch.

The story: an epic of a pull request project, planned into subtasks; the owner
moved each subtask from Review to Done with the status buttons instead of
Accept. Nothing reached the epic's integration branch, the epic said all was
well, the next subtasks started from an empty branch and the pull request
would have carried nothing. Now Done on such a subtask is taken as Accept, a
subtask already closed that way shows Accept again, the epic and its pull
request say which subtasks are closed but not merged and wait for them, and a
dependent subtask does not start before the work is in. A task of a `local`
project with unmerged changes is not closed by hand (Accept or Discard first).

Real git in temporary folders and the stub host of tests/test_delivery.py."""

import json
import threading

import pytest
from conftest import logged_in
from test_delivery import (  # noqa: F401  (fixtures)
    conn,
    env,
    git,
    origin,
    pr_project,
    repo,
    row_of,
    run_task,
    stub,
    tick,
)

from vibetrack import db, delivery, mergequeue, plans, runchanges, runner, store, taskqueue
from vibetrack.web import views
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
BRANCH = "vibetrack/SITE-1"


@pytest.fixture(autouse=True)
def fresh_cache():
    remembered = getattr(runchanges, "_changed", {})
    remembered.clear()  # run ids repeat from one test database to the next
    yield
    remembered.clear()


@pytest.fixture
def client(env):  # noqa: F811
    return logged_in(create_app(7878), BASE)


def hx(client):
    return {"HX-Request": "true", "X-VT-Token": client.app.state.token}


def run_sub(conn, epic, project, title, prompt="WRITE it", depends_on=None):  # noqa: F811
    """A subtask whose run ends in Review (with a change when the prompt says WRITE)."""
    sub = store.create_task(conn, project, title, prompt, parent_id=epic, status="backlog", depends_on=depends_on)
    store.set_status(conn, sub, "in_progress")
    assert runner.execute(db.queue_run(conn, sub, "manual"), threading.Event(), runner.Registry()) == "ok"
    assert store.get_task(conn, sub)["status"] == "review"
    return sub


def make_epic(conn, project):  # noqa: F811
    """An epic whose plan was approved (its page shows the subtasks' progress)."""
    epic = store.create_task(conn, project, "Big thing", "plan it", status="backlog")
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (epic,))
    conn.execute("INSERT INTO plans (task_id, status, body, created_at, decided_at) VALUES (?, 'approved', ?, ?, ?)",
                 (epic, json.dumps({"summary": "", "subtasks": []}), db.now(), db.now()))
    return epic


def merge_all(conn):  # noqa: F811
    while mergequeue.process_next(conn, threading.Event()) is not None:
        pass


def in_branch(repo, branch=BRANCH) -> str:  # noqa: F811
    return git(repo, "show", f"{branch}:agent.txt") if git(repo, "ls-tree", branch, "agent.txt") else ""


def test_done_by_hand_on_a_pr_subtask_goes_through_the_merge_queue(conn, repo, stub):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    with pytest.raises(store.Queued) as said:
        store.change_status(conn, sub, "done")
    assert "SITE-2 has changes that are not merged yet: they were put in the merge queue" in str(said.value)
    assert store.get_task(conn, sub)["status"] == "review"  # not Done before the work is in
    item = mergequeue.latest_item(conn, sub)
    assert item["status"] == "queued" and item["target"] == BRANCH
    merge_all(conn)
    assert mergequeue.latest_item(conn, sub)["status"] == "merged"
    assert store.get_task(conn, sub)["status"] == "done"
    assert in_branch(repo)  # the work is in the epic's branch
    assert git(repo, "show", "main:app.py") == "one" and not git(repo, "ls-tree", "main", "agent.txt")
    assert delivery.for_task(conn, epic)["label"] == "1 of 1 subtasks in"


def test_approve_and_a_board_drag_are_closing_by_hand_too(conn, repo, stub, client):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    first = run_sub(conn, epic, project, "Part one")
    second = run_sub(conn, epic, project, "Part two")
    with pytest.raises(store.Queued):
        store.submit_review(conn, first, "approve")
    assert mergequeue.active_item(conn, first) is not None and store.get_task(conn, first)["status"] == "review"
    # dragged on the board: the card stays in Review and the message says why
    response = client.post(f"/tasks/{second}/status", headers=hx(client),
                           data={"status": "done", "from_status": "review", "ctx": "list"})
    assert response.status_code == 422 and "put in the merge queue" in response.text
    # from the task page: the page reloads to show the merge queue
    third = run_sub(conn, epic, project, "Part three")
    response = client.post(f"/tasks/{third}/status", headers=hx(client), data={"status": "done", "ctx": "status"})
    assert response.headers.get("HX-Redirect") == f"/tasks/{third}"
    assert all(mergequeue.active_item(conn, t) is not None for t in (second, third))
    assert "put in the merge queue" in " ".join(
        r["body"] for r in conn.execute("SELECT body FROM comments WHERE task_id = ?", (third,)))


def test_a_stranded_epic_tells_the_truth_waits_and_is_repaired_by_accept(conn, repo, stub, client):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    first = run_sub(conn, epic, project, "Part one")
    nothing = run_sub(conn, epic, project, "Part two", prompt="nothing to change")
    later = store.create_task(conn, project, "Part three", "WRITE three", parent_id=epic, status="backlog",
                              depends_on=[first])
    # as the user's database has it: closed by hand before this fix, no merge queue item, branch still there
    conn.execute("UPDATE tasks SET status = 'done' WHERE id IN (?, ?)", (first, nothing))
    assert mergequeue.latest_item(conn, first) is None and not in_branch(repo)

    # the epic counts what is in, and names what is closed but not merged
    progress = plans.progress(conn, epic)
    assert [s["ref"] for s in progress["stranded"]] == ["SITE-2"] and progress["closed"] == 2
    shown = delivery.for_task(conn, epic)
    assert shown["label"] == "1 of 3 subtasks in"  # Part two changed nothing: it is in
    assert [s["ref"] for s in shown["stranded"]] == ["SITE-2"]
    page = client.get(f"/tasks/{epic}").text
    assert "SITE-2 is closed, not merged" in page and "1 closed, not merged" in page
    assert "1 of 3 closed" in page and f'href="/tasks/{first}"' in page

    # the dependent subtask does not start on a branch without that work
    store.set_status(conn, later, "todo")
    entry = next(e for e in taskqueue.plan(conn, 4)["entries"] if e["task_id"] == later)
    assert entry["reason"] == "deps" and entry["blocker"] == "SITE-2 (closed, not merged)"
    with pytest.raises(store.Invalid, match="needs Accept"):
        store.change_status(conn, later, "in_progress")
    assert taskqueue.claim(conn, 4) == []

    # the unit is not pushed while one is stranded, even with every subtask closed
    store.set_status(conn, later, "canceled")
    tick(conn)
    assert row_of(conn, epic)["state"] == "collecting" and stub.pulls == {}

    # the way back: the Done task shows its changes with Accept and Discard
    detail = views.task_detail(conn, first)
    assert detail["review"]["unmerged"] and not detail["review"]["changes"]["changes"].empty
    page = client.get(f"/tasks/{first}").text
    assert "Closed, but its changes were never merged" in page
    assert "Accept (merge)" in page and "Discard" in page and "Approve" not in page
    assert views.task_detail(conn, nothing)["review"] is None  # nothing to merge: nothing to offer
    response = client.post(f"/tasks/{first}/accept", headers=hx(client), data={})
    assert response.headers.get("HX-Redirect") == f"/tasks/{first}"
    assert delivery.for_task(conn, epic)["stranded"][0]["queued"]
    merge_all(conn)
    assert mergequeue.latest_item(conn, first)["status"] == "merged"
    assert store.get_task(conn, first)["status"] == "done"  # it stays Done
    assert in_branch(repo)
    assert plans.progress(conn, epic)["stranded"] == [] and views.task_detail(conn, first)["review"] is None
    assert delivery.for_task(conn, epic)["label"] == "3 of 3 subtasks in"
    assert store.open_dependencies(conn, later) == []
    tick(conn)
    tick(conn)
    assert len(stub.pulls) == 1 and row_of(conn, epic)["state"] == "open"
    assert "agent.txt" in git(repo, "ls-tree", "--name-only", BRANCH)


def test_accept_on_a_stranded_subtask_of_an_ended_epic_starts_its_branch_again(conn, repo, stub):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (sub,))
    # what the delivery worker did before this fix: every subtask closed, nothing in the branch, so it ended
    conn.execute("UPDATE pull_requests SET state = 'closed', finished_at = ? WHERE task_id = ?", (db.now(), epic))
    git(repo, "branch", "-D", BRANCH)
    runchanges.accept(conn, sub)
    merge_all(conn)
    assert mergequeue.latest_item(conn, sub)["status"] == "merged"
    assert in_branch(repo) and row_of(conn, epic)["state"] == "collecting"
    tick(conn)
    tick(conn)
    assert len(stub.pulls) == 1


def test_a_discarded_stranded_subtask_is_closed_for_good(conn, repo, stub):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (sub,))
    runchanges.discard(conn, sub)
    assert store.get_task(conn, sub)["status"] == "done"
    assert plans.progress(conn, epic)["stranded"] == [] and views.task_detail(conn, sub)["review"] is None


def test_a_local_task_with_unmerged_changes_is_not_closed_by_hand(conn, env, repo, client):  # noqa: F811
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task, _ = run_task(conn, project)
    assert store.get_task(conn, task)["status"] == "review"
    for close in (lambda: store.change_status(conn, task, "done"),
                  lambda: store.move_task(conn, task, "review", "done"),
                  lambda: store.submit_review(conn, task, "approve")):
        with pytest.raises(store.Invalid) as said:
            close()
        assert not isinstance(said.value, store.Queued)
        assert "SITE-1 has changes that are not merged yet, so it was not closed" in str(said.value)
        assert "Accept" in str(said.value) and "Discard" in str(said.value)
    assert store.get_task(conn, task)["status"] == "review" and mergequeue.latest_item(conn, task) is None
    response = client.post(f"/tasks/{task}/status", headers=hx(client), data={"status": "done", "ctx": "status"})
    assert response.status_code == 422 and "not merged yet" in response.text
    store.change_status(conn, task, "canceled")  # Canceled is the person's choice: never blocked
    assert store.get_task(conn, task)["status"] == "canceled"


def test_accepted_or_empty_work_still_closes_by_hand(conn, repo, stub):  # noqa: F811
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    empty, _ = run_task(conn, project, "Look only", "nothing to change")
    store.change_status(conn, empty, "done")
    assert store.get_task(conn, empty)["status"] == "done"
    queued, _ = run_task(conn, project, "Queued")
    mergequeue.enqueue(conn, queued)  # accepted: the queue has it, Done by hand is as before
    store.change_status(conn, queued, "done")
    assert store.get_task(conn, queued)["status"] == "done"
    # a task of a pull request project carried by its own pull request closes as before
    pr = pr_project(conn, repo, key="PRJ")
    own, _ = run_task(conn, pr, "Own pull request")
    assert row_of(conn, own) is not None
    store.change_status(conn, own, "done")
    assert store.get_task(conn, own)["status"] == "done" and views.task_detail(conn, own)["review"] is None


def test_work_that_reached_the_epics_branch_another_way_is_not_stranded(conn, repo, stub, client):  # noqa: F811
    """A later subtask was built on top of an earlier one's branch and merged:
    the earlier one's commits are in the epic's branch though no merge of its
    own run is recorded. It is in, not "closed, not merged"."""
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    first = run_sub(conn, epic, project, "Part one")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (first,))
    conn.commit()
    assert [s["ref"] for s in plans.progress(conn, epic)["stranded"]] == ["SITE-2"]
    run = runchanges.latest_run(conn, first)
    git(run["worktree"], "add", "-A")
    git(run["worktree"], "commit", "-q", "-m", "part one")
    runchanges._changed.clear()
    assert [s["ref"] for s in plans.progress(conn, epic)["stranded"]] == ["SITE-2"]  # committed, still not in
    git(repo, "branch", "-f", BRANCH, run["branch"])  # as the merge of a branch that contained it leaves it
    runchanges._changed.clear()
    assert plans.progress(conn, epic)["stranded"] == []
    assert views.task_detail(conn, first)["review"] is None
    assert "closed, not merged" not in client.get(f"/tasks/{epic}").text



def test_work_shipped_with_the_epics_merged_pull_request_is_not_stranded(conn, env, origin, repo, stub, client):  # noqa: F811
    """A subtask closed by hand whose commits reached the pull request through
    another branch; the pull request is squash merged on the host and the
    epic's branch deleted. Git can no longer show the work is in, but it has
    shipped: not stranded, and Accept never builds a second pull request."""
    from test_delivery import squash_merge

    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    first = run_sub(conn, epic, project, "Part one")
    later = store.create_task(conn, project, "Part two", "WRITE two", parent_id=epic, status="backlog",
                              depends_on=[first])
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (first,))
    run = runchanges.latest_run(conn, first)
    git(run["worktree"], "add", "-A")
    git(run["worktree"], "commit", "-q", "-m", "part one")
    git(repo, "branch", "-f", BRANCH, run["branch"])  # it reached the epic's branch through another one
    conn.execute("UPDATE tasks SET status = 'canceled' WHERE id = ?", (later,))
    tick(conn)
    tick(conn)
    assert len(stub.pulls) == 1 and row_of(conn, epic)["state"] == "open"
    squash_merge(env, origin, stub, row_of(conn, epic)["number"])
    tick(conn)
    assert row_of(conn, epic)["state"] == "merged" and git(repo, "branch", "--list", BRANCH) == ""
    runchanges._changed.clear()

    assert plans.progress(conn, epic)["stranded"] == []
    assert delivery.counts(conn, epic) == (2, 2)
    assert views.task_detail(conn, first)["review"] is None
    assert "closed, not merged" not in client.get(f"/tasks/{epic}").text
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (later,))
    assert store.open_dependencies(conn, later) == []
    # Accept (an old page, the CLI) does not reopen the epic: the merge queue refuses with a plain reason
    runchanges.accept(conn, first)
    merge_all(conn)
    item = mergequeue.latest_item(conn, first)
    assert item["status"] == "failed" and "was merged already" in item["reason"]
    assert row_of(conn, epic)["state"] == "merged" and git(repo, "branch", "--list", BRANCH) == ""
    tick(conn)
    assert len(stub.pulls) == 1


def test_an_agent_that_closes_its_own_subtask_lands_its_work_in_the_epic(conn, repo, stub):  # noqa: F811
    """An agent that may close tasks without review, auto-merge off (no check
    command): a subtask of a pull request epic goes to the merge queue and
    closes once its work is in the epic's branch, instead of Done with the
    work left on its run's branch."""
    project = pr_project(conn, repo)
    assert not mergequeue.auto_merge_on(store.get_project(conn, project))
    closer = store.create_agent(conn, "Closer", skip_review=True)
    epic = make_epic(conn, project)
    sub = store.create_task(conn, project, "Part one", "WRITE it", parent_id=epic, status="backlog", agent_id=closer)
    store.set_status(conn, sub, "in_progress")
    assert runner.execute(db.queue_run(conn, sub, "manual"), threading.Event(), runner.Registry()) == "ok"
    assert store.get_task(conn, sub)["status"] == "review"  # not Done before the work is in
    item = mergequeue.active_item(conn, sub)
    assert item is not None and item["target"] == BRANCH
    merge_all(conn)
    assert mergequeue.latest_item(conn, sub)["status"] == "merged"
    assert store.get_task(conn, sub)["status"] == "done" and in_branch(repo)
    assert plans.progress(conn, epic)["stranded"] == []
    # a task that is not such a subtask closes as before, with nothing queued
    alone = store.create_task(conn, project, "Alone", "WRITE alone", agent_id=closer)
    store.set_status(conn, alone, "in_progress")
    assert runner.execute(db.queue_run(conn, alone, "manual"), threading.Event(), runner.Registry()) == "ok"
    assert store.get_task(conn, alone)["status"] == "done" and mergequeue.latest_item(conn, alone) is None


def test_an_agent_reviewers_approve_lands_the_subtask_once_its_run_ends(conn, repo, stub):  # noqa: F811
    from vibetrack import mcp_server

    project = pr_project(conn, repo)
    reviewer = store.create_agent(conn, "Reviewer")
    actor = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (reviewer,)).fetchone()[0]
    store.set_project_reviewer(conn, project, actor)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    review = conn.execute("SELECT * FROM runs WHERE task_id = ? AND trigger = 'review'", (sub,)).fetchone()
    session = "aaaaaaaa-1111-4222-8333-444455556666"
    conn.execute("UPDATE runs SET status = 'running', started_at = ?, session_id = ? WHERE id = ?",
                 (db.now(), session, review["id"]))
    said = mcp_server.review_task(conn, "SITE-2", "approve", "Looks right", session)
    assert said["status"] == "review" and "merge queue" in said["note"]
    item = mergequeue.active_item(conn, sub)
    assert item is not None and item["target"] == BRANCH
    assert conn.execute("SELECT verdict FROM reviews WHERE task_id = ?", (sub,)).fetchone()[0] == "approve"
    # the review run still holds the task: the queue waits for it to end
    assert mergequeue.process_next(conn, threading.Event()) is None
    runner.finish(conn, conn.execute("SELECT * FROM runs WHERE id = ?", (review["id"],)).fetchone(),
                  store.get_task(conn, sub), "ok", summary="reviewed", outcome="done")
    assert store.get_task(conn, sub)["status"] == "review"
    merge_all(conn)
    assert mergequeue.latest_item(conn, sub)["status"] == "merged"
    assert store.get_task(conn, sub)["status"] == "done" and in_branch(repo)


def test_a_persons_approve_with_a_note_keeps_the_note_when_the_work_is_queued(conn, repo, stub, client):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    other = run_sub(conn, epic, project, "Part two")
    with pytest.raises(store.Queued):
        store.submit_review(conn, sub, "approve", "Nice, keep the old name in the docs")
    assert store.get_task(conn, sub)["status"] == "review" and mergequeue.active_item(conn, sub) is not None
    (row,) = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (sub,)).fetchall()
    assert row["verdict"] == "approve"
    notes = conn.execute("SELECT body, author FROM comments WHERE task_id = ?", (sub,)).fetchall()
    assert any(n["body"] == "Nice, keep the old name in the docs" and n["author"] != "VibeTrack" for n in notes)
    # from the task page, the same
    response = client.post(f"/tasks/{other}/comments", headers=hx(client),
                           data={"send": "approve", "body": "Second note"})
    assert response.status_code == 200 and mergequeue.active_item(conn, other) is not None
    assert "Second note" in [r["body"] for r in conn.execute("SELECT body FROM comments WHERE task_id = ?", (other,))]
    merge_all(conn)
    assert store.get_task(conn, sub)["status"] == "done"


def test_an_approved_subtask_says_it_is_merging_and_a_second_approve_changes_nothing(conn, repo, stub, client):  # noqa: F811
    project = pr_project(conn, repo)
    epic = make_epic(conn, project)
    sub = run_sub(conn, epic, project, "Part one")
    before = client.get(f"/tasks/{sub}").text
    assert 'value="approve"' in before and "Approved: merging" not in before
    with pytest.raises(store.Queued):
        store.submit_review(conn, sub, "approve")
    page = client.get(f"/tasks/{sub}").text
    # the page no longer offers Approve: it says the work is being merged
    assert "Approved: merging" in page and "nothing more to press" in page
    assert 'value="approve"' not in page and "Approved: its changes are being merged" in page
    # a second press (an old page) records nothing and closes nothing
    with pytest.raises(store.Queued) as said:
        store.submit_review(conn, sub, "approve")
    assert "in the merge queue already" in str(said.value)
    assert conn.execute("SELECT COUNT(*) FROM reviews WHERE task_id = ?", (sub,)).fetchone()[0] == 1
    assert store.get_task(conn, sub)["status"] == "review"
    merge_all(conn)
    assert store.get_task(conn, sub)["status"] == "done"


def test_checking_out_the_runs_own_branch_does_not_make_its_work_landed(conn, env, repo, stub):  # noqa: F811
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task, _ = run_task(conn, project)
    run = runchanges.latest_run(conn, task)
    git(run["worktree"], "add", "-A")
    git(run["worktree"], "commit", "-q", "-m", "the work")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task,))
    git(repo, "checkout", "-q", "--ignore-other-worktrees", run["branch"])
    assert not runchanges.landed_by_another_way(conn, run)
    assert list(runchanges.stranded(conn, [task])) == [task]
