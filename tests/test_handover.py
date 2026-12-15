"""Hand over: a task whose agent may not change files (a read-only reviewer)
goes, with the reply, to an agent that may, in one step from the composer."""

import os
import re
from pathlib import Path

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


def keep_session(root: Path, session: str) -> None:
    """The session file Claude Code leaves for a folder (see agents.session_exists)."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root.resolve()))
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text("{}\n")


def test_the_new_agent_starts_fresh_instead_of_continuing_the_reviewers_session(conn, team, tmp_path):
    """Continuing the reviewer's session, the new agent read the reviewer's
    "I may not change files" as its own and changed nothing (INFLUE-48)."""
    task_id = task_of(conn, team, status="review")
    finished_run(conn, task_id, team["reviewer"], 100)
    conn.execute("UPDATE runs SET session_id = '11111111-1111-4111-8111-111111111111', summary = 'Fix the dash' WHERE task_id = ?",
                 (task_id,))
    keep_session(tmp_path / "repo", "11111111-1111-4111-8111-111111111111")
    task = store.get_task(conn, task_id)
    assert store.resumable_session(conn, task) == "11111111-1111-4111-8111-111111111111"  # the session itself can be continued
    run_id = store.hand_over(conn, task_id, actor_of(conn, team["backend"]), "")
    run = conn.execute("SELECT resume_session, agent_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert run["resume_session"] is None and run["agent_id"] == team["backend"]
    assert "you may, and its limits are not yours" in store.HANDOVER_MESSAGE


def test_a_reply_to_the_same_agent_still_continues_its_session(conn, team, tmp_path):
    task_id = task_of(conn, team, agent="backend", status="review")
    finished_run(conn, task_id, team["backend"], 100)
    conn.execute("UPDATE runs SET session_id = '22222222-2222-4222-8222-222222222222' WHERE task_id = ?", (task_id,))
    keep_session(tmp_path / "repo", "22222222-2222-4222-8222-222222222222")
    run_id = store.send_to_agent(conn, task_id, "One more thing")
    run = conn.execute("SELECT resume_session FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert run["resume_session"] == "22222222-2222-4222-8222-222222222222"


# ------------------------------------------- one press in Blocked; an agent limited to some folders


def test_blocked_offers_one_press_answers(conn, team, client):
    task_id = task_of(conn, team, agent="backend")  # may change files: no hand-over, only the two answers
    page = client.get(f"/tasks/{task_id}").text
    assert "Yes, go ahead" in page and "Close as it is" in page and "Give it to" not in page
    token = client.app.state.token
    done = client.post(f"/tasks/{task_id}/comments", data={"_token": token, "send": "go"}, follow_redirects=False)
    assert done.status_code == 303
    assert store.get_task(conn, task_id)["status"] == "in_progress" and store.has_active_run(conn, task_id)
    sent = conn.execute("SELECT body FROM comments WHERE task_id = ? AND sent_run_id IS NOT NULL", (task_id,)).fetchone()
    assert sent["body"] == store.GO_AHEAD
    # the run is going: the answers are gone until it ends
    assert 'value="go"' not in client.get(f"/tasks/{task_id}").text
    other = task_of(conn, team, agent="backend")
    client.post(f"/tasks/{other}/status", data={"_token": token, "status": "done"}, follow_redirects=False)
    assert store.get_task(conn, other)["status"] == "done"


def test_an_agent_limited_to_some_folders_hands_the_rest_over_in_one_press(conn, team, client):
    """An SEO agent that may write only its reports ends Blocked with a plan
    for a developer: the task goes to an agent that may change the code."""
    assert access.files_narrowed("default", "Edit(marketing/**) WebSearch")
    assert not access.files_narrowed("default", "Edit Write") and not access.files_narrowed("default", "Read")
    assert not access.files_narrowed("auto", "Edit(marketing/**)")
    team["seo"] = store.create_agent(conn, "SEO", permission_mode="default", allowed_tools="Edit(marketing/**) WebSearch")
    team["notes"] = store.create_agent(conn, "Notes", permission_mode="default", allowed_tools="Edit(notes/**)")
    task_id = task_of(conn, team, agent="seo")
    offer = store.handover(conn, store.get_task(conn, task_id))
    names = [a["name"] for a in offer["to"]]
    assert offer["narrow"] and "Backend" in names and "Notes" not in names and "Reviewer" not in names
    page = client.get(f"/tasks/{task_id}").text
    assert f"Give it to {offer['pick']['name']} to do" in page
    assert "SEO can change only some of the files. Hand the fixes to an agent that can:" in page
    client.post(f"/tasks/{task_id}/comments", follow_redirects=False,
                data={"_token": client.app.state.token, "send": "handover", "handover_to": offer["pick"]["actor_id"]})
    task = store.get_task(conn, task_id)
    assert task["status"] == "in_progress" and agents.for_task(conn, task)["id"] == offer["pick"]["id"]
    notes = [r["body"] for r in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task_id,))]
    assert f"Handed over from SEO to {offer['pick']['name']}: SEO may change only some of the files." in notes


def test_a_task_is_continued_in_a_new_one_that_inherits_it(conn, team, client):
    project_id = team["project"]
    first = store.create_task(conn, project_id, "Script of the sketch", "Write the script.\nNine lines.")
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (first,))
        conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, summary) VALUES (?, 'ok', 'manual', 1, ?)",
                     (first, "The script is in `scenario.md`."))
    motion = store.create_agent(conn, "Motion Designer", role="Motion designer")
    new = store.continue_task(conn, first, "Assemble the video from the script\nUse the frames.", motion)
    task = store.get_task(conn, new)
    assert (task["title"], task["status"], task["project_id"]) == ("Assemble the video from the script", "todo", project_id)
    assert [row["id"] for row in store.dependencies(conn, new)] == [first]
    assert task["parent_id"] is None  # and a subtask's next step stays in its epic
    step = store.create_task(conn, project_id, "Review", "Look.", parent_id=first)
    assert store.get_task(conn, store.continue_task(conn, step, "Fix it", motion))["parent_id"] == first
    assert agents.for_task(conn, task)["name"] == "Motion Designer"
    note = store.inherited_note(conn, task)
    assert "SHOP-1: Script of the sketch (done)" in note and "Nine lines." in note and "`scenario.md`" in note
    assert store.inherited_note(conn, store.get_task(conn, first)) is None
    with pytest.raises(store.Invalid, match="next step"):
        store.continue_task(conn, first, "  ", motion)
    with pytest.raises(store.Invalid, match="your agents"):
        store.continue_task(conn, first, "x", 9999)
    # the page of a finished task offers it, and the form makes the task
    page = client.get(f"/tasks/{first}").text
    assert "Continue in a new task" in page and "Motion Designer" in page and "It starts right away." in page
    assert "Continue in a new task" not in client.get(f"/tasks/{new}").text
    sent = client.post(f"/tasks/{first}/continue", follow_redirects=False, data={
        "_token": client.app.state.token, "agent_id": str(motion), "body": "Cut a teaser"})
    assert sent.status_code == 303 and store.get_task(conn, int(sent.headers["location"].rsplit("/", 1)[1]))["title"] == "Cut a teaser"
