"""The dashboard: pages, actions, guards, the run log, and the daemon with web."""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from conftest import logged_in, plain_project

from vibetrack import actors, db, paths, store, taskqueue
from vibetrack.web import runlog
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
SAMPLE_LOG = Path(__file__).parent / "data" / "run_log_sample.jsonl"
SRC = str(Path(__file__).parent.parent / "src")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def app(home):
    return create_app(PORT)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


@pytest.fixture
def repo(home):
    path = home / "repo"
    path.mkdir()
    return path


@pytest.fixture
def data(conn, repo):
    """A project with a recurring and a one-off task, runs and a comment."""
    project = plain_project(conn, "Site", "SITE", [str(repo)])
    recurring = store.create_task(conn, project, "Dependency check", "check deps", schedule="daily 09:00")
    once = store.create_task(conn, project, "Fix the footer", "fix it")
    run_id = store.run_now(conn, recurring)
    log = paths.logs_dir() / f"run-{run_id}.jsonl"
    log.write_text(SAMPLE_LOG.read_text())
    conn.execute(
        "UPDATE runs SET status = 'ok', started_at = ?, finished_at = ?, summary = 'all good', "
        "cost_usd = 0.0412, exit_code = 0, session_id = 'abc', log_path = ? WHERE id = ?",
        (db.now() - 60, db.now() - 30, str(log), run_id),
    )
    store.add_comment(conn, once, "on it", actors.owner_id(conn))
    return {"project": project, "recurring": recurring, "once": once, "run": run_id}


def htmx(token=None):
    headers = {"HX-Request": "true"}
    if token:
        headers["X-VT-Token"] = token
    return headers


def snapshot(conn):
    return [
        conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        for table in ("projects", "repos", "tasks", "runs", "comments")
    ]


def as_tuples(rows):
    return [[tuple(r) for r in table] for table in rows]


PAGES = ["/recurring", "/tasks", "/projects", "/projects/new", "/tasks/new",
         "/tasks/new?kind=once", "/partials/recurring", "/partials/tasks/todo",
         "/partials/tasks/done", "/partials/scheduler"]


# ------------------------------------------------------------------ pages


def test_pages_on_an_empty_database(client):
    for url in PAGES:
        response = client.get(url)
        assert response.status_code == 200, url
        assert "text/html" in response.headers["content-type"]
    assert "Create a project" in client.get("/recurring").text
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 200 and "Needs your attention" in home.text
    assert client.get("/healthz").json() == {"ok": True}


def test_pages_with_data(client, data):
    detail_pages = [
        f"/tasks/{data['recurring']}", f"/tasks/{data['once']}", f"/tasks/{data['recurring']}/edit",
        f"/tasks/{data['once']}/edit", f"/runs/{data['run']}",
        f"/partials/tasks/{data['recurring']}/feed", f"/partials/tasks/{data['recurring']}/runbox",
        f"/partials/runs/{data['run']}/head", f"/partials/runs/{data['run']}/log",
        "/recurring?project=SITE", "/tasks?project=site", "/tasks/new?kind=recurring&project=SITE",
    ]
    for url in PAGES + detail_pages:
        assert client.get(url).status_code == 200, url
    page = client.get("/recurring").text
    assert "SITE-1" in page and "Dependency check" in page and "daily 09:00" in page
    task = client.get(f"/tasks/{data['once']}").text
    assert "on it" in task and "Run in background" in task and "Copy command" in task
    run = client.get(f"/runs/{data['run']}").text
    assert "all good" in run and "claude --resume abc" in run and "$" not in run


# Every page opens with the shared heading and says which of the layout types it is
# (list, detail, form, prose: see "page types" in app.css).
LAYOUT_PAGES = {
    "/": "list", "/recurring": "list", "/tasks": "list", "/closed/done": "list", "/projects": "list",
    "/agents": "list", "/agents/new": "list",
    "/tasks/{once}": "detail", "/tasks/{recurring}": "detail", "/runs/{run}": "detail",
    "/tasks/new": "form", "/tasks/new?kind=recurring": "form", "/tasks/{once}/edit": "form",
    "/projects/new": "form", "/projects/{project}/edit": "form", "/agents/new?blank=1": "form",
    "/agents/1/edit": "form", "/agents/import": "form",
    "/about": "about-page", "/about/releases": "prose",
}
# widths that used to be set per page: now only the layout system sets a width
OLD_WIDTH_CLASSES = ("project-edit-page", "task-view-card", "task-view-header", "task-editor-header",
                     "task-editor-footer", "import-grid", "release-top", "project-edit-header")


def test_every_page_has_the_shared_heading_and_a_layout_type(client, data):
    for url, kind in LAYOUT_PAGES.items():
        url = url.format(**{k: str(v) for k, v in data.items()})
        response = client.get(url)
        assert response.status_code == 200, url
        html = response.text
        assert 'class="page-head"' in html, url
        assert html.count("<h1") == 1, url
        assert f'<main id="main" class="wrap page-{kind}">' in html, url
        for old in OLD_WIDTH_CLASSES:
            assert old not in html, (url, old)


def test_error_and_login_pages_have_the_shared_heading(client, app):
    missing = client.get("/no/such/page")
    assert missing.status_code == 404
    assert 'class="page-head"' in missing.text and 'class="wrap page-prose"' in missing.text
    anonymous = TestClient(app, base_url=BASE).get("/")
    assert 'class="page-head"' in anonymous.text and "page-prose" in anonymous.text
    assert "vibetrack open" in anonymous.text


def test_login_flow_session_current_user_and_comment_author(app, conn, data, token):
    from vibetrack import session, users

    owner = users.owner(conn)
    browser = TestClient(app, base_url=BASE, headers={"Origin": BASE})
    assert browser.get("/tasks").status_code == 401  # not logged in: the login page
    # the link `vibetrack open` prints logs in and lands on Home, without the secret in the address
    landed = browser.get(f"/login?t={session.secret()}", follow_redirects=True)
    assert landed.status_code == 200 and str(landed.url).rstrip("/") == BASE
    assert session.secret() not in landed.text
    assert browser.get("/tasks").status_code == 200
    # the request carries the owner, whose actor is the owner's person
    seen = {}

    @app.get("/_whoami")
    def whoami(request: Request):
        seen.update(user=request.state.user, actor_id=request.state.actor_id)
        return {"ok": True}

    assert browser.get("/_whoami").status_code == 200
    assert seen["user"]["id"] == owner["id"] and seen["user"]["role"] == "owner"
    assert seen["actor_id"] == owner["actor_id"] == actors.owner(conn)["id"]
    # a comment from the web is written as that actor
    response = browser.post(f"/tasks/{data['once']}/comments", data={"body": "from the web"},
                            headers=htmx(token))
    assert response.status_code == 200
    row = conn.execute("SELECT author, actor_id FROM comments WHERE body = 'from the web'").fetchone()
    assert (row["author"], row["actor_id"]) == (actors.owner(conn)["name"], owner["actor_id"])
    # so is a reply sent to the agent
    response = browser.post(f"/tasks/{data['once']}/comments", data={"body": "do it", "send": "agent"},
                            headers=htmx(token))
    assert response.status_code in (200, 303)
    sent = conn.execute("SELECT actor_id FROM comments WHERE body = 'do it'").fetchone()
    assert sent["actor_id"] == owner["actor_id"]


def test_layout_tokens_are_in_root_and_widths_come_from_them():
    css = (Path(__file__).parent.parent / "src" / "vibetrack" / "web" / "static" / "app.css").read_text()
    root = css[css.index(":root {"):css.index("}", css.index(":root {"))]
    for token in ("--shell-width", "--form-width", "--aside-width", "--side-width", "--prose-width",
                  "--space-1", "--space-7", "--gap", "--panel-r", "--panel-pad"):
        assert token + ":" in root, token
    for selector in (".wrap {", ".top-in {", ".flash-slot {"):
        assert "var(--shell-width)" in css[css.index(selector):css.index("}", css.index(selector))], selector
    for old in (".task-view {", ".task-editor {", ".project-edit-page {", "max-width: 1160px", "max-width: 1440px"):
        assert old not in css, old


def test_missing_objects_are_404_pages(client):
    for url in ("/tasks/999", "/runs/999", "/tasks/999/edit", "/no/such/page"):
        response = client.get(url)
        assert response.status_code == 404, url
        assert "Not found" in response.text and "vibetrack" in response.text


def test_unchanged_poll_answers_204(client, data):
    first = client.get("/partials/recurring")
    version = re.search(r'/partials/recurring\?v=([0-9a-f]+)', first.text).group(1)
    assert client.get(f"/partials/recurring?v={version}").status_code == 204
    assert client.get("/partials/recurring?v=stale").status_code == 200


def test_finished_run_page_does_not_poll(client, conn, data):
    page = client.get(f"/runs/{data['run']}").text
    assert f"/partials/runs/{data['run']}/" not in page
    conn.execute("UPDATE runs SET status = 'running', finished_at = NULL WHERE id = ?", (data["run"],))
    page = client.get(f"/runs/{data['run']}").text
    assert f"/partials/runs/{data['run']}/head" in page and f"/partials/runs/{data['run']}/log" in page


def test_feed_entries_have_copy_buttons_and_keep_their_fold(client, conn, data):
    long = "Answer with <b>markup</b> " + "word " * 200
    conn.execute("UPDATE runs SET summary = ? WHERE id = ?", (long, data["run"]))
    page = client.get(f"/tasks/{data['recurring']}").text
    feed = page.split('id="feed"', 1)[1]
    # the button copies the answer as written, escaped inside the attribute
    assert 'data-copy="Answer with &lt;b&gt;markup&lt;/b&gt; word' in feed
    # the poll redraws the feed; the fold is keyed so the script can reopen it
    assert f'<details data-fold="feed-run-{data["run"]}">' in feed
    notes = client.get(f"/tasks/{data['once']}").text.split('id="feed"', 1)[1]
    assert 'data-copy="on it"' in notes


def test_run_log_steps_have_copy_buttons_and_keyed_folds(client, data):
    page = client.get(f"/runs/{data['run']}").text
    log = page.split('id="run-log"', 1)[1]
    assert 'class="btn sm copy ghost h-copy" data-copy="all good"' in log
    assert 'data-copy="npm outdated --json"' in log and 'data-copy="File does not exist."' in log
    assert f'data-fold="log-{data["run"]}-3"' in log and f'data-fold="log-{data["run"]}-5" open' in log


def test_polls_keep_open_folds_and_selections():
    script = (Path(__file__).parent.parent / "src" / "vibetrack" / "web" / "static" / "app.js").read_text()
    assert "details[data-fold]" in script and "detail.serverResponse = page.innerHTML" in script
    assert "selection.isCollapsed" in script and "shouldSwap = false" in script


def test_scheduler_indicator(client, conn):
    page = client.get("/recurring").text
    assert "Scheduler stopped" in page and "Scheduler is not running" in page
    db.set_meta(conn, "daemon_heartbeat", str(db.now()))
    page = client.get("/recurring").text
    assert "Scheduler running" in page and "Scheduler is not running" not in page
    db.set_meta(conn, "daemon_heartbeat", str(db.now() - 91))
    assert "Scheduler stopped" in client.get("/partials/scheduler").text


# ------------------------------------------------------------- user path


def test_full_path_create_project_task_and_run(client, conn, token, repo):
    response = client.post("/projects", data={"_token": token, "name": "My site", "key": "", "repo": [str(repo)]},
                           follow_redirects=False)
    assert response.status_code == 303
    project = conn.execute("SELECT * FROM projects").fetchone()
    assert project["key"] == "MYSITE"

    response = client.post("/tasks", data={
        "_token": token, "kind": "recurring", "project_id": str(project["id"]), "title": "Dependency check",
        "prompt": "Check for outdated dependencies.", "schedule": "weekdays 09:00", "timeout_sec": "1800",
        "model": "", "allowed_tools": "", "max_budget_usd": "",
    }, follow_redirects=False)
    assert response.status_code == 303
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert response.headers["location"] == f"/tasks/{task['id']}"
    assert (task["kind"], task["schedule"], task["enabled"]) == ("recurring", "weekdays 09:00", 1)
    assert task["next_run_at"] > db.now()

    response = client.post(f"/tasks/{task['id']}/run", data={"ctx": "row"}, headers=htmx(token))
    assert response.status_code == 200
    assert response.text.lstrip().startswith(f'<tr id="rt-{task["id"]}"')
    assert "running" in response.text or "queued" in response.text
    run = conn.execute("SELECT * FROM runs").fetchone()
    assert (run["status"], run["trigger"], run["task_id"]) == ("queued", "manual", task["id"])

    again = client.post(f"/tasks/{task['id']}/run", data={"ctx": "row"}, headers=htmx(token))
    assert again.status_code == 422
    assert again.headers["HX-Retarget"] == "#flash"
    assert "already has an active run" in again.text
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_plain_form_actions_redirect(client, conn, token, data):
    response = client.post(f"/tasks/{data['once']}/run", data={"_token": token, "next": f"/tasks/{data['once']}"},
                           follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == f"/tasks/{data['once']}"
    response = client.post(f"/tasks/{data['once']}/status", data={"_token": token, "status": "canceled",
                                                                  "next": "https://evil.example/"},
                           follow_redirects=False)
    assert response.headers["location"] == f"/tasks/{data['once']}"


def test_bad_schedule_returns_the_form_with_the_error_and_values(client, conn, token, data):
    response = client.post("/tasks", data={
        "_token": token, "kind": "recurring", "project_id": str(data["project"]), "title": "Nightly <build>",
        "prompt": "Build the site\nand report.", "schedule": "every 5 seconds", "timeout_sec": "900",
    })
    assert response.status_code == 422
    assert "bad schedule" in response.text
    assert 'class="err" id="e-schedule"' in response.text
    assert 'value="Nightly &lt;build&gt;"' in response.text
    assert "Build the site\nand report.</textarea>" in response.text
    assert 'value="every 5 seconds"' in response.text and 'value="900"' in response.text
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2


def test_edit_task(client, conn, token, data):
    response = client.post(f"/tasks/{data['recurring']}", data={
        "_token": token, "project_id": str(data["project"]), "title": "Renamed", "prompt": "new prompt",
        "schedule": "every 2h", "timeout_sec": "600", "max_budget_usd": "2",
    }, follow_redirects=False)
    assert response.status_code == 303
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (data["recurring"],)).fetchone()
    # The dollar budget is no longer offered: a posted value is ignored.
    assert (task["title"], task["schedule"], task["timeout_sec"], task["max_budget_usd"]) == ("Renamed", "every 2h", 600, None)
    assert task["kind"] == "recurring"


def test_enabled_switch(client, conn, token, data):
    task_id = data["recurring"]
    response = client.post(f"/tasks/{task_id}/enabled", data={"enabled": "0", "ctx": "row"}, headers=htmx(token))
    assert response.status_code == 200 and 'aria-checked="false"' in response.text
    assert conn.execute("SELECT enabled FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == 0
    response = client.post(f"/tasks/{task_id}/enabled", data={"enabled": "1", "ctx": "enabled"}, headers=htmx(token))
    assert 'aria-checked="true"' in response.text and "<tr" not in response.text
    assert conn.execute("SELECT enabled FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == 1


def test_status_change_of_a_one_off_task(client, conn, token, data):
    task_id = data["once"]
    response = client.post(f"/tasks/{task_id}/status", data={"status": "in_progress", "ctx": "list"}, headers=htmx(token))
    assert response.status_code == 200
    assert 'id="grp-in_progress"' in response.text and 'hx-swap-oob="true"' in response.text
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == "in_progress"
    response = client.post(f"/tasks/{task_id}/status", data={"status": "nonsense", "ctx": "status"}, headers=htmx(token))
    assert response.status_code == 422
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == "in_progress"


def test_task_board_dialog_creates_in_the_selected_lane(client, conn, token, data):
    response = client.get("/tasks?project=SITE")
    assert 'id="task-create-dialog"' in response.text
    assert 'data-task-create="in_progress"' in response.text
    fields = {
        "kind": "once", "ctx": "list", "project": "SITE", "project_id": data["project"],
        "start_active": "1", "title": "Check the dashboard",
    }
    response = client.post("/tasks", data={**fields, "title": " "}, headers=htmx(token))
    assert response.status_code == 422 and response.headers["HX-Retarget"] == "#task-dialog-error"

    response = client.post("/tasks", data=fields, headers=htmx(token))
    assert response.status_code == 200 and 'hx-swap-oob="true"' in response.text
    task = conn.execute("SELECT * FROM tasks WHERE title = ?", (fields["title"],)).fetchone()
    assert (task["status"], task["prompt"]) == ("in_progress", fields["title"])
    # In progress means someone works on it: its agent starts now, like Run
    (run,) = conn.execute("SELECT * FROM runs WHERE task_id = ?", (task["id"],)).fetchall()
    assert (run["status"], run["trigger"], run["resume_session"]) == ("queued", "manual", None)
    assert run["agent_id"] is not None

    response = client.get("/tasks/new?kind=once&status=in_progress&project=SITE")
    assert '<span class="page-h1-text">New active task</span>' in response.text
    assert 'name="start_active" value="1"' in response.text


def test_task_lookup_suggests_tasks_of_the_project(client, conn, data):
    project = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (data["once"],)).fetchone()[0]
    other = store.create_task(conn, project, "Write the 100% report", "go")
    store.create_task(conn, project, "Old chore", "go", status="done")

    def lookup(**params):
        return client.get("/partials/task-lookup", params={"project_id": project, **params}).text

    page = lookup()
    assert 'data-ref="SITE-' in page and "Fix the footer" in page and "Write the 100% report" in page
    assert "Fix the footer" in lookup(q="footer") and "Write the" not in lookup(q="footer")
    ref = conn.execute("SELECT 'SITE-' || number FROM tasks WHERE id = ?", (other,)).fetchone()[0]
    assert f'data-ref="{ref}"' in lookup(q=ref.lower())
    assert "Write the" in lookup(q="100%") and "Fix the footer" not in lookup(q="100%")
    assert "Old chore" in lookup() and "Old chore" not in lookup(open_only=1)
    assert "Write the" not in lookup(exclude=other)
    assert "No task matches" in lookup(q="zzz")
    assert "No tasks" in client.get("/partials/task-lookup").text


def test_task_form_offers_the_lookup_and_a_styled_epic_option(client, data):
    page = client.get("/tasks/new?kind=once&project=SITE").text
    assert page.count("data-task-lookup") == 2 and 'name="parent"' in page and 'name="depends_on"' in page
    assert 'class="guide-opt"' in page and 'name="is_epic"' in page


def no_agents(conn):
    """No task, project or default agent: nobody can take a task."""
    conn.execute("UPDATE tasks SET agent_id = NULL")
    conn.execute("UPDATE projects SET agent_id = NULL")
    conn.execute("UPDATE agents SET is_default = 0")


def task_runs(conn, task_id):
    return conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()


@pytest.mark.parametrize("source", ["backlog", "todo"])
def test_moving_a_card_to_in_progress_starts_a_new_agent(client, conn, token, data, source):
    task_id = data["once"]
    store.set_status(conn, task_id, source)
    response = client.post(f"/tasks/{task_id}/status", data={
        "status": "in_progress", "from_status": source, "ctx": "list", "project": "SITE",
    }, headers=htmx(token))
    assert response.status_code == 200
    (run,) = task_runs(conn, task_id)
    assert (run["status"], run["resume_session"], run["message"]) == ("queued", None, None)
    assert run["agent_id"] == store.agent_id_for(conn, store.get_task(conn, task_id))
    assert store.get_task(conn, task_id)["status"] == "in_progress"
    # Moving it again while the run is active changes nothing and starts nothing
    response = client.post(f"/tasks/{task_id}/status", data={
        "status": "todo", "from_status": "in_progress", "ctx": "list", "project": "SITE",
    }, headers=htmx(token))
    assert response.status_code == 422
    assert len(task_runs(conn, task_id)) == 1


def test_status_form_to_in_progress_starts_the_agent(client, conn, token, data):
    task_id = data["once"]
    response = client.post(f"/tasks/{task_id}/status", data={"status": "in_progress", "ctx": "status"},
                           headers=htmx(token))
    assert response.status_code == 200
    assert len(task_runs(conn, task_id)) == 1
    # To do only queues; Done starts nothing
    conn.execute("UPDATE runs SET status = 'ok', finished_at = ? WHERE task_id = ?", (db.now(), task_id))
    for status in ("todo", "done", "canceled", "backlog"):
        assert client.post(f"/tasks/{task_id}/status", data={"status": status, "ctx": "status"},
                           headers=htmx(token)).status_code == 200
        assert len(task_runs(conn, task_id)) == 1


@pytest.mark.parametrize("with_from", [True, False])
def test_moving_to_in_progress_without_an_agent_is_refused(client, conn, token, data, with_from):
    task_id = data["once"]
    no_agents(conn)
    form = {"status": "in_progress", "ctx": "list", "project": "SITE"}
    if with_from:
        form["from_status"] = "todo"
    response = client.post(f"/tasks/{task_id}/status", data=form, headers=htmx(token))
    assert response.status_code == 422
    assert store.NO_AGENT in response.text
    assert store.get_task(conn, task_id)["status"] == "todo"
    assert task_runs(conn, task_id) == []
    # To do still only queues, agent or not
    response = client.post(f"/tasks/{task_id}/status", data={**form, "status": "backlog"}, headers=htmx(token))
    assert response.status_code == 200 and task_runs(conn, task_id) == []


def test_creating_an_active_task_without_an_agent_is_refused(client, conn, token, data):
    no_agents(conn)
    fields = {"kind": "once", "project_id": data["project"], "start_active": "1",
              "title": "Nobody to do it", "prompt": "do it"}
    response = client.post("/tasks", data={**fields, "_token": token}, follow_redirects=False)
    assert response.status_code == 422
    assert 'id="e-agent_id"' in response.text and store.NO_AGENT in response.text
    assert conn.execute("SELECT count(*) FROM tasks WHERE title = ?", (fields["title"],)).fetchone()[0] == 0
    # From the board dialog the error shows in the dialog
    response = client.post("/tasks", data={**fields, "ctx": "list", "project": "SITE"}, headers=htmx(token))
    assert response.status_code == 422 and response.headers["HX-Retarget"] == "#task-dialog-error"
    assert store.NO_AGENT in response.text
    assert conn.execute("SELECT count(*) FROM tasks WHERE title = ?", (fields["title"],)).fetchone()[0] == 0
    # Without start_active the task just waits in To do
    response = client.post("/tasks", data={**fields, "start_active": "0", "_token": token}, follow_redirects=False)
    assert response.status_code == 303


def test_task_board_polls_and_rejects_stale_moves(client, conn, token, data):
    task_id = data["once"]
    response = client.get("/tasks?project=SITE")
    match = re.search(r'hx-get="/partials/tasks/board\?project=SITE&amp;v=([0-9a-f]+)"', response.text)
    version = match.group(1)
    poll_url = f"/partials/tasks/board?project=SITE&v={version}"
    assert client.get(poll_url).status_code == 204

    store.set_status(conn, task_id, "in_progress")
    response = client.get(poll_url)
    assert response.status_code == 200
    assert f'id="ot-{task_id}"' in response.text.split('id="grp-in_progress"', 1)[1].split("</section>", 1)[0]
    response = client.post(f"/tasks/{task_id}/status", data={
        "status": "done", "from_status": "todo", "ctx": "list", "project": "SITE",
    }, headers=htmx(token))
    assert response.status_code == 422
    assert store.get_task(conn, task_id)["status"] == "in_progress"


def test_comment_and_delete(client, conn, token, data):
    response = client.post(f"/tasks/{data['once']}/comments", data={"body": "  done soon  "}, headers=htmx(token))
    assert response.status_code == 200 and "done soon" in response.text and 'id="comment-form"' in response.text
    assert client.post(f"/tasks/{data['once']}/comments", data={"body": " "}, headers=htmx(token)).status_code == 422

    response = client.post(f"/tasks/{data['once']}/delete", headers=htmx(token))
    assert response.headers["HX-Redirect"] == "/tasks"
    assert conn.execute("SELECT count(*) FROM tasks WHERE id = ?", (data["once"],)).fetchone()[0] == 0


def test_project_actions(client, conn, token, data, home):
    other = home / "other"
    other.mkdir()
    pid = data["project"]
    response = client.post(f"/projects/{pid}/repos", data={"repo": str(other)}, headers=htmx(token))
    assert response.status_code == 200 and str(other.resolve()) in response.text
    response = client.post(f"/projects/{pid}", data={"name": "Renamed"}, headers=htmx(token))
    assert "Renamed" in response.text
    repo_id = conn.execute("SELECT id FROM repos WHERE path = ?", (str(other.resolve()),)).fetchone()[0]
    assert client.post(f"/repos/{repo_id}/delete", headers=htmx(token)).status_code == 200
    (last,) = conn.execute("SELECT id FROM repos").fetchall()
    assert client.post(f"/repos/{last[0]}/delete", headers=htmx(token)).status_code == 422

    other.rmdir()
    conn.execute("UPDATE repos SET path = ?", (str(other),))
    assert "folder not found" in client.get("/projects").text

    assert client.post(f"/projects/{pid}/delete", headers=htmx(token)).status_code == 200
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_project_card_latest_runs_fold_is_closed_and_peeks_newest(client, data):
    run_id = data["run"]
    html = client.get("/projects").text
    fold = re.search(r"<details class=\"psection pfold\"[^>]*>", html)
    assert fold and " open" not in fold.group(0)
    assert "pfold-peek" in html and f'href="/runs/{run_id}"' in html


def test_project_card_shows_two_repos_and_folds_the_rest(client, conn, home):
    paths_ = []
    for i in range(5):
        folder = home / f"repo{i}"
        folder.mkdir()
        paths_.append(str(folder))
    plain_project(conn, "Many", "MANY", paths_)
    html = client.get("/projects").text
    assert "Show 3 more" in html and html.count('class="prepo"') == 5
    before, _, folded = html.partition('class="pmore"')
    assert before.count('class="prepo"') == 2 and folded.count('class="prepo"') == 3


def test_project_edit_page_saves_sections_independently(client, conn, token, data, home):
    pid = data["project"]
    edit_url = f"/projects/{pid}/edit"
    assert f'href="{edit_url}"' in client.get("/projects").text
    response = client.get(edit_url)
    assert response.status_code == 200
    assert 'id="project-edit-name"' in response.text and 'id="project-edit-repos"' in response.text
    assert client.get("/projects/999999/edit").status_code == 404

    response = client.post(f"/projects/{pid}", data={"name": "Renamed", "next": edit_url}, headers=htmx(token))
    assert response.status_code == 200 and '<span class="page-h1-text">Renamed</span>' in response.text
    assert "Project name saved." in response.text and 'id="project-edit-repos"' not in response.text

    other = home / "other"
    other.mkdir()
    add_repo = f"/projects/{pid}/repos"
    response = client.post(add_repo, data={"repo": str(other), "next": edit_url}, headers=htmx(token))
    assert response.status_code == 200 and "Repository added." in response.text
    assert 'id="project-edit-repos"' in response.text and 'id="project-edit-name"' not in response.text
    response = client.post(add_repo, data={"repo": str(other), "next": edit_url}, headers=htmx(token))
    assert response.status_code == 422 and response.headers["HX-Retarget"] == "#project-repos-status"

    repo_id = conn.execute("SELECT id FROM repos WHERE path = ?", (str(other.resolve()),)).fetchone()[0]
    response = client.post(f"/repos/{repo_id}/label", data={"label": "planning", "next": edit_url}, headers=htmx(token))
    assert response.status_code == 200 and "Repository label saved." in response.text
    assert "is-planning" in response.text
    response = client.post(f"/repos/{repo_id}/delete", data={"next": edit_url}, headers=htmx(token))
    assert response.status_code == 200 and "Repository removed from the project." in response.text
    assert other.is_dir()


def test_project_form_errors_keep_values(client, conn, token, repo):
    response = client.post("/projects", data={"_token": token, "name": "Site", "key": "bad-key", "repo": [str(repo)]})
    assert response.status_code == 422 and "bad project key" in response.text and 'value="bad-key"' in response.text
    response = client.post("/projects", data={"_token": token, "name": "Site", "key": "SITE", "repo": ["/nonexistent/x"]})
    assert response.status_code == 422 and "not a directory" in response.text
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0


def test_copy_command_is_shell_quoted(client, conn, token, data):
    conn.execute("UPDATE tasks SET prompt = ? WHERE id = ?", ("it's $HOME; rm -rf /", data["once"]))
    page = client.get(f"/tasks/{data['once']}").text
    assert "claude -- &#39;it&#39;&#34;&#39;&#34;&#39;s $HOME; rm -rf /&#39;" in page


# ---------------------------------------------------------------- guards


@pytest.mark.parametrize(
    "headers, data_token, status",
    [
        ({}, None, 403),                                              # no token at all
        ({"X-VT-Token": "wrong"}, None, 403),                          # wrong header token
        ({}, "wrong", 403),                                            # wrong form token
        ({"Origin": "http://evil.example"}, "TOKEN", 403),             # foreign Origin
        ({"Origin": "null"}, "TOKEN", 403),
        ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, "TOKEN", 403),
        ({"Origin": "http://evil.example", "Sec-Fetch-Site": "same-origin"}, "TOKEN", 403),
        ({"Sec-Fetch-Site": "cross-site"}, "TOKEN", 403),
        ({"Sec-Fetch-Site": "same-site"}, "TOKEN", 403),
        ({"Host": "evil.example"}, "TOKEN", 400),                       # DNS rebinding
        ({"Host": f"127.0.0.1:{PORT + 1}"}, "TOKEN", 400),
    ],
)
def test_bad_posts_are_refused_and_change_nothing(client, conn, token, data, headers, data_token, status):
    before = as_tuples(snapshot(conn))
    form = {"title": "x"}
    if data_token:
        form["_token"] = token if data_token == "TOKEN" else data_token
    for url, body in (
        (f"/tasks/{data['recurring']}/run", {}),
        (f"/tasks/{data['recurring']}/enabled", {"enabled": "0"}),
        (f"/tasks/{data['once']}/delete", {}),
        ("/projects", {"name": "X", "key": "XX", "repo": ["/"]}),
        (f"/tasks/{data['once']}/comments", {"body": "hi"}),
    ):
        response = client.post(url, data={**form, **body}, headers=headers, follow_redirects=False)
        assert response.status_code == status, (url, response.text)
    assert as_tuples(snapshot(conn)) == before


def test_good_origin_and_fetch_site_are_accepted(client, conn, token, data):
    for headers in ({"Origin": BASE}, {"Origin": f"http://localhost:{PORT}", "Host": f"localhost:{PORT}"},
                    {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"},
                    # what Chrome sends for a form post under Referrer-Policy: no-referrer
                    {"Origin": "null", "Sec-Fetch-Site": "same-origin"}):
        response = client.post(f"/tasks/{data['once']}/comments", data={"_token": token, "body": "ok"},
                               headers=headers, follow_redirects=False)
        assert response.status_code == 303, headers


def test_get_with_a_foreign_host_is_refused(client):
    assert client.get("/recurring", headers={"Host": "evil.example:7878"}).status_code == 400
    assert client.get("/healthz", headers={"Host": "localhost:7878"}).status_code == 200


def test_get_never_changes_data(client, conn, data):
    before = as_tuples(snapshot(conn))
    urls = PAGES + [
        f"/tasks/{data['recurring']}", f"/tasks/{data['once']}", f"/runs/{data['run']}",
        f"/tasks/{data['recurring']}/run", f"/tasks/{data['once']}/delete", f"/projects/{data['project']}/delete",
        f"/partials/tasks/{data['once']}/feed", "/partials/key-hint?name=Site", f"/partials/repo-field?project_id={data['project']}",
        f"/partials/task-lookup?project_id={data['project']}&q=fix",
    ]
    for url in urls:
        client.get(url)
    assert as_tuples(snapshot(conn)) == before


def test_untrusted_text_is_escaped(client, conn, token, data):
    evil = "<script>alert(1)</script>"
    conn.execute("UPDATE tasks SET title = ?, prompt = ? WHERE id = ?", (evil, evil, data["recurring"]))
    conn.execute("UPDATE projects SET name = ?", (evil,))
    conn.execute("UPDATE runs SET summary = ?, error = ? WHERE id = ?", (evil, evil, data["run"]))
    store.add_comment(conn, data["recurring"], evil, actors.owner_id(conn))
    log = Path(conn.execute("SELECT log_path FROM runs WHERE id = ?", (data["run"],)).fetchone()[0])
    log.write_text(
        evil + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": evil}, {"type": "tool_use", "name": evil, "input": {"command": evil}}]}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": evil}]}}) + "\n"
    )
    for url in ("/recurring", "/projects", "/tasks?project=SITE", f"/tasks/{data['recurring']}",
                f"/tasks/{data['recurring']}/edit", f"/runs/{data['run']}", f"/partials/runs/{data['run']}/log",
                f"/partials/tasks/{data['recurring']}/feed"):
        text = client.get(url).text
        assert "<script>alert" not in text, url
    page = client.get(f"/runs/{data['run']}").text
    assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 5


def test_security_headers_on_every_kind_of_response(client, token, data):
    responses = [
        client.get("/recurring"), client.get("/static/app.css"), client.get("/healthz"),
        client.get("/tasks/999"), client.get("/", follow_redirects=False),
        client.post(f"/tasks/{data['once']}/run", headers=htmx()),
        client.get("/recurring", headers={"Host": "evil.example"}),
    ]
    for response in responses:
        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert "base-uri 'none'" in csp and "form-action 'self'" in csp
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "no-referrer"


def test_api_docs_are_off(client):
    for url in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(url).status_code == 404


def test_pages_have_no_inline_code_and_no_external_urls(client, data):
    """CSP forbids inline scripts and styles; the page must work offline."""
    for url in ("/recurring", "/tasks", "/projects", "/projects/new", "/tasks/new",
                f"/tasks/{data['once']}", f"/runs/{data['run']}"):
        text = client.get(url).text
        assert re.findall(r"<script(?![^>]*\bsrc=\"/static/)", text) == [], url
        assert "<style" not in text and " style=" not in text and " on" + "click=" not in text, url
        assert re.findall(r"(?:src|href)=\"(?:https?:)?//", text) == [], url
        assert "| safe" not in text
    static = Path(__file__).parent.parent / "src" / "vibetrack" / "web"
    for template in (static / "templates").rglob("*.html"):
        assert "|safe" not in template.read_text().replace(" ", ""), template
    css = (static / "static" / "app.css").read_text()
    assert "url(" not in css and "@import" not in css


def test_token_is_in_the_page(client, token):
    page = client.get("/recurring").text
    assert f'<meta name="vt-token" content="{token}">' in page
    assert f'"X-VT-Token": "{token}"' in page


def test_static_files_are_packaged():
    static = Path(__file__).parent.parent / "src" / "vibetrack" / "web" / "static"
    assert (static / "htmx.min.js").read_text().startswith("var htmx=")
    assert 'version:"2.' in (static / "htmx.min.js").read_text()
    assert "htmx" in (static / "LICENSES.md").read_text()


# --------------------------------------------------------------- run log


def test_runlog_parses_the_sample():
    events, truncated = runlog.parse_lines(SAMPLE_LOG.read_text().splitlines())
    assert not truncated
    assert [e["kind"] for e in events] == ["text", "tool", "tool_result", "tool", "tool_result", "text", "result"]
    assert events[1] == {"kind": "tool", "name": "Bash", "input": "npm outdated --json"}
    assert events[3]["input"] == "/tmp/repo/package.json"
    assert events[4] == {"kind": "tool_result", "text": "File does not exist.", "is_error": True}
    assert events[-1] == {"kind": "result", "is_error": False, "subtype": "success", "cost": 0.0412, "turns": 4}


def test_runlog_survives_garbage():
    lines = [
        "", "not json at all", "[1, 2, 3]", "null", "42", '"string"', "{}", '{"type": null}',
        '{"type": "assistant"}', '{"type": "assistant", "message": "oops"}',
        '{"type": "assistant", "message": {"content": [null, 1, {"type": "tool_use"}, {"type": "text"}]}}',
        '{"type": "user", "message": {"content": [{"type": "tool_result", "content": {"weird": true}}]}}',
        '{"type": "result", "total_cost_usd": "free", "num_turns": true}',
        '{"type": "brand_new_event", "data": [1]}', '{"type": "system", "subtype": "init"}',
        '{"type": "assistant", "message": {"content": "plain string content"}}',
        '{"truncated": ', "\x00\x01binary",
    ]
    events, _ = runlog.parse_lines(lines)
    kinds = [e["kind"] for e in events]
    assert "raw" in kinds and "result" in kinds and "text" in kinds
    result = next(e for e in events if e["kind"] == "result")
    assert result["cost"] is None and result["turns"] is None


def test_runlog_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path))
    log = paths.logs_dir() / "run-1.jsonl"
    line = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 100}]}})
    log.write_text((line + "\n") * 30000)  # ~4 MB
    loaded = runlog.load(str(log))
    assert loaded["state"] == "ok" and loaded["truncated"]
    assert len(loaded["events"]) == runlog.MAX_EVENTS
    assert runlog.load(str(paths.logs_dir() / "nope.jsonl"))["state"] == "missing"
    assert runlog.load(None)["state"] == "missing"


def test_log_outside_the_logs_dir_is_not_read(client, conn, data, home):
    secret = home / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENT")
    for path in (str(secret), str(paths.logs_dir() / ".." / "secret.txt"), "/etc/hosts", str(paths.logs_dir())):
        conn.execute("UPDATE runs SET log_path = ? WHERE id = ?", (path, data["run"]))
        page = client.get(f"/runs/{data['run']}").text
        assert "TOP-SECRET-CONTENT" not in page
        assert "log is unavailable" in page, path
    link = paths.logs_dir() / "run-link.jsonl"
    link.symlink_to(secret)
    conn.execute("UPDATE runs SET log_path = ? WHERE id = ?", (str(link), data["run"]))
    page = client.get(f"/runs/{data['run']}").text
    assert "TOP-SECRET-CONTENT" not in page and "log is unavailable" in page


def test_garbage_and_missing_logs_do_not_break_the_page(client, conn, data):
    log = Path(conn.execute("SELECT log_path FROM runs WHERE id = ?", (data["run"],)).fetchone()[0])
    log.write_bytes(b'\xff\xfe garbage\n{"type": "assistant", "message": {"content": [{"type": "mystery"}]}}\n{"type":')
    response = client.get(f"/runs/{data['run']}")
    assert response.status_code == 200 and "garbage" in response.text
    log.unlink()
    response = client.get(f"/runs/{data['run']}")
    assert response.status_code == 200 and "no log" in response.text


# ------------------------------------------------------ daemon with web


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


STARTED: list = []


@pytest.fixture(autouse=True, scope="module")
def no_daemon_left_behind():
    """Whatever a test did, every daemon it started is gone when the module ends."""
    yield
    for daemon in STARTED:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=10)
    STARTED.clear()


def start_daemon(home, port, *args):
    # VIBETRACK_PARENT_PID: the daemon ends by itself when this test process
    # is gone (an agent stopped mid-run, a killed worker), so none is left behind.
    env = {**os.environ, "PYTHONPATH": SRC, "VIBETRACK_PORT": str(port), "PYTHONUNBUFFERED": "1",
           "VIBETRACK_PARENT_PID": str(os.getpid())}
    daemon = subprocess.Popen(
        [sys.executable, "-m", "vibetrack", "daemon", *args],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    STARTED.append(daemon)
    return daemon


def wait_for_run(conn, task_id, timeout=20):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline and status != "ok":
        row = conn.execute("SELECT status FROM runs WHERE task_id = ? ORDER BY id DESC", (task_id,)).fetchone()
        status = row and row["status"]
        time.sleep(0.2)
    return status


def stop(daemon):
    daemon.send_signal(signal.SIGTERM)
    try:
        code = daemon.wait(timeout=30)
    except subprocess.TimeoutExpired:
        # do not leave a daemon behind, and show what it said
        daemon.kill()
        output = daemon.stdout.read()
        raise AssertionError(f"the daemon did not stop within 30 s of SIGTERM; its output:\n{output}") from None
    return code, daemon.stdout.read()


def due_task(conn, repo, prompt):
    project = plain_project(conn, "Site", "SITE", [str(repo)])
    task_id = store.create_task(conn, project, "t", prompt, schedule="every 1h")
    conn.execute("UPDATE tasks SET next_run_at = 1 WHERE id = ?", (task_id,))
    return task_id


def test_busy_port_does_not_stop_the_scheduler(conn, repo, home):
    task_id = due_task(conn, repo, "port is busy")
    port = free_port()
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", port))
    blocker.listen(1)
    daemon = start_daemon(home, port)
    try:
        assert wait_for_run(conn, task_id) == "ok"
    finally:
        code, output = stop(daemon)
        blocker.close()
    assert code == 0
    assert "dashboard disabled" in output


def test_daemon_serves_the_dashboard_and_stops_cleanly(conn, repo, home):
    task_id = due_task(conn, repo, "with web")
    port = free_port()
    daemon = start_daemon(home, port)
    try:
        assert wait_for_run(conn, task_id) == "ok"
        body = None
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                    sock.sendall(f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
                    chunks = []
                    while chunk := sock.recv(4096):
                        chunks.append(chunk)
                    body = b"".join(chunks).decode()
                break
            except OSError:
                time.sleep(0.1)
        assert body and " 200 " in body.splitlines()[0] and '{"ok":true}' in body
    finally:
        code, output = stop(daemon)
    assert code == 0
    assert f"dashboard: http://127.0.0.1:{port}" in output


def test_daemon_without_web_does_not_listen(conn, repo, home):
    task_id = due_task(conn, repo, "no web")
    port = free_port()
    daemon = start_daemon(home, port, "--no-web")
    try:
        assert wait_for_run(conn, task_id) == "ok"
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
    finally:
        code, output = stop(daemon)
    assert code == 0 and "dashboard" not in output


def test_sigterm_with_web_interrupts_a_running_run(conn, repo, home):
    task_id = due_task(conn, repo, "SLEEP")
    port = free_port()
    daemon = start_daemon(home, port)
    try:
        # A SIGTERM that comes before Uvicorn has installed its handlers is lost
        # (the daemon then serves on): a slow start on a busy machine is exactly
        # that. Signal it only once the dashboard answers a request.
        for _ in range(300):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                    sock.sendall(f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
                    if b" 200 " in sock.recv(4096):
                        break
            except OSError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("the dashboard did not answer")
        deadline = time.time() + 20
        status = None
        while time.time() < deadline and status != "running":
            row = conn.execute("SELECT status FROM runs WHERE task_id = ?", (task_id,)).fetchone()
            status = row and row["status"]
            time.sleep(0.2)
        assert status == "running"
    finally:
        code, _ = stop(daemon)
    assert code == 0
    statuses = [r[0] for r in conn.execute("SELECT status FROM runs WHERE task_id = ? ORDER BY id", (task_id,))]
    assert statuses == ["interrupted", "queued"]  # cut off, and queued to continue


def test_board_project_tabs_switch_in_place(client, conn, data, repo):
    other = plain_project(conn, "Api", "API", [str(repo)])
    store.create_task(conn, other, "Add rate limits", "do it")
    store.create_task(conn, other, "Write docs", "do it")

    page = client.get("/tasks").text
    assert 'id="ptabs"' in page
    all_tab, api_tab, site_tab = re.findall(r'<a class="ptab".*?</a>', page, re.S)
    assert 'aria-current="true"' in all_tab and ">3<" in all_tab
    assert "Api" in api_tab and ">2<" in api_tab and "aria-current" not in api_tab
    assert "Site" in site_tab and ">1<" in site_tab

    switched = client.get("/partials/tasks/switch?project=API").text
    tabs = re.findall(r'<a class="ptab".*?</a>', switched, re.S)
    assert [("aria-current" in tab) for tab in tabs] == [False, True, False]
    assert 'data-project-key="API"' in switched
    board = switched[switched.index('id="task-board"'):]
    assert 'hx-swap-oob="true"' in board[:400] and "/partials/tasks/board?project=API" in board
    assert "Add rate limits" in board and "Fix the footer" not in board
    assert 'id="task-new"' in switched and "kind=once&amp;project=API" in switched

    everything = client.get("/partials/tasks/switch?project=NOPE").text
    assert "Add rate limits" in everything and "Fix the footer" in everything


def test_board_tabs_poll_and_hide_for_a_single_project(client, conn, data, repo):
    assert 'class="ptab"' not in client.get("/tasks").text
    plain_project(conn, "Api", "API", [str(repo)])
    page = client.get("/tasks?project=SITE").text
    version = re.search(r'hx-get="/partials/tasks/tabs\?project=SITE&amp;v=([0-9a-f]+)"', page).group(1)
    assert client.get(f"/partials/tasks/tabs?project=SITE&v={version}").status_code == 204
    store.create_task(conn, data["project"], "One more", "do it")
    assert client.get(f"/partials/tasks/tabs?project=SITE&v={version}").status_code == 200


def test_recurring_project_tabs_switch_in_place(client, conn, data, repo):
    other = plain_project(conn, "Api", "API", [str(repo)])
    store.create_task(conn, other, "Nightly audit", "do it", schedule="daily 03:00")

    page = client.get("/recurring").text
    all_tab, api_tab, site_tab = re.findall(r'<a class="ptab".*?</a>', page, re.S)
    assert 'aria-current="true"' in all_tab and ">2<" in all_tab
    assert ">1<" in api_tab and ">1<" in site_tab
    assert 'data-page="/recurring"' in page

    switched = client.get("/partials/recurring/switch?project=API").text
    tabs = re.findall(r'<a class="ptab".*?</a>', switched, re.S)
    assert [("aria-current" in tab) for tab in tabs] == [False, True, False]
    table = switched[switched.index('id="recurring"'):]
    assert 'hx-swap-oob="true"' in table[:300] and "/partials/recurring?project=API" in table
    assert "Nightly audit" in table and "Dependency check" not in table
    assert 'id="recurring-new"' in switched and "kind=recurring&amp;project=API" in switched

    version = re.search(r'hx-get="/partials/recurring/tabs\?v=([0-9a-f]+)"', page).group(1)
    assert client.get(f"/partials/recurring/tabs?v={version}").status_code == 204


def test_board_card_shows_the_agent_and_the_repository_sticker(client, conn, data):
    from vibetrack import mcp_server

    conn.execute("UPDATE repos SET label = 'backend'")
    once = data["once"]
    assert '<span class="tag tag-0">backend</span>' in client.get("/tasks").text

    store.set_status(conn, once, "in_progress")
    assert "No agent on it yet" in client.get("/tasks").text

    store.set_status(conn, once, "todo")
    mcp_server.start_task(conn, f"SITE-{once}", "0b0e6f0e-1111-4222-8333-444455556666")
    board = client.get("/tasks").text
    assert "Claude took it" in board and "Juno" not in board and "No agent on it yet" not in board

    mcp_server.complete_task(conn, f"SITE-{once}", "shipped")
    assert "Claude finished · check it" in client.get("/tasks").text

    store.set_status(conn, once, "todo")
    row = conn.execute("SELECT claimed_at, claimed_session FROM tasks WHERE id = ?", (once,)).fetchone()
    assert tuple(row) == (None, None)

    store.run_now(conn, once)
    assert "Claude is up next" in client.get("/tasks").text
    assert '<span class="tag tag-0">backend</span>' in client.get("/recurring").text


def test_markdown_renders_a_safe_subset():
    from vibetrack.web import markdown

    html = str(markdown.render(
        "Check **failed**: no access.\n\n- **Ahrefs:** calls to `doc` denied\n- GSC\n\n"
        "1. first\n2. second\n\n## Next\n```\ncurl <x>\n```\n[docs](https://example.com/a?b=1&c=2)"
    ))
    assert "<p>Check <strong>failed</strong>: no access.</p>" in html
    assert "<ul><li><strong>Ahrefs:</strong> calls to <code>doc</code> denied</li><li>GSC</li></ul>" in html
    assert "<ol><li>first</li><li>second</li></ol>" in html and "<h4>Next</h4>" in html
    assert "<pre><code>curl &lt;x&gt;</code></pre>" in html
    assert '<a href="https://example.com/a?b=1&amp;c=2" rel="noopener noreferrer" target="_blank">docs</a>' in html

    for attack in (
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "[x](javascript:alert(1))",
        '[x](https://e.com/" onmouseover="alert(1))',
        "`<b>`** <i>x</i> **",
        '[<img src=x>](https://e.com)',
    ):
        out = str(markdown.render(attack))
        assert "<script" not in out and "<img" not in out and "<i>" not in out and "<b>" not in out
        assert "javascript:" not in out.split("href")[-1] if "href" in out else True
        assert 'onmouseover="' not in out


def test_markdown_links_bare_addresses():
    from vibetrack.web import markdown

    def link(url):
        return f'<a href="{url}" rel="noopener noreferrer" target="_blank">{url}</a>'

    mr = "https://gitlab.com/acme/landing/-/merge_requests/55"
    assert link(mr) in str(markdown.render(f"MR: {mr}"))
    # sentence punctuation and brackets stay outside the link
    assert link(mr) + "." in str(markdown.render(f"See {mr}."))
    assert "(" + link(mr) + ")" in str(markdown.render(f"({mr})"))
    assert link(mr) + "</strong>" in str(markdown.render(f"**{mr}**"))
    assert link("https://e.com/a_(b)") in str(markdown.render("https://e.com/a_(b)"))
    assert link("https://e.com/?a=1&amp;b=2") in str(markdown.render("https://e.com/?a=1&b=2"))
    # inside a list item, and not twice inside a [text](url) link or a code span
    assert link(mr) in str(markdown.render(f"- {mr}"))
    out = str(markdown.render(f"[docs]({mr}) and `{mr}`"))
    assert out.count("<a ") == 1 and f"<code>{mr}</code>" in out
    # a quote ends the address; nothing can leave the attribute
    out = str(markdown.render('https://e.com/"onmouseover="alert(1)'))
    assert 'onmouseover="' not in out and link("https://e.com/") in out
    assert "<a" not in str(markdown.render("https:// nothing, http://."))


def test_blocked_run_is_shown_as_blocked_with_rendered_markdown(client, conn, data):
    run_id = store.run_now(conn, data["once"])
    conn.execute(
        "UPDATE runs SET status = 'ok', outcome = 'blocked', started_at = ?, finished_at = ?, "
        "summary = 'No access to **Ahrefs**.' WHERE id = ?", (db.now() - 5, db.now(), run_id))
    page = client.get(f"/tasks/{data['once']}").text
    assert "badge s-blocked" in page and "No access to <strong>Ahrefs</strong>." in page
    assert "badge s-blocked" in client.get("/tasks").text
    assert "badge s-blocked" in client.get(f"/runs/{run_id}").text


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def test_task_is_created_with_a_pasted_screenshot_and_a_file(client, conn, token, data):
    from vibetrack import attachments

    response = client.post(
        "/tasks",
        data={"_token": token, "kind": "once", "project_id": str(data["project"]),
              "title": "Fix the header", "prompt": "see the screenshot"},
        files=[("files", ("screenshot-101500.png", PNG, "image/png")),
               ("files", ("../../evil<b>.html", b"<script>alert(1)</script>", "text/html"))],
        follow_redirects=False,
    )
    assert response.status_code == 303
    task_id = int(response.headers["location"].rsplit("/", 1)[1])
    shot, page_file = attachments.rows(conn, task_id)
    assert shot["mime"] == "image/png" and page_file["mime"] is None
    assert page_file["name"] == "evil_b_.html"
    for row in (shot, page_file):
        path = attachments.file_path(row).resolve()
        assert path.is_file() and path.parent == attachments.root().resolve()

    page = client.get(f"/tasks/{task_id}").text
    assert f'<img src="/attachments/{shot["id"]}/screenshot-101500.png"' in page and "evil_b_.html" in page
    assert "<b>" not in page.split('id="attachments"')[1].split("</section>")[0]

    image = client.get(f"/attachments/{shot['id']}/screenshot-101500.png")
    assert image.status_code == 200 and image.headers["content-type"] == "image/png" and image.content == PNG
    download = client.get(f"/attachments/{page_file['id']}/x")
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.headers["x-content-type-options"] == "nosniff"
    assert client.get("/attachments/99999/x").status_code == 404


def test_attachments_are_added_removed_and_cleaned_up(client, conn, token, data):
    from vibetrack import attachments

    once = data["once"]
    refused = client.post(f"/tasks/{once}/attachments", files=[("files", ("a.png", PNG, "image/png"))])
    assert refused.status_code == 403 and attachments.rows(conn, once) == []

    too_big = client.post(
        f"/tasks/{once}/attachments", data={"_token": token},
        files=[("files", ("big.bin", b"x" * (attachments.MAX_BYTES + 1), "application/octet-stream"))],
        headers={"HX-Request": "true"},
    )
    assert too_big.status_code == 422 and "larger than" in too_big.text and attachments.rows(conn, once) == []

    added = client.post(f"/tasks/{once}/attachments", data={"_token": token},
                        files=[("files", ("a.png", PNG, "image/png"))], headers={"HX-Request": "true"})
    assert added.status_code == 200 and 'id="attachments"' in added.text and "a.png" in added.text
    (row,) = attachments.rows(conn, once)
    path = attachments.file_path(row)
    assert "1 attached" in client.get("/tasks").text

    removed = client.post(f"/attachments/{row['id']}/delete", data={"_token": token}, headers={"HX-Request": "true"})
    assert removed.status_code == 200 and not path.exists() and attachments.rows(conn, once) == []

    store.add_attachment(conn, once, "b.txt", b"notes")
    (row,) = attachments.rows(conn, once)
    path = attachments.file_path(row)
    assert path.is_file()
    store.delete_task(conn, once)
    assert not path.exists()


def test_new_task_with_an_oversized_file_is_not_created(client, conn, token, data):
    from vibetrack import attachments

    before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    response = client.post(
        "/tasks",
        data={"_token": token, "kind": "once", "project_id": str(data["project"]), "title": "t", "prompt": "p"},
        files=[("files", ("big.bin", b"x" * (attachments.MAX_BYTES + 1), "application/octet-stream"))],
    )
    assert response.status_code == 422 and "larger than" in response.text
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before


def test_edit_form_shows_and_saves_model_and_access(client, conn, token, data):
    once = data["once"]
    saved = client.post(f"/tasks/{once}", data={
        "_token": token, "project_id": str(data["project"]), "title": "Fix the footer", "prompt": "fix it",
        "model": "haiku", "permission_mode": "default", "tool_preset": ["web"], "allowed_tools": "Bash(git *)",
        "timeout_sec": "600",
    }, follow_redirects=False)
    assert saved.status_code == 303
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (once,)).fetchone()
    assert (row["model"], row["permission_mode"], row["timeout_sec"]) == ("haiku", "default", 600)
    assert row["allowed_tools"] == "WebSearch WebFetch Bash(git *)"

    form = client.get(f"/tasks/{once}/edit").text
    assert 'name="permission_mode" value="default" checked' in form
    assert 'name="permission_mode" value="auto" checked' not in form
    assert 'name="tool_preset" value="web" checked' in form
    assert 'name="model" value="haiku"' in form and 'value="Bash(git *)"' in form


def test_moving_cards_queues_and_unqueues_but_never_starts_a_run(client, conn, token, data):
    once = data["once"]
    move = lambda src, dst: client.post(f"/tasks/{once}/status", data={  # noqa: E731
        "_token": token, "ctx": "list", "from_status": src, "status": dst}, headers={"HX-Request": "true"})
    runs = lambda: conn.execute("SELECT count(*) FROM runs WHERE task_id = ?", (once,)).fetchone()[0]  # noqa: E731
    before = runs()
    assert "Autopilot" not in client.get("/tasks").text
    assert client.post("/settings/autopilot", data={"_token": token, "on": "1"}).status_code in (404, 405)

    assert move("todo", "backlog").status_code == 200
    assert taskqueue.claim(conn, workers=5) == [] and runs() == before  # Backlog: agents leave it alone
    assert move("backlog", "todo").status_code == 200
    assert runs() == before  # the move itself starts nothing...
    (taken,) = taskqueue.claim(conn, workers=5)  # ...the scheduler's next tick does
    assert conn.execute("SELECT task_id, status FROM runs WHERE id = ?", (taken,)).fetchone()[:] == (once, "queued")
    assert store.get_task(conn, once)["status"] == "in_progress"


def test_to_do_back_to_backlog_leaves_a_started_run_alone(client, conn, token, data):
    once = data["once"]
    run_id = db.queue_run(conn, once, "manual")
    response = client.post(f"/tasks/{once}/status", data={
        "_token": token, "ctx": "list", "from_status": "todo", "status": "backlog"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert store.get_task(conn, once)["status"] == "backlog"
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0] == "queued"


def test_closed_lane_is_short_and_the_closed_list_has_every_task(client, conn, data):
    project = data["project"]
    from vibetrack.web import views
    ids = [store.create_task(conn, project, f"Finished {n}", "p") for n in range(views.CLOSED_PAGE + 5)]
    for task_id in ids:
        store.set_status(conn, task_id, "done")
    board = client.get("/tasks").text
    lane = board.split('data-lane="done"', 1)[1].split("</section>", 1)[0]
    assert lane.count('class="task-card"') == views.CLOSED_LIMIT
    assert f'href="/closed/done">See all {len(ids)} done' in lane
    first = client.get("/closed/done")
    assert first.status_code == 200 and first.text.count("<tr>") == views.CLOSED_PAGE + 1  # + header row
    assert "Page 1 of 2" in first.text and "page=2" in first.text
    second = client.get("/closed/done?page=2").text
    assert second.count("<tr>") == 5 + 1 and "Page 2 of 2" in second
    assert client.get("/closed/done?page=99").status_code == 200
    assert client.get("/closed/todo").status_code == 404
    assert client.get("/closed/canceled").status_code == 200


def test_closed_list_escapes_titles(client, conn, data):
    project = data["project"]
    task_id = store.create_task(conn, project, "<script>alert(1)</script>", "p")
    store.set_status(conn, task_id, "done")
    html = client.get("/closed/done").text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


# ------------------------------------------- subtasks and dependencies


def lane(html, status):
    """The cards of one board lane, as the order of their task ids."""
    start = html.index(f'id="grp-{status}"')
    end = html.find('id="grp-', start + 1)
    return [int(i) for i in re.findall(r'id="ot-(\d+)"', html[start:end if end > 0 else None])]


def test_a_subtask_is_added_from_its_parents_page(client, conn, token, data):
    parent = data["once"]
    page = client.get(f"/tasks/{parent}").text
    assert f'href="/tasks/new?kind=once&amp;parent={parent}"' in page and "Add subtask" in page
    form = client.get(f"/tasks/new?kind=recurring&parent={parent}").text
    assert '<input type="hidden" name="kind" value="once">' in form
    assert f'name="parent" value="SITE-{parent}"' in form
    response = client.post("/tasks", data={
        "_token": token, "kind": "once", "project_id": str(data["project"]), "title": "Part one",
        "prompt": "do part one", "parent": f"SITE-{parent}", "priority": "1", "due": "2030-06-01",
        "depends_on": "", "timeout_sec": "1800",
    }, follow_redirects=False)
    assert response.status_code == 303
    # back on the parent's page, where the new subtask is listed
    assert response.headers["location"] == f"/tasks/{parent}"
    sub = conn.execute("SELECT * FROM tasks WHERE title = 'Part one'").fetchone()
    assert (sub["parent_id"], sub["priority"], sub["status"]) == (parent, 1, "todo")
    assert store.due_label(sub["due_at"]) == "2030-06-01"
    page = client.get(f"/tasks/{parent}").text
    assert "0 of 1 done" in page and '<progress class="subtasks-progress" max="1" value="0"' in page
    store.set_status(conn, sub["id"], "done")
    assert "1 of 1 done" in client.get(f"/tasks/{parent}").text
    child = client.get(f"/tasks/{sub['id']}").text
    assert f'Subtask of <a href="/tasks/{parent}">SITE-{parent}</a>' in child
    assert '<span class="prio prio-1">P1</span>' in child
    # the edit form shows what was saved
    edit = client.get(f"/tasks/{sub['id']}/edit").text
    assert 'value="2030-06-01"' in edit and f'value="SITE-{parent}"' in edit
    assert '<option value="1" selected>' in edit


def test_the_subtasks_list_follows_new_subtasks(client, conn, data):
    parent = data["once"]
    page = client.get(f"/tasks/{parent}").text
    assert f'hx-get="/partials/tasks/{parent}/subtasks?v=' in page and "No subtasks" in page
    version = re.search(r"/subtasks\?v=(\w+)", page).group(1)
    # nothing changed: the poll answers 204
    assert client.get(f"/partials/tasks/{parent}/subtasks?v={version}").status_code == 204
    sub = store.create_task(conn, data["project"], "Late part", "p", parent_id=parent)
    fresh = client.get(f"/partials/tasks/{parent}/subtasks?v={version}")
    assert fresh.status_code == 200 and "Late part" in fresh.text and f'href="/tasks/{sub}"' in fresh.text
    assert client.get("/partials/tasks/999999/subtasks").status_code == 404


def test_priority_and_due_date_share_the_editor_controls_style(client, data):
    css = (Path(__file__).parent.parent / "src" / "vibetrack" / "web" / "static" / "app.css").read_text()
    # the two are .task-choice controls like Project and Assignee; a rule that resets
    # `appearance` on them would bring back the browser's own menu
    assert '.plan-fields :is(select' not in css and '.field.bad .task-choice :is(select, input[type="date"])' in css
    form = client.get("/tasks/new?kind=once").text
    assert 'class="field-row plan-fields"' in form and 'name="due" type="date"' in form


def test_a_parent_cycle_from_the_form_comes_back_with_the_error(client, conn, token, data):
    parent = data["once"]
    sub = store.create_task(conn, data["project"], "Sub", "p", parent_id=parent)
    response = client.post(f"/tasks/{parent}", data={
        "_token": token, "project_id": str(data["project"]), "title": "Fix the footer", "prompt": "fix it",
        "parent": f"SITE-{sub}", "priority": "2", "due": "", "timeout_sec": "1800",
    })
    assert response.status_code == 422
    assert 'id="e-parent_id"' in response.text and "cycle" in response.text
    assert f'value="SITE-{sub}"' in response.text
    assert store.get_task(conn, parent)["parent_id"] is None
    bad = client.post("/tasks", data={
        "_token": token, "kind": "once", "project_id": str(data["project"]), "title": "Late",
        "prompt": "p", "due": "someday", "depends_on": "SITE-999", "timeout_sec": "1800",
    })
    assert bad.status_code == 422 and 'id="e-depends_on"' in bad.text and "no task SITE-999" in bad.text
    assert conn.execute("SELECT count(*) FROM tasks WHERE title = 'Late'").fetchone()[0] == 0


def test_dependencies_are_added_and_removed_on_the_task_page(client, conn, token, data):
    once = data["once"]
    first = store.create_task(conn, data["project"], "First", "p", status="backlog")
    response = client.post(f"/tasks/{once}/deps", data={"depends_on": f"SITE-{first}"}, headers=htmx(token))
    assert response.status_code == 200 and 'id="task-deps"' in response.text
    assert f"Waits for <a href=\"/tasks/{first}\">SITE-{first}</a>" in response.text
    assert [r["id"] for r in store.dependencies(conn, once)] == [first]
    # the cycle is refused with a message that says why
    cycle = client.post(f"/tasks/{first}/deps", data={"depends_on": str(once)}, headers=htmx(token))
    assert cycle.status_code == 422 and cycle.headers["HX-Retarget"] == "#flash"
    assert f"cycle of dependencies: SITE-{first} → SITE-{once} → SITE-{first}" in cycle.text
    # the card says what it waits for; Run is refused
    board = client.get("/tasks").text
    assert f"Waits: SITE-{first}" in board
    store.set_status(conn, once, "backlog")
    assert f"Waits for SITE-{first}" in client.get("/tasks").text
    run = client.post(f"/tasks/{once}/run", data={}, headers=htmx(token))
    assert run.status_code == 422 and f"waits for SITE-{first}" in run.text
    assert "Blocks" in client.get(f"/tasks/{first}").text
    removed = client.post(f"/tasks/{once}/deps/{first}/delete", data={}, headers=htmx(token))
    assert removed.status_code == 200 and "No dependencies" in removed.text
    assert store.dependencies(conn, once) == []


def test_creating_an_active_task_that_waits_is_refused(client, conn, token, data):
    response = client.post("/tasks", data={
        "_token": token, "kind": "once", "project_id": str(data["project"]), "title": "Now",
        "prompt": "p", "start_active": "1", "depends_on": f"SITE-{data['once']}", "timeout_sec": "1800",
    })
    assert response.status_code == 422 and f"waits for SITE-{data['once']}" in response.text
    assert conn.execute("SELECT count(*) FROM tasks WHERE title = 'Now'").fetchone()[0] == 0


def test_board_sorts_by_priority_and_marks_overdue_tasks(client, conn, data):
    project = data["project"]
    old = store.create_task(conn, project, "Old normal", "p", status="backlog")
    low = store.create_task(conn, project, "Low", "p", status="backlog", priority=3)
    new = store.create_task(conn, project, "New normal", "p", status="backlog")
    urgent = store.create_task(conn, project, "Urgent", "p", status="backlog", priority="P0")
    conn.execute("UPDATE tasks SET updated_at = id")
    board = client.get("/tasks").text
    # most urgent first; within a priority the old order (newest first)
    assert lane(board, "backlog") == [urgent, new, old, low]
    queued = store.create_task(conn, project, "Queued urgent", "p", priority=0)
    assert lane(client.get("/tasks").text, "todo") == [queued, data["once"]]

    store.update_task(conn, old, due_at=db.now() - 3600)
    store.update_task(conn, new, due_at="2999-01-01")
    board = client.get("/tasks").text
    assert f'class="task-card is-overdue" id="ot-{old}"' in board
    assert f'class="task-card" id="ot-{new}"' in board
    assert '<span class="due overdue"' in board and "Overdue · " in board
    assert 'title="Due 2999-01-01">2999-01-01</span>' in board
    assert '<span class="prio prio-0" title="Priority">P0</span>' in board
    # a closed task is no longer overdue
    store.set_status(conn, old, "done")
    assert "is-overdue" not in client.get("/tasks").text


def test_board_can_show_only_top_level_tasks(client, conn, token, data):
    parent = data["once"]
    sub = store.create_task(conn, data["project"], "Sub", "p", parent_id=parent)
    board = client.get("/tasks").text
    assert f'id="ot-{sub}"' in board and f'Subtask of <a href="/tasks/{parent}">SITE-{parent}</a>' in board
    assert '<span class="card-subtasks" title="0 of 1 subtasks done">0/1' in board
    assert 'href="/tasks?top=1"' in board and 'aria-pressed="false"' in board
    top = client.get("/tasks?top=1").text
    assert f'id="ot-{sub}"' not in top and f'id="ot-{parent}"' in top
    assert 'aria-pressed="true"' in top and "/partials/tasks/board?top=1" in top
    assert f'id="ot-{sub}"' not in client.get("/partials/tasks/board?top=1").text
    # the switch keeps the filter, and so does a card moved on the filtered board
    switched = client.get("/partials/tasks/switch?project=SITE&top=1").text
    assert f'id="ot-{sub}"' not in switched and 'href="/tasks?project=SITE"' in switched
    moved = client.post(f"/tasks/{parent}/status", data={
        "ctx": "list", "project": "", "top": "1", "from_status": "todo", "status": "backlog",
    }, headers=htmx(token))
    assert moved.status_code == 200 and f'id="ot-{sub}"' not in moved.text


# -------------------------------------------------- review: new actions


@pytest.mark.parametrize("action", ["close-empty", "send-back", "accept"])
def test_the_review_actions_need_the_token_and_know_unknown_tasks(client, token, action):
    assert client.post(f"/tasks/1/{action}", data={}, follow_redirects=False).status_code in (400, 401, 403)
    assert client.post(f"/tasks/999/{action}", data={"_token": token}, follow_redirects=False).status_code == 404


def test_a_blocked_run_shows_orange_in_review(client, conn, home):
    folder = home / "plain"
    folder.mkdir()
    project = plain_project(conn, "Site", "SITE", [str(folder)])
    task = store.create_task(conn, project, "Stuck", "BLOCKED please")
    store.set_status(conn, task, "review")
    run = db.queue_run(conn, task, "manual")
    conn.execute("UPDATE runs SET status = 'ok', outcome = 'blocked', summary = 'No access.' WHERE id = ?", (run,))
    page = client.get(f"/tasks/{task}").text
    assert "st-blocked" in page and "The agent could not finish" in page
    assert "Accept (merge)" not in page  # no worktree, no changes block


# ------------------------------------------------ numbers inside a project


def second_project(conn, home):
    folder = home / "land"
    folder.mkdir()
    return plain_project(conn, "Landing", "LAND", [str(folder)])


def test_pages_show_the_number_inside_the_project_not_the_global_id(client, conn, home, data):
    land = second_project(conn, home)
    parent = store.create_task(conn, land, "Landing hero", "p")
    child = store.create_task(conn, land, "Hero image", "p", parent_id=parent)
    assert (parent, child) == (data["once"] + 1, data["once"] + 2) and parent != 1
    page = client.get(f"/tasks/{parent}").text  # URLs stay on the global id
    assert 'class="ref">LAND-1<' in page and f"LAND-{parent}" not in page
    sub = client.get(f"/tasks/{child}").text
    assert 'class="ref">LAND-2<' in sub
    assert f'Subtask of <a href="/tasks/{parent}">LAND-1</a>' in sub
    assert f'<a class="plan-ref" href="/tasks/{child}">LAND-2</a>' in page
    board = client.get("/tasks?project=LAND").text
    assert "LAND-1" in board and "LAND-2" in board and f"LAND-{child}" not in board
    assert f'Subtask of <a href="/tasks/{parent}">LAND-1</a>' in board
    edit = client.get(f"/tasks/{child}/edit").text
    assert 'value="LAND-1"' in edit
    # the first project is untouched
    assert 'class="ref">SITE-2<' in client.get(f"/tasks/{data['once']}").text


def test_a_form_takes_the_new_and_the_old_ref(client, conn, token, home, data):
    land = second_project(conn, home)
    first = store.create_task(conn, land, "First", "p")
    second = store.create_task(conn, land, "Second", "p")
    base = {"_token": token, "kind": "once", "project_id": str(land), "prompt": "p",
            "priority": "2", "due": "", "timeout_sec": "1800"}
    # a ref, and a bare number in the project picked in the form
    for title, parent in (("By ref", "LAND-1"), ("By number", "1")):
        response = client.post("/tasks", data={**base, "title": title, "parent": parent, "depends_on": "LAND-2"},
                               follow_redirects=False)
        assert response.status_code == 303, (title, response.text[:300])
        row = conn.execute("SELECT * FROM tasks WHERE title = ?", (title,)).fetchone()
        assert row["parent_id"] == first, title
        assert store.dependencies(conn, row["id"])[0]["id"] == second
    assert conn.execute("SELECT number FROM tasks WHERE title = 'By number'").fetchone()["number"] == 4
    # LAND-3 is now the task numbered 3, not the old global id 3 (the number wins)
    assert store.task_id_by_ref(conn, f"LAND-{first}") != first
    refused = client.post("/tasks", data={**base, "title": "Bad", "parent": "", "depends_on": "SITE-77"})
    assert "SITE-77" in refused.text and conn.execute("SELECT 1 FROM tasks WHERE title = 'Bad'").fetchone() is None
    # the dependency box of a task page
    added = client.post(f"/tasks/{first}/deps", data={"_token": token, "depends_on": "LAND-2"}, follow_redirects=False)
    assert added.status_code in (200, 303)
    assert [store.ref_of(conn, d["id"]) for d in store.dependencies(conn, first)] == ["LAND-2"]


def test_home_and_run_pages_name_tasks_by_number(client, conn, home, data):
    land = second_project(conn, home)
    task = store.create_task(conn, land, "Waiting task", "p")
    run_id = store.run_now(conn, task)
    assert "LAND-1" in client.get("/").text
    assert "LAND-1" in client.get(f"/runs/{run_id}").text
    assert f"LAND-{task}" not in client.get(f"/runs/{run_id}").text


# ------------------------------------------------------- people as assignees


def test_people_are_added_and_edited_on_the_agents_page(client, conn, token):
    assert 'id="people"' not in client.get("/agents").text  # hidden while the owner is alone
    response = client.post("/people", data={"_token": token, "name": "Ann", "contact": "ann@example.com"},
                           follow_redirects=False)
    assert response.status_code == 303
    ann = conn.execute("SELECT * FROM actors WHERE kind = 'human' AND name = 'Ann'").fetchone()
    assert ann["contact"] == "ann@example.com" and response.headers["location"] == f"/agents#person-{ann['id']}"
    assert client.post(f"/people/{ann['id']}", data={"_token": token, "name": "Anna", "contact": ""},
                       follow_redirects=False).status_code == 303
    assert (actors.get(conn, ann["id"])["name"], actors.get(conn, ann["id"])["contact"]) == ("Anna", None)
    page = client.get("/agents").text  # a second person brings the section back
    assert 'id="people"' in page and 'value="You"' in page and "Owner" in page and 'value="Anna"' in page
    # bad input comes back as a clear message and changes nothing
    clash = client.post("/people", data={"_token": token, "name": "claude", "contact": ""})
    assert clash.status_code == 422 and "an agent named" in clash.text
    empty = client.post("/people", data={"_token": token, "name": " ", "contact": ""})
    assert empty.status_code == 422 and "name is empty" in empty.text
    assert conn.execute("SELECT count(*) FROM actors WHERE kind = 'human'").fetchone()[0] == 2
    # an agent's actor is not a person; no token, no change
    agent_actor = conn.execute("SELECT actor_id FROM agents").fetchone()[0]
    assert client.post(f"/people/{agent_actor}", data={"_token": token, "name": "X"}).status_code == 404
    assert client.post("/people", data={"name": "Eve"}).status_code == 403


def test_a_task_is_assigned_to_a_person_from_the_form_and_shown_as_one(client, conn, token, data):
    ann = store.create_person(conn, "Ann", "ann@example.com")
    claude_actor = conn.execute("SELECT actor_id FROM agents WHERE is_default = 1").fetchone()[0]
    form = client.get("/tasks/new?kind=once&project=SITE").text
    # the picker offers agents and people in two groups, the project's agent picked
    picker = form[form.index('name="assignee_id"'):]
    picker = picker[:picker.index("</select>")]
    assert '<optgroup label="Agents">' in picker and '<optgroup label="People">' in picker
    assert f'<option value="{claude_actor}" selected>Claude · General</option>' in picker
    assert f'<option value="{ann}">Ann · ann@example.com</option>' in picker
    assert picker.index("Claude") < picker.index("People") < picker.index("Ann")

    response = client.post("/tasks", data={
        "_token": token, "kind": "once", "project_id": str(data["project"]), "title": "Call the client",
        "prompt": "Ask about the copy.", "assignee_id": str(ann), "timeout_sec": "1800", "permission_mode": "auto",
    }, follow_redirects=False)
    assert response.status_code == 303
    task = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchone()
    assert (task["assignee_id"], task["agent_id"], task["status"]) == (ann, None, "todo")
    assert f'<option value="{ann}" selected>Ann' in client.get(f"/tasks/{task['id']}/edit").text

    # the board card shows the person, told apart from an agent
    board = client.get("/tasks").text
    card = board[board.index(f'id="ot-{task["id"]}"'):]
    card = card[:card.index("</article>")]
    assert 'class="card-agent is-human"' in card and "Person: Ann" in card and "agent-face sm tag-human is-human" in card
    assert "Assigned to Ann: moves by hand" in card
    # the task page: the person on the side card, Run turned off with the reason, no "Send to agent"
    page = client.get(f"/tasks/{task['id']}").text
    assert "<strong>Ann</strong>" in page and "Person · ann@example.com" in page
    run = page[page.index(f'id="run-runbox-{task["id"]}"'):]
    assert run[:run.index(">")].count("disabled") == 1 and "Assigned to Ann, a person: no agent runs it" in page
    assert 'value="agent"' not in page
    refused = client.post(f"/tasks/{task['id']}/run", data={"_token": token})
    assert refused.status_code == 422 and "assigned to Ann, a person" in refused.text
    # moving it by hand starts nothing
    moved = client.post(f"/tasks/{task['id']}/status", data={"_token": token, "status": "in_progress"},
                        follow_redirects=False)
    assert moved.status_code == 303 and store.get_task(conn, task["id"])["status"] == "in_progress"
    assert not store.has_active_run(conn, task["id"])

    # back on an agent from the side card: agent_id follows and Run works again
    backend = store.create_agent(conn, "Backend")
    backend_actor = store.get_agent(conn, backend)["actor_id"]
    switched = client.post(f"/tasks/{task['id']}/agent", data={"assignee_id": str(backend_actor)},
                           headers=htmx(token))
    assert switched.status_code == 200 and "Backend" in switched.text and "Person ·" not in switched.text
    row = store.get_task(conn, task["id"])
    assert (row["assignee_id"], row["agent_id"]) == (backend_actor, backend)
    assert 'class="card-agent"' in client.get("/tasks").text and "is-human" not in client.get("/tasks").text
    assert client.post(f"/tasks/{task['id']}/run", data={"_token": token},
                       follow_redirects=False).status_code == 303
    assert store.has_active_run(conn, task["id"])


def test_a_person_started_from_the_new_task_form_goes_straight_to_in_progress(client, conn, token, data):
    ann = store.create_person(conn, "Ann")
    response = client.post("/tasks", data={
        "_token": token, "kind": "once", "project_id": str(data["project"]), "title": "Review copy",
        "prompt": "p", "assignee_id": str(ann), "start_active": "1", "timeout_sec": "1800",
        "permission_mode": "auto",
    }, follow_redirects=False)
    assert response.status_code == 303
    task = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchone()
    assert task["status"] == "in_progress" and not store.has_active_run(conn, task["id"])
    # a recurring task cannot go to a person: the form says why
    bad = client.post("/tasks", data={
        "_token": token, "kind": "recurring", "project_id": str(data["project"]), "title": "Nightly",
        "prompt": "p", "schedule": "daily 09:00", "assignee_id": str(ann), "timeout_sec": "1800",
        "permission_mode": "auto",
    })
    assert bad.status_code == 422 and "a recurring task is run by an agent" in bad.text


# ------------------------------------------------- escalation: agent and project forms


def test_agent_form_picks_who_hears_about_blocked_tasks(client, conn, token):
    ann = store.create_person(conn, "Ann")
    helper = store.create_agent(conn, "Helper")
    helper_actor = actors.of_agent(conn, helper)
    page = client.get("/agents/new?blank=1").text
    assert 'name="escalate_to"' in page and "Ann (person)" in page and "Helper (agent)" in page
    assert "The project&#39;s choice, else the owner (You)" in page or "else the owner (You)" in page
    response = client.post("/agents", data={"_token": token, "name": "Writer", "permission_mode": "auto",
                                            "escalate_to": str(ann)}, follow_redirects=False)
    assert response.status_code == 303
    writer = store.find_agent(conn, "Writer")
    assert writer["escalate_to"] == ann
    edit = client.get(f"/agents/{writer['id']}/edit").text
    assert f'<option value="{ann}" selected>Ann (person)</option>' in edit
    assert "Writer (agent)" not in edit  # an agent cannot escalate to itself
    # an agent can name another agent
    client.post(f"/agents/{writer['id']}", data={"_token": token, "name": "Writer", "permission_mode": "auto",
                                                 "escalate_to": str(helper_actor)}, follow_redirects=False)
    assert agents_escalate(conn, writer["id"]) == helper_actor
    # a form without the picker (an older page) leaves it alone; an empty choice clears it
    client.post(f"/agents/{writer['id']}", data={"_token": token, "name": "Writer", "permission_mode": "auto"},
                follow_redirects=False)
    assert agents_escalate(conn, writer["id"]) == helper_actor
    client.post(f"/agents/{writer['id']}", data={"_token": token, "name": "Writer", "permission_mode": "auto",
                                                 "escalate_to": ""}, follow_redirects=False)
    assert agents_escalate(conn, writer["id"]) is None


def agents_escalate(conn, agent_id):
    return conn.execute("SELECT escalate_to FROM agents WHERE id = ?", (agent_id,)).fetchone()[0]


def test_agent_form_refuses_an_unknown_escalation_and_keeps_the_values(client, conn, token):
    for bad in ("99999", "nobody"):
        response = client.post("/agents", data={"_token": token, "name": "Writer", "permission_mode": "auto",
                                                "escalate_to": bad})
        assert response.status_code == 422 and 'value="Writer"' in response.text
        assert "pick another" in response.text or "pick a person or an agent" in response.text
    assert conn.execute("SELECT count(*) FROM agents WHERE name = 'Writer'").fetchone()[0] == 0


def test_project_edit_page_saves_who_hears_about_blocked_tasks(client, conn, token, data):
    pid = data["project"]
    ann = store.create_person(conn, "Ann")
    edit_url = f"/projects/{pid}/edit"
    page = client.get(edit_url).text
    assert 'id="project-edit-escalate"' in page and "Ann (person)" in page and "The owner (You)" in page
    response = client.post(f"/projects/{pid}/escalate", data={"escalate_to": str(ann), "next": edit_url},
                           headers=htmx(token))
    assert response.status_code == 200 and "Escalation saved." in response.text
    assert f'<option value="{ann}" selected>' in response.text and 'id="project-edit-name"' not in response.text
    assert conn.execute("SELECT escalate_to FROM projects WHERE id = ?", (pid,)).fetchone()[0] == ann
    response = client.post(f"/projects/{pid}/escalate", data={"escalate_to": "99999", "next": edit_url},
                           headers=htmx(token))
    assert response.status_code == 422 and response.headers["HX-Retarget"] == "#project-escalate-status"
    assert conn.execute("SELECT escalate_to FROM projects WHERE id = ?", (pid,)).fetchone()[0] == ann
    # empty: back to the owner
    client.post(f"/projects/{pid}/escalate", data={"escalate_to": "", "next": edit_url}, headers=htmx(token))
    assert conn.execute("SELECT escalate_to FROM projects WHERE id = ?", (pid,)).fetchone()[0] is None
    assert client.post("/projects/999999/escalate", data={"escalate_to": "", "next": "/projects/999999/edit"},
                       headers=htmx(token)).status_code == 404
    # guarded like every other post
    assert client.post(f"/projects/{pid}/escalate", data={"escalate_to": str(ann)},
                       headers={"Origin": "http://evil.example"}).status_code == 403


def test_blocked_has_its_own_column_and_badge_on_the_board(client, conn, token, data):
    task = data["once"]
    conn.execute("UPDATE tasks SET status = 'blocked', blocked_reason = 'Need the key' WHERE id = ?", (task,))
    page = client.get("/tasks").text
    lane = page.split('data-lane="blocked"', 1)[1].split("</section>", 1)[0]
    assert f'id="ot-{task}"' in lane and "Need the key" in lane and "Escalated to" in lane and "You" in lane
    assert "is-blocked" in lane and 'lane-blocked' in page
    # the other columns do not show it, and the status picker offers Blocked
    assert f'id="ot-{task}"' not in page.split('data-lane="review"', 1)[1].split("</section>", 1)[0]
    assert 'value="blocked"' in client.get(f"/tasks/{task}").text
    # the project card on Projects counts it as open work
    assert client.get("/projects").status_code == 200
    # a board filtered to the project and the group poll still work
    assert client.get("/partials/tasks/blocked?project=SITE").status_code == 200
    assert client.get("/partials/tasks/nonsense").status_code == 404


# ------------------------------------------------------ who wrote a comment


def feed_notes(page: str) -> dict[str, str]:
    """The feed's notes of a task page: the body of each, keyed by its text."""
    return {m.group("body"): m.group("head") for m in re.finditer(
        r'<li class="(?P<head>ev ev-note[^"]*)">.*?<div class="body md"><p>(?P<body>[^<]*)</p>', page, re.S)}


def test_the_feed_names_every_author_from_its_actor(client, conn, data):
    once = data["once"]
    ann = store.create_person(conn, "Ann")
    claude = conn.execute("SELECT actor_id FROM agents WHERE is_default = 1").fetchone()[0]
    backend = store.create_agent(conn, "Backend")
    backend_actor = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (backend,)).fetchone()[0]
    store.add_comment(conn, once, "from ann", ann)
    store.add_comment(conn, once, "from a terminal", claude, "0f6c2a1e-7d3b-4c55")
    store.add_comment(conn, once, "from the backend agent", backend_actor)
    store.add_comment(conn, once, "from vibetrack", actors.system_id(conn))
    gone = store.add_comment(conn, once, "from a deleted one", backend_actor)
    conn.execute("UPDATE comments SET actor_id = NULL, author = 'Old name' WHERE id = ?", (gone,))
    page = client.get(f"/tasks/{once}").text
    notes = feed_notes(page)
    assert "by-claude" not in notes["from ann"] and ">Ann</span>" in page
    assert "by-claude" in notes["from a terminal"] and "by-claude" in notes["from the backend agent"]
    assert "by-claude" not in notes["from vibetrack"] and ">VibeTrack</span>" in page
    # an agent's note keeps the session's signature; without a session it names the agent
    assert 'class="who-claude"' in page and "claude --resume 0f6c2a1e-7d3b-4c55" in page
    assert ">Backend</span>" in page
    # a comment whose author is gone is still signed with what it was written under, as a person's
    assert "by-claude" not in notes["from a deleted one"] and ">Old name</span>" in page


def test_a_comment_form_note_is_signed_by_the_owner(client, conn, token, data):
    response = client.post(f"/tasks/{data['once']}/comments", data={"_token": token, "body": "hello", "send": "note"},
                           headers={"HX-Request": "true"})
    assert response.status_code == 200
    comment = conn.execute("SELECT * FROM comments WHERE body = 'hello'").fetchone()
    assert (comment["actor_id"], comment["author"]) == (actors.owner_id(conn), "You")
    assert ">You</span>" in response.text


# ------------------------------------------------------------------ reviews


def to_review(conn, task_id):
    store.set_status(conn, task_id, "review")


def test_the_review_panel_has_approve_and_request_changes(client, conn, data, token):
    once = data["once"]
    to_review(conn, once)
    page = client.get(f"/tasks/{once}").text
    panel = page.split('id="review"', 1)[1].split("</section>", 1)[0]
    assert 'name="verdict" value="approve"' in panel and ">Approve<" in panel.replace("\n", "").replace("  ", "")
    assert 'value="changes"' in panel and "Request changes" in panel
    assert "Reviewer: <strong>You</strong>" in panel


def test_approve_button_records_the_verdict_and_closes_the_task(client, conn, data, token):
    once = data["once"]
    to_review(conn, once)
    response = client.post(f"/tasks/{once}/review", data={"_token": token, "verdict": "approve", "body": "Nice"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (once,)).fetchone()[0] == "done"
    row = conn.execute("SELECT verdict, body, reviewer_name FROM reviews WHERE task_id = ?", (once,)).fetchone()
    assert tuple(row) == ("approve", "Nice", "You")


def test_request_changes_needs_a_text_and_returns_the_task(client, conn, data, token):
    once = data["once"]
    to_review(conn, once)
    refused = client.post(f"/tasks/{once}/review", data={"_token": token, "verdict": "request_changes", "body": " "},
                          headers={"HX-Request": "true"})
    assert refused.status_code == 422 and "needs a text" in refused.text
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (once,)).fetchone()[0] == "review"
    ok = client.post(f"/tasks/{once}/comments", data={"_token": token, "send": "changes", "body": "Fix the <b>nav</b>"},
                     headers={"HX-Request": "true"})
    assert ok.status_code == 200 and ok.headers["HX-Redirect"] == f"/tasks/{once}"
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (once,)).fetchone()[0] == "in_progress"
    run = conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC", (once,)).fetchone()
    assert run["status"] == "queued" and run["message"] == "Fix the <b>nav</b>"


def test_verdicts_show_in_the_feed_and_are_escaped(client, conn, data, token):
    once = data["once"]
    to_review(conn, once)
    store.submit_review(conn, once, "request_changes", "Please <i>redo</i> it")
    conn.execute("UPDATE runs SET status = 'ok' WHERE task_id = ?", (once,))
    to_review(conn, once)
    store.submit_review(conn, once, "approve", "Good now")
    page = client.get(f"/tasks/{once}").text
    feed = page.split('id="feed"', 1)[1]
    assert "Changes requested" in feed and "Approved" in feed and "Good now" in feed
    assert "&lt;i&gt;redo&lt;/i&gt;" in feed and "<i>redo</i>" not in feed
    assert feed.index("Good now") < feed.index("redo")  # newest first


def test_the_reviewer_is_shown_picked_and_saved_from_the_task_page_and_the_form(client, conn, data, token):
    once = data["once"]
    ann = store.create_person(conn, "Ann")
    page = client.get(f"/tasks/{once}").text
    assert 'id="task-reviewer"' in page and "default: the owner" in page
    saved = client.post(f"/tasks/{once}/reviewer", data={"_token": token, "reviewer_id": str(ann)},
                        headers={"HX-Request": "true"})
    assert saved.status_code == 200 and "Ann" in saved.text and "picked for this task" in saved.text
    assert conn.execute("SELECT reviewer_id FROM tasks WHERE id = ?", (once,)).fetchone()[0] == ann
    bad = client.post(f"/tasks/{once}/reviewer", data={"_token": token, "reviewer_id": "999"},
                      headers={"HX-Request": "true"})
    assert bad.status_code == 422
    edit = client.get(f"/tasks/{once}/edit").text
    assert 'name="reviewer_id"' in edit and f'value="{ann}" selected' in edit
    # the form saves it, and the board card names the reviewer while the task is in progress
    client.post(f"/tasks/{once}", data={"_token": token, "project_id": str(data["project"]), "title": "Fix the footer",
                                         "prompt": "fix it", "reviewer_id": ""}, follow_redirects=False)
    assert conn.execute("SELECT reviewer_id FROM tasks WHERE id = ?", (once,)).fetchone()[0] is None
    store.set_task_reviewer(conn, once, ann)
    store.set_status(conn, once, "review")
    assert "Review: Ann" in client.get("/tasks").text


def test_the_project_reviewer_is_set_from_the_project_page(client, conn, data, token):
    ann = store.create_person(conn, "Ann")
    project = data["project"]
    assert 'id="project-edit-reviewer"' in client.get(f"/projects/{project}/edit").text
    saved = client.post(f"/projects/{project}/reviewer", data={
        "_token": token, "reviewer_id": str(ann), "next": f"/projects/{project}/edit"}, headers={"HX-Request": "true"})
    assert saved.status_code == 200 and "Reviewer saved." in saved.text
    assert conn.execute("SELECT reviewer_id FROM projects WHERE id = ?", (project,)).fetchone()[0] == ann
    # a task of the project is then reviewed by Ann; the owner's Home does not wait for it
    to_review(conn, data["once"])
    assert "Ann" in client.get(f"/tasks/{data['once']}").text


def test_home_lists_only_the_reviews_that_wait_for_the_owner(client, conn, data, token):
    from vibetrack.web import dashboard
    once = data["once"]
    to_review(conn, once)
    assert [i["task_id"] for i in dashboard.waiting_review(conn)] == [once]
    store.set_task_reviewer(conn, once, store.create_person(conn, "Ann"))
    assert dashboard.waiting_review(conn) == []
    store.set_task_reviewer(conn, once, actors.owner(conn)["id"])
    assert [i["task_id"] for i in dashboard.waiting_review(conn)] == [once]


def test_a_person_s_task_in_review_can_be_approved_or_sent_back(client, conn, data, token):
    ann = store.create_person(conn, "Ann")
    once = data["once"]
    store.set_task_assignee(conn, once, ann)
    to_review(conn, once)
    page = client.get(f"/tasks/{once}").text
    assert "Request changes" in page and "Approve" in page
    client.post(f"/tasks/{once}/comments", data={"_token": token, "send": "changes", "body": "Again"},
                headers={"HX-Request": "true"})
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (once,)).fetchone()[0] == "in_progress"
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ? AND trigger != 'manual'", (once,)).fetchone()[0] == 0


def test_a_project_page_sets_the_time_limit_of_a_run(client, conn, data, token):
    project = conn.execute("SELECT id FROM projects").fetchone()["id"]
    edit = f"/projects/{project}/edit"
    page = client.get(edit).text
    assert "Time limit of a run" in page and 'name="run_timeout"' in page
    saved = client.post(f"/projects/{project}/timeout", data={"_token": token, "next": edit, "run_timeout": "120"},
                        headers={"HX-Request": "true"})
    assert saved.status_code == 200 and "Time limit saved." in saved.text and 'value="120"' in saved.text
    assert store.project_timeout(conn, project) == 7200
    refused = client.post(f"/projects/{project}/timeout", data={"_token": token, "next": edit, "run_timeout": "999"},
                          headers={"HX-Request": "true"})
    assert refused.status_code == 422 and "between 1 and 240 minutes" in refused.text
    # a new task made from the form with the field left blank takes the project's limit
    assert 'placeholder="Project limit"' in client.get("/tasks/new?kind=once").text


def test_a_finished_epic_shows_its_final_report_at_the_top(client, conn, repo):
    from vibetrack import actors, plans

    project = plain_project(conn, "Site", "SITE", [str(repo)])
    epic = store.create_task(conn, project, "Big feature", "do it")
    plans.set_epic(conn, epic, True)
    store.set_status(conn, epic, "in_progress")
    run_id = db.queue_run(conn, epic, "manual")
    conn.execute("UPDATE runs SET status = 'ok', outcome = 'done', summary = 'Plan ready: 2 subtasks.', "
                 "started_at = ?, finished_at = ? WHERE id = ?", (db.now() - 60, db.now() - 30, run_id))
    sub = store.create_task(conn, project, "Part", "part", parent_id=epic)
    store.set_status(conn, sub, "done")
    assert plans.settle_epics(conn) == [epic]
    with db.tx(conn):
        store.add_comment(conn, epic, "**Merge requests:** [backend!7](https://gitlab.example/mr/7)",
                          actors.system_id(conn))
    page = client.get(f"/tasks/{epic}").text
    panel = page[page.index('id="review"'):page.index("</section>", page.index('id="review"'))]
    assert "final report" in panel
    assert 'href="https://gitlab.example/mr/7"' in panel
    assert "Plan ready" not in panel


# ------------------------------------------------- what the review found


def test_no_template_has_an_inline_handler():
    """The Content-Security-Policy runs none, so a confirmation in one never asks."""
    from vibetrack.web.app import TEMPLATES

    assert [name for name, text in TEMPLATES.items() if re.search(r"<[^>]*\son[a-z]+\s*=", text)] == []


def test_the_task_form_asks_for_the_delivery_once(client, data):
    assert client.get(f"/tasks/new?project={data['project']}").text.count('name="delivery"') <= 3
    from vibetrack.web.app import TEMPLATES
    assert TEMPLATES["task_form.html"].count("delivery_field.html") == 1


@pytest.mark.parametrize("sent", [{"pid": "12x"}, {"task_id": ""}, {"own_pid": "²"}, {"own_folder": ""}])
def test_a_stop_button_with_a_bad_id_stops_nothing(client, token, monkeypatch, sent):
    from vibetrack import leftovers

    calls = []
    for name in ("stop", "stop_own", "stop_process", "stop_all"):
        monkeypatch.setattr(leftovers, name, lambda *a, **k: calls.append(1) or 0)
    assert client.post("/processes/stop", data={"_token": token, **sent}).status_code == 422 and not calls
    client.post("/processes/stop", data={"_token": token}, follow_redirects=False)
    assert len(calls) == 2


def edit(client, token, data, **more):
    files = more.pop("files", None)
    return client.post(f"/tasks/{data['once']}", files=files, follow_redirects=False, data={
        "_token": token, "project_id": str(data["project"]), "title": "New", "prompt": "p", "timeout_sec": "600", **more})


def test_a_refused_file_leaves_the_task_as_it_was(client, conn, token, data):
    before = store.get_task(conn, data["once"])["title"]
    assert edit(client, token, data, files={"files": ("empty.txt", b"")}).status_code == 422
    assert store.get_task(conn, data["once"])["title"] == before


def test_the_edit_form_keeps_the_time_of_a_due_date(client, conn, token, data):
    store.update_task(conn, data["once"], due_at="2030-05-01T14:30")
    due = store.get_task(conn, data["once"])["due_at"]
    assert edit(client, token, data, due="2030-05-01").status_code == 303
    assert store.get_task(conn, data["once"])["due_at"] == due
    edit(client, token, data, due="2030-05-02")
    assert store.due_label(store.get_task(conn, data["once"])["due_at"]) == "2030-05-02"


def test_a_project_deleted_meanwhile_gives_the_form_back(client, token, data):
    response = edit(client, token, data, project_id="9999", title="Typed text")
    assert response.status_code == 422 and "Typed text" in response.text


def test_a_stranger_gets_no_page_and_no_token_for_a_wrong_address(app, client, token):
    stranger = TestClient(app, base_url=BASE)
    response = stranger.get("/static/nope")
    assert response.status_code == 404 and token not in response.text and "<html" not in response.text
    assert "There is nothing at this address" in client.get("/nope").text


@pytest.mark.parametrize("path", ["/tasks/99999999999999999999", "/runs/99999999999999999999"])
def test_an_id_too_large_for_the_database_is_not_found(client, path):
    assert client.get(path).status_code == 404


def test_a_busy_database_does_not_hold_the_other_pages(app, client, monkeypatch):
    """The session is looked up off the event loop: one that waits holds only its own request."""
    import threading

    from vibetrack.web import app as web

    seen = []
    real = web.session_user
    monkeypatch.setattr(web, "session_user", lambda request: seen.append(threading.current_thread().name) or real(request))
    loop = []

    @app.get("/healthz-loop")
    async def on_loop():
        loop.append(threading.current_thread().name)
        return {}

    client.get("/healthz-loop")
    assert seen and loop and seen[0] != loop[0]


def test_usage_settings_are_saved_all_or_none(client, token):
    from vibetrack import settings

    before = settings.load()
    response = client.post("/settings/usage", data={"_token": token, "profile": "custom", "workers": "2",
                                                    "opus_share": "900"})
    assert response.status_code == 422 and settings.load() == before
