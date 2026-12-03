"""Hand over: a task whose agent may not change files (a read-only reviewer)
goes, with the reply, to an agent that may, in one step from the composer."""

import pytest

from conftest import logged_in, plain_project
from vibetrack import access, actors, agents, db, store
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
READ_ONLY = "Bash(git diff *) Bash(git log *) Bash(git show *) Bash(git status)"
LABEL = "Hand over and continue"


@pytest.fixture
def conn(tmp_path):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def team(conn, tmp_path):
    """A project, a read-only Reviewer and three agents that may change files in different ways."""
    repo = tmp_path / "repo"
    repo.mkdir()
    project = plain_project(conn, "Shop", "SHOP", [str(repo)])
    return {
        "project": project,
        "reviewer": store.create_agent(conn, "Reviewer", permission_mode="default", allowed_tools=READ_ONLY),
        "backend": store.create_agent(conn, "Backend", permission_mode="auto"),
        "docs": store.create_agent(conn, "Docs", permission_mode="acceptEdits"),
        "locked_editor": store.create_agent(conn, "Locked editor", permission_mode="default",
                                            allowed_tools="Edit Write NotebookEdit Bash(git *)"),
    }


@pytest.fixture
def client(conn):
    return logged_in(create_app(7878), BASE)


def task_of(conn, team, agent="reviewer", status="blocked", **fields) -> int:
    task_id = store.create_task(conn, team["project"], "Review the change", "Review it",
                                agent_id=team[agent], **fields)
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    return task_id


def actor_of(conn, agent_id) -> int:
    return actors.of_agent(conn, agent_id)


def finished_run(conn, task_id, agent_id, at, trigger="manual") -> None:
    run_id = db.queue_run(conn, task_id, trigger, agent_id=agent_id)
    conn.execute("UPDATE runs SET status = 'ok', started_at = ?, finished_at = ? WHERE id = ?", (at, at, run_id))


# ------------------------------------------------- who may change files


def test_the_rule_follows_the_mode_and_the_file_tools_on_the_allow_list():
    assert access.can_change_files("auto", None)
    assert access.can_change_files("acceptEdits", None)
    assert access.can_change_files(None, None)  # no mode stored: Auto, the default
    assert not access.can_change_files("default", READ_ONLY)
    assert not access.can_change_files("default", None)
    assert access.can_change_files("default", "Bash(git *) Write")
    assert access.can_change_files("default", "Edit(docs/**)")
    assert not access.can_change_files("default", "EditorTool Bash(echo Edit)")
    assert not access.can_change_files("bypassPermissions", None)  # not a mode we store: runs Locked


def test_the_tasks_own_locked_access_counts_too(conn, team):
    task_id = task_of(conn, team, agent="backend", permission_mode="default")
    task = store.get_task(conn, task_id)
    assert not agents.can_change_files(conn, task)
    assert agents.can_change_files(conn, task, team["locked_editor"])  # its Edit files sticker still applies


# ---------------------------------------------------------- the offer


def test_a_blocked_task_of_a_read_only_agent_offers_the_agents_that_may_edit(conn, team, client):
    task_id = task_of(conn, team)
    offer = store.handover(conn, store.get_task(conn, task_id))
    assert offer["from"]["id"] == team["reviewer"]
    names = [a["name"] for a in offer["to"]]
    assert set(names) >= {"Backend", "Docs", "Locked editor"} and "Reviewer" not in names
    page = client.get(f"/tasks/{task_id}").text
    assert "Reviewer cannot change files. Hand the fixes to an agent that can:" in page
    assert LABEL in page and 'name="handover_to"' in page


def test_review_status_offers_it_too(conn, team, client):
    task_id = task_of(conn, team, status="review")
    assert LABEL in client.get(f"/tasks/{task_id}").text


def test_an_agent_that_may_edit_gets_no_offer(conn, team, client):
    task_id = task_of(conn, team, agent="backend")
    assert store.handover(conn, store.get_task(conn, task_id)) is None
    assert LABEL not in client.get(f"/tasks/{task_id}").text


def test_no_offer_in_other_statuses_while_a_run_goes_or_without_an_agent_that_may_edit(conn, team, client):
    todo = task_of(conn, team, status="todo")
    assert store.handover(conn, store.get_task(conn, todo)) is None
    busy = task_of(conn, team)
    db.queue_run(conn, busy, "manual", agent_id=team["reviewer"])
    assert store.handover(conn, store.get_task(conn, busy)) is None
    assert LABEL not in client.get(f"/tasks/{busy}").text
    locked = task_of(conn, team, permission_mode="default")
    for agent in ("backend", "docs", "locked_editor"):
        store.update_agent(conn, team[agent], permission_mode="default", allowed_tools=READ_ONLY)
    assert store.handover(conn, store.get_task(conn, locked)) is None


def test_no_offer_on_recurring_tasks_epics_or_a_persons_task(conn, team, client):
    recurring = store.create_task(conn, team["project"], "Nightly review", "Review", schedule="daily 03:00",
                                  agent_id=team["reviewer"])
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (recurring,))  # as if it waited
    assert store.handover(conn, store.get_task(conn, recurring)) is None
    assert LABEL not in client.get(f"/tasks/{recurring}").text
    epic = task_of(conn, team)
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (epic,))
    assert store.handover(conn, store.get_task(conn, epic)) is None
    assert LABEL not in client.get(f"/tasks/{epic}").text
    person = store.create_person(conn, "Ann")
    persons = task_of(conn, team)
    store.set_task_assignee(conn, persons, person)
    assert store.handover(conn, store.get_task(conn, persons)) is None
    assert LABEL not in client.get(f"/tasks/{persons}").text


# ------------------------------------------------------- the default pick


def test_the_pick_is_the_project_agent_when_it_may_edit_else_the_first(conn, team):
    task_id = task_of(conn, team)
    store.set_project_agent(conn, team["project"], team["docs"])
    assert store.handover(conn, store.get_task(conn, task_id))["pick"]["name"] == "Docs"
    store.set_project_agent(conn, team["project"], team["reviewer"])
    offer = store.handover(conn, store.get_task(conn, task_id))
    assert offer["pick"]["id"] == offer["to"][0]["id"]


def test_on_a_subtask_the_pick_is_who_last_worked_on_the_epic(conn, team, client):
    store.set_project_agent(conn, team["project"], team["docs"])
    epic = store.create_task(conn, team["project"], "Epic", "Build it")
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (epic,))
    built = store.create_task(conn, team["project"], "Build", "Build", parent_id=epic, agent_id=team["backend"])
    other = store.create_task(conn, team["project"], "Docs", "Write", parent_id=epic, agent_id=team["docs"])
    review = task_of(conn, team, parent_id=epic)
    finished_run(conn, other, team["docs"], 100)
    finished_run(conn, built, team["backend"], 200)
    finished_run(conn, built, team["reviewer"], 300)  # a read-only agent is never the pick
    finished_run(conn, review, team["locked_editor"], 400)  # the task's own runs are not the epic's work
    finished_run(conn, built, team["locked_editor"], 500, trigger="review")  # nor are reviews
    assert store.handover(conn, store.get_task(conn, review))["pick"]["name"] == "Backend"
    page = client.get(f"/tasks/{review}").text
    assert f'<option value="{actor_of(conn, team["backend"])}" selected>Backend</option>' in page


# ---------------------------------------------------------------- the act


def test_hand_over_reassigns_queues_the_run_and_stores_the_reply(conn, team, client):
    task_id = task_of(conn, team)
    answer = client.post(f"/tasks/{task_id}/comments", follow_redirects=False, data={
        "_token": client.app.state.token, "send": "handover", "body": "Fix it all",
        "handover_to": str(actor_of(conn, team["backend"]))})
    assert answer.status_code == 303
    task = store.get_task(conn, task_id)
    assert task["agent_id"] == team["backend"] and task["status"] == "in_progress"
    run = conn.execute("SELECT * FROM runs WHERE task_id = ?", (task_id,)).fetchone()
    assert run["agent_id"] == team["backend"] and run["message"] == "Fix it all" and run["status"] == "queued"
    comments = conn.execute("SELECT author, body, sent_run_id FROM comments WHERE task_id = ? ORDER BY id",
                            (task_id,)).fetchall()
    assert comments[-2]["body"] == "Handed over from Reviewer to Backend: Reviewer may not change files."
    assert comments[-1]["body"] == "Fix it all" and comments[-1]["sent_run_id"] == run["id"]
    page = client.get(f"/tasks/{task_id}").text
    assert "Handed over from Reviewer to Backend" in page and LABEL not in page


def test_an_empty_text_sends_the_default_request(conn, team):
    task_id = task_of(conn, team, status="review")
    run_id = store.hand_over(conn, task_id, actor_of(conn, team["docs"]), "  ")
    run = conn.execute("SELECT message, agent_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert run["message"] == store.HANDOVER_MESSAGE and run["agent_id"] == team["docs"]
    assert store.get_task(conn, task_id)["agent_id"] == team["docs"]


@pytest.mark.parametrize("who", ["reviewer", "read_only", "person", "unknown", "empty"])
def test_a_wrong_choice_is_refused_and_changes_nothing(conn, team, client, who):
    task_id = task_of(conn, team)
    picked = {
        "reviewer": lambda: actor_of(conn, team["reviewer"]),
        "read_only": lambda: actor_of(conn, store.create_agent(conn, "Auditor", permission_mode="default",
                                                               allowed_tools=READ_ONLY)),
        "person": lambda: store.create_person(conn, "Ann"),
        "unknown": lambda: 99999,
        "empty": lambda: "",
    }[who]()
    with pytest.raises(store.Invalid) as refused:
        store.hand_over(conn, task_id, picked, "Fix it")
    message = str(refused.value)
    if who == "person":
        assert "Ann is a person" in message
    elif who in ("reviewer", "read_only"):
        assert "may not change files in this task either" in message
    answer = client.post(f"/tasks/{task_id}/comments", follow_redirects=False, data={
        "_token": client.app.state.token, "send": "handover", "body": "Fix it", "handover_to": str(picked)})
    assert answer.status_code == 422
    task = store.get_task(conn, task_id)
    assert task["agent_id"] == team["reviewer"] and task["status"] == "blocked"
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ?", (task_id,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == 0


def test_a_task_that_offers_nothing_cannot_be_handed_over(conn, team):
    task_id = task_of(conn, team, agent="backend")
    with pytest.raises(store.Invalid, match="cannot be handed over now"):
        store.hand_over(conn, task_id, actor_of(conn, team["docs"]), "Fix it")
    assert store.get_task(conn, task_id)["agent_id"] == team["backend"]
