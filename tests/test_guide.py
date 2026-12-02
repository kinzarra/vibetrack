"""The project guide: the owner describes the project, Claude drafts one
document from the notes and the folders, the owner approves it, and every
run of the project gets it."""

import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import logged_in, plain_project

from vibetrack import db, guide, mcp_server, runner, store
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
DOC = "# Shop: project guide\n\n## Rules for agents\n- Never touch `legacy/`."


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    monkeypatch.delenv(mcp_server.SESSION_ENV, raising=False)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(tmp_path / "argv.json"))
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def project(conn, home):
    for name in ("api", "web"):
        (home / name).mkdir()
    return plain_project(conn, "Shop", "SHOP", [str(home / "api"), str(home / "web")], ["backend", "frontend"])


@pytest.fixture
def client(home):
    app = create_app(PORT)
    web = logged_in(app, BASE)
    web.token = app.state.token
    return web


def opt(argv: list[str], name: str) -> str | None:
    for index, value in enumerate(argv):
        if value == name:
            return argv[index + 1]
        if value.startswith(name + "="):
            return value.split("=", 1)[1]
    return None


def rows(conn, project) -> list[tuple]:
    return [(r["status"], r["source"]) for r in conn.execute(
        "SELECT status, source FROM project_guides WHERE project_id = ? ORDER BY id", (project,))]


def written(conn, project, request=None) -> int:
    guide_id = guide.start(conn, project, request)
    guide.wait(guide_id)
    return guide_id


def htmx(client) -> dict:
    return {"HX-Request": "true", "X-VT-Token": client.token}


# --------------------------------------------------------- the owner's notes


def test_a_project_is_created_with_its_description_and_a_note_per_folder(conn, home):
    for name in ("a", "b"):
        (home / name).mkdir()
    project = store.create_project(conn, "Shop", "SHOP", [str(home / "a"), str(home / "b")], ["backend", ""],
                                   brief="  A shop.\r\nGoal: ship.  ", notes=["the  API\n(FastAPI)", ""])
    assert store.get_project(conn, project)["brief"] == "A shop.\nGoal: ship."
    assert [r["note"] for r in guide.repo_rows(conn, project)] == ["the API (FastAPI)", None]


def test_the_notes_have_limits(conn, project):
    with pytest.raises(store.Invalid) as error:
        store.set_project_brief(conn, project, "x" * (store.BRIEF_MAX + 1))
    assert error.value.field == "brief"
    repo = guide.repo_rows(conn, project)[0]["id"]
    with pytest.raises(store.Invalid) as error:
        store.set_repo_note(conn, repo, "x" * (store.NOTE_MAX + 1))
    assert error.value.field == "note"
    store.set_project_brief(conn, project, "")
    assert store.get_project(conn, project)["brief"] is None


def test_runs_get_the_owners_notes_until_there_is_a_guide(conn, project, home):
    assert guide.prompt_note(conn, project) is None
    store.set_project_brief(conn, project, "A shop for farmers.")
    store.set_repo_note(conn, guide.repo_rows(conn, project)[1]["id"], "the public site")
    note = guide.prompt_note(conn, project)
    assert "A shop for farmers." in note and "(frontend): the public site" in note and "no project guide yet" in note
    guide.save(conn, project, DOC)
    note = guide.prompt_note(conn, project)
    assert DOC in note and "A shop for farmers." not in note and "<project_guide>" in note


def test_a_run_has_the_guide_in_its_system_prompt(conn, project, home):
    guide.save(conn, project, DOC)
    task = store.create_task(conn, project, "t", "hello")
    assert runner.execute(store.run_now(conn, task), threading.Event(), runner.Registry()) == "ok"
    system = opt(json.loads((home / "argv.json").read_text()), "--append-system-prompt")
    assert system.startswith(runner.SYSTEM_NOTE) and "Never touch `legacy/`." in system
    assert "This project has several repositories" in system  # next to what was there before


def test_a_session_that_reads_a_task_gets_the_guide(conn, project):
    task = store.create_task(conn, project, "t", "hello")
    assert "guide" not in mcp_server.get_task(conn, "SHOP-1")["project"]
    store.set_project_brief(conn, project, "A shop.")
    assert mcp_server.get_task(conn, "SHOP-1")["project"]["notes"] == "A shop."
    guide.save(conn, project, DOC)
    out = mcp_server.get_task(conn, "SHOP-1")["project"]
    assert out["guide"] == DOC and "notes" not in out and task


# ----------------------------------------------------------- Claude drafts


def test_claude_drafts_read_only_and_nothing_is_used_until_approved(conn, project, home):
    store.set_project_brief(conn, project, "A shop for farmers.")
    written(conn, project)
    argv = json.loads((home / "argv.json").read_text())
    assert opt(argv, "--permission-mode") == "dontAsk" and opt(argv, "--allowed-tools") == guide.TOOLS
    assert opt(argv, "--add-dir") == str(home / "web")  # it starts in the first folder and may read the others
    assert '"deny"' in opt(argv, "--settings")
    draft = guide.pending(conn, project)
    # the fake claude answers with the prompt it got
    assert draft["status"] == "draft" and draft["source"] == "claude" and draft["cost_usd"] == 0.01
    assert "<owner_notes>\nA shop for farmers.\n</owner_notes>" in draft["body"]
    assert f'"{home / "api"}": role "backend"' in draft["body"]
    assert guide.active(conn, project) is None
    assert "A shop for farmers." in guide.prompt_note(conn, project) and "<project_guide>" not in guide.prompt_note(conn, project)

    guide.approve(conn, project)
    assert rows(conn, project) == [("active", "claude")]
    assert "<project_guide>" in guide.prompt_note(conn, project)


def test_a_new_draft_starts_from_the_guide_and_the_owners_request(conn, project):
    guide.save(conn, project, DOC)
    written(conn, project, "Add the mobile app.")
    draft = guide.pending(conn, project)
    assert "<current_guide>\n" + DOC in draft["body"] and "<owner_request>\nAdd the mobile app." in draft["body"]
    assert guide.active(conn, project)["body"] == DOC  # agents keep the guide in use meanwhile
    # asked again: the new draft replaces the one that waited
    written(conn, project, "Shorter.")
    assert rows(conn, project) == [("active", "person"), ("discarded", "claude"), ("draft", "claude")]
    guide.approve(conn, project)
    assert rows(conn, project) == [("superseded", "person"), ("discarded", "claude"), ("active", "claude")]


def test_one_draft_at_a_time_and_a_stop(conn, project, home, monkeypatch):
    gate = home / "gate"
    monkeypatch.setenv("FAKE_CLAUDE_GATE", str(gate))
    store.set_project_brief(conn, project, "GATE")
    guide_id = guide.start(conn, project)
    with pytest.raises(store.Invalid, match="already writing"):
        guide.start(conn, project)
    with pytest.raises(store.Invalid, match="is writing"):
        guide.save(conn, project, DOC)
    deadline = time.monotonic() + 10
    while guide.pending(conn, project)["pid"] is None and time.monotonic() < deadline:
        time.sleep(0.05)
    guide.stop(conn, project)
    guide.wait(guide_id)
    row = guide.latest(conn, project)
    assert row["status"] == "failed" and row["error"] == guide.STOPPED
    assert guide.view(conn, store.get_project(conn, project))["failed"] is None  # a stop is not a failure to show
    written(conn, project) if gate.write_text("go") else None
    assert guide.pending(conn, project)["status"] == "draft"


def test_a_failed_draft_says_why_and_the_guide_in_use_stays(conn, project):
    guide.save(conn, project, DOC)
    store.set_project_brief(conn, project, "FAIL")
    written(conn, project)
    view = guide.view(conn, store.get_project(conn, project))
    assert view["state"] == "active" and "boom" in view["failed"]["error"]
    assert guide.active(conn, project)["body"] == DOC


def test_a_draft_whose_process_is_gone_does_not_block_the_project(conn, project):
    conn.execute("INSERT INTO project_guides (project_id, status, source, pid, created_at) "
                 "VALUES (?, 'writing', 'claude', 999999, ?)", (project, db.now() - 600))
    view = guide.view(conn, store.get_project(conn, project))
    assert view["state"] == "none" and view["failed"]["error"] == guide.LOST
    written(conn, project)


@pytest.mark.parametrize("answer, body", [
    ("Here is the guide.\n\n# Shop\n\ntext", "# Shop\n\ntext"),
    ("```markdown\n# Shop\n\ntext\n```", "# Shop\n\ntext"),
    ("no title at all", "no title at all"),
])
def test_the_document_is_taken_out_of_the_answer(answer, body):
    assert guide.extract(answer) == body


def test_an_empty_answer_and_a_long_one():
    with pytest.raises(ValueError):
        guide.extract("  ")
    long = "# T\n\n" + "\n\n".join("word " * 200 for _ in range(60))
    assert len(guide.extract(long)) <= guide.GUIDE_MAX


# --------------------------------------------------------- the owner decides


def test_the_owner_writes_edits_and_removes_the_guide(conn, project):
    with pytest.raises(store.Invalid, match="empty"):
        guide.save(conn, project, "  ")
    with pytest.raises(store.Invalid, match="longer"):
        guide.save(conn, project, "x" * (guide.GUIDE_MAX + 1))
    guide.save(conn, project, DOC)
    guide.save(conn, project, DOC + "\n- Ask first.")
    assert rows(conn, project) == [("superseded", "person"), ("active", "person")]
    guide.remove(conn, project)
    assert guide.active(conn, project) is None and guide.prompt_note(conn, project) is None
    with pytest.raises(store.Invalid):
        guide.remove(conn, project)
    with pytest.raises(store.Invalid):
        guide.approve(conn, project)


def test_editing_a_draft_makes_the_edited_text_the_guide(conn, project):
    written(conn, project)
    guide.save(conn, project, DOC)
    assert rows(conn, project) == [("discarded", "claude"), ("active", "person")]
    written(conn, project)
    guide.discard(conn, project)
    assert guide.pending(conn, project) is None and guide.active(conn, project)["body"] == DOC


def test_old_versions_are_pruned_and_go_with_the_project(conn, project):
    for n in range(guide.KEPT + 5):
        guide.save(conn, project, f"# v{n}")
    assert conn.execute("SELECT count(*) FROM project_guides").fetchone()[0] == guide.KEPT
    assert guide.active(conn, project)["body"] == f"# v{guide.KEPT + 4}"
    store.delete_project(conn, project)
    assert conn.execute("SELECT count(*) FROM project_guides").fetchone()[0] == 0


# ------------------------------------------------------------------ the pages


def test_the_new_project_form_takes_the_description_and_starts_the_guide(conn, home, client):
    for name in ("a", "b"):
        (home / name).mkdir()
    page = client.get("/projects/new").text
    assert 'name="brief"' in page and 'name="write_guide" value="1" checked' in page and 'name="note"' in page
    sent = client.post("/projects", data={
        "_token": client.token, "name": "Shop", "key": "SHOP", "repo": [str(home / "a"), str(home / "b")],
        "label": ["backend", ""], "note": ["the API", ""], "brief": "A shop.", "write_guide": "1",
    }, follow_redirects=False)
    project = conn.execute("SELECT * FROM projects WHERE key = 'SHOP'").fetchone()
    assert sent.status_code == 303 and sent.headers["location"] == f"/projects/{project['id']}/edit#project-edit-guide"
    assert project["brief"] == "A shop." and guide.repo_rows(conn, project["id"])[0]["note"] == "the API"
    guide.wait(guide.latest(conn, project["id"])["id"])
    assert guide.pending(conn, project["id"])["status"] == "draft"


def test_without_the_option_the_project_is_made_as_before(conn, home, client):
    (home / "a").mkdir()
    sent = client.post("/projects", data={"_token": client.token, "name": "Shop", "key": "SHOP",
                                          "repo": [str(home / "a")]}, follow_redirects=False)
    assert sent.status_code == 303 and sent.headers["location"] == "/projects"
    assert conn.execute("SELECT count(*) FROM project_guides").fetchone()[0] == 0


def test_a_bad_form_keeps_what_was_typed(conn, home, client):
    (home / "a").mkdir()
    sent = client.post("/projects", data={"_token": client.token, "name": "", "key": "SHOP", "repo": [str(home / "a")],
                                          "label": ["backend"], "note": ["the API"], "brief": "A shop."})
    assert sent.status_code == 422 and ">A shop.</textarea>" in sent.text and 'name="note" value="the API"' in sent.text
    assert 'name="write_guide" value="1" checked' not in sent.text


def test_the_project_page_walks_the_guide_from_notes_to_in_use(conn, project, client):
    edit = f"/projects/{project}/edit"
    page = client.get(edit).text
    assert 'id="project-edit-brief"' in page and "Not written yet" in page and "Write it with Claude" in page

    saved = client.post(f"/projects/{project}/brief", data={"brief": "A shop.", "next": edit}, headers=htmx(client))
    assert saved.status_code == 200 and "Description saved." in saved.text and ">A shop.</textarea>" in saved.text

    started = client.post(f"/projects/{project}/guide/write", data={"next": edit}, headers=htmx(client))
    assert started.status_code == 200 and "Claude is reading 2 folders and your notes" in started.text
    assert f'hx-get="/partials/project-guide/{project}' in started.text
    guide.wait(guide.latest(conn, project)["id"])

    polled = client.get(f"/partials/project-guide/{project}")
    assert "Draft · waits for you" in polled.text and "Approve and use" in polled.text and "hx-trigger" not in polled.text
    assert client.get(f"/projects/{project}/guide.md").status_code == 404  # a draft is not the guide

    approved = client.post(f"/projects/{project}/guide/approve", data={"next": edit}, headers=htmx(client))
    assert "In use" in approved.text and "Guide approved" in approved.text

    edited = client.post(f"/projects/{project}/guide/save", data={"body": DOC, "next": edit}, headers=htmx(client))
    assert "Guide saved" in edited.text and "written by you" in edited.text and "<code>legacy/</code>" in edited.text
    file = client.get(f"/projects/{project}/guide.md")
    assert file.text == DOC + "\n" and 'filename="SHOP-project-guide.md"' in file.headers["content-disposition"]

    bad = client.post(f"/projects/{project}/guide/save", data={"body": " ", "next": edit}, headers=htmx(client))
    assert bad.status_code == 422 and bad.headers["HX-Retarget"] == "#project-guide-status"
    removed = client.post(f"/projects/{project}/guide/remove", data={"next": edit}, headers=htmx(client))
    assert "Not written yet" in removed.text
    assert client.post(f"/projects/{project}/guide/nothing", data={"next": edit}, headers=htmx(client)).status_code == 404


def test_the_guide_cannot_be_changed_without_the_token(conn, project, client):
    sent = client.post(f"/projects/{project}/guide/save", data={"body": DOC})
    assert sent.status_code == 403 and guide.active(conn, project) is None


def test_a_folders_note_is_saved_with_its_label(conn, project, client):
    edit = f"/projects/{project}/edit"
    repo = guide.repo_rows(conn, project)[0]["id"]
    saved = client.post(f"/repos/{repo}/label", data={"label": "api", "note": "FastAPI and Postgres", "next": edit},
                        headers=htmx(client))
    assert "Repository saved." in saved.text and "FastAPI and Postgres" in saved.text
    row = guide.repo_rows(conn, project)[0]
    assert (row["label"], row["note"]) == ("api", "FastAPI and Postgres")


# -------------------------------------------------------------- migration


def test_a_database_at_the_previous_version_gets_the_guide(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    previous = next(i for i, m in enumerate(db.MIGRATIONS) if "project_guides" in m)
    for script in db.MIGRATIONS[:previous]:
        db.apply_migration(old, script)
    old.execute(f"PRAGMA user_version = {previous}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO repos (project_id, path) VALUES (1, '/x')")
    old.close()
    conn = db.connect(path)
    assert conn.execute("SELECT brief FROM projects").fetchone()[0] is None
    assert conn.execute("SELECT note FROM repos").fetchone()[0] is None
    assert guide.prompt_note(conn, 1) is None and guide.view(conn, store.get_project(conn, 1))["state"] == "none"
    conn.close()
