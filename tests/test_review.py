"""The Review step: a finished agent run waits for a person, who marks the
task done, leaves a note, or replies to the agent so it continues."""

import json
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from conftest import logged_in, plain_project

from vibetrack import actors, agents, db, mcp_server, runner, store, taskqueue
from vibetrack.web import dashboard, views
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
SESSION = "0b0e6f0e-1111-4222-8333-444455556666"
REVIEW = next(i for i, m in enumerate(db.MIGRATIONS) if isinstance(m, db.Rebuild))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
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
def repo(home):
    path = home / "repo"
    path.mkdir()
    return path


@pytest.fixture
def project(conn, repo):
    return plain_project(conn, "Site", "SITE", [str(repo)])


@pytest.fixture
def app(home):
    return create_app(PORT)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


def task_row(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def runs_of(conn, task_id):
    return conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()


def execute(run_id):
    return runner.execute(run_id, threading.Event(), runner.Registry())


def save_session(home, repo, session=SESSION):
    """Make `session` resumable from `repo`, where Claude Code keeps sessions."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(repo).resolve()))
    folder = home / "claude-config" / "projects" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text("{}\n")
    assert agents.session_exists(session, str(repo))


def in_review(conn, project, prompt="Write the word one", summary="Wrote one.", outcome="done",
              status="ok", session=SESSION, error=None):
    """A one-off task whose run ended and which waits in Review."""
    task_id = store.create_task(conn, project, "Write one", prompt)
    run_id = store.run_now(conn, task_id)
    conn.execute(
        "UPDATE runs SET status = ?, outcome = ?, summary = ?, error = ?, session_id = ?, "
        "started_at = ?, finished_at = ? WHERE id = ?",
        (status, outcome, summary, error, session, db.now() - 60, db.now() - 30, run_id),
    )
    conn.execute("UPDATE tasks SET status = 'review', claimed_session = ? WHERE id = ?", (session, task_id))
    return task_id, run_id


def same_agent(conn, run_id, agent_id):
    """The run was the agent's own: its session is continued only by that agent (store.resumable_session)."""
    conn.execute("UPDATE runs SET agent_id = ? WHERE id = ?", (agent_id, run_id))


def snapshot(conn):
    return [[tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("projects", "repos", "tasks", "runs", "comments", "attachments", "agents")]


# ---------------------------------------------------------------- migration


def build_old(path: Path) -> sqlite3.Connection:
    """A database at the version before the Review migration, with data in
    every table that references tasks."""
    old = sqlite3.connect(path, isolation_level=None)
    old.row_factory = sqlite3.Row
    old.execute("PRAGMA foreign_keys = ON")
    for script in db.MIGRATIONS[:REVIEW]:
        for statement in db.split_statements(script):
            old.execute(statement)
    old.execute(f"PRAGMA user_version = {REVIEW}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO repos (project_id, path, label) VALUES (1, '/x', 'backend')")
    old.execute("INSERT INTO agents (name, role, color, model, permission_mode, created_at, updated_at) "
                "VALUES ('Backend', 'Engineer', 3, 'haiku', 'acceptEdits', 1, 1)")
    for status in ("todo", "in_progress", "done", "canceled"):
        old.execute(
            "INSERT INTO tasks (project_id, repo_id, kind, title, prompt, status, model, allowed_tools, "
            "timeout_sec, max_budget_usd, created_at, updated_at, claimed_at, claimed_session, "
            "permission_mode, agent_id, use_browser) "
            "VALUES (1, 1, 'once', ?, 'p', ?, 'haiku', 'Read', 600, 1.5, 10, 20, 30, 'sess', 'default', 2, 1)",
            (f"t-{status}", status),
        )
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, schedule, enabled, next_run_at, retry_at, "
                "retry_attempt, created_at, updated_at) VALUES (1, 'recurring', 'r', 'p', 'daily 09:00', 0, 99, 98, 2, 1, 1)")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at, session_id, summary, agent_id) "
                "VALUES (1, 'manual', 'ok', 1, 'sess', 'did it', 2)")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (2, 'manual', 'failed', 1)")
    old.execute("INSERT INTO comments (task_id, run_id, author, body, created_at) VALUES (1, 1, 'you', 'hi', 1)")
    old.execute("INSERT INTO comments (task_id, author, body, created_at) VALUES (2, 'claude', 'yo', 1)")
    old.execute("INSERT INTO attachments (task_id, name, stored, size, created_at) VALUES (1, 'a.png', '1-a.png', 3, 1)")
    old.execute("INSERT INTO attachments (task_id, name, stored, size, created_at) VALUES (2, 'b.txt', '2-b.txt', 3, 1)")
    return old


def schema(conn, table):
    columns = [tuple(r) for r in conn.execute(f"PRAGMA table_xinfo({table})")]
    keys = sorted(tuple(r)[2:] for r in conn.execute(f"PRAGMA foreign_key_list({table})"))
    indexes = sorted((r["name"], r["unique"], r["origin"]) for r in conn.execute(f"PRAGMA index_list({table})"))
    return columns, keys, indexes


def test_the_owner_database_upgrades_with_every_row_and_reference(tmp_path):
    path = tmp_path / "old.db"
    old = build_old(path)
    before = {t: [tuple(r) for r in old.execute(f"SELECT * FROM {t} ORDER BY id")]
              for t in ("projects", "repos", "agents", "tasks", "runs", "comments", "attachments")}
    old_tasks = schema(old, "tasks")
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # turned back on
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # every row survives; the old tables only gain the new columns at the end
    for table, rows in before.items():
        after = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
        assert [row[:len(rows[0])] for row in after] == rows, table
    assert [r[0] for r in conn.execute("SELECT message FROM runs")] == [None, None]
    assert [r[0] for r in conn.execute("SELECT sent_run_id FROM comments")] == [None, None]
    assert [r[0] for r in conn.execute("SELECT skip_review FROM agents ORDER BY id")] == [0, 0]
    # tasks keeps every column, default, reference and index; only the CHECK changed
    columns, keys, indexes = schema(conn, "tasks")
    # later migrations add columns, the parent and assignee references and their indexes
    later_keys = [k for k in keys if k[1] in ("parent_id", "assignee_id", "reviewer_id")]
    later_indexes = [i for i in indexes if i[0] in ("tasks_by_parent", "tasks_by_number", "tasks_by_assignee")]
    assert columns[:len(old_tasks[0])] == old_tasks[0]
    assert sorted(set(keys) - set(later_keys)) == old_tasks[1]
    assert sorted(set(indexes) - set(later_indexes)) == old_tasks[2]
    assert [c[1] for c in columns[len(old_tasks[0]):]] == [
        "closed_at", "parent_id", "priority", "due_at", "number", "assignee_id", "is_epic", "reviewer_id", "blocked_reason", "repo_only",
        "delivery", "delivers"]
    assert sorted((k[0], k[2], k[4]) for k in later_keys) == [("actors", "id", "SET NULL"), ("actors", "id", "SET NULL"), ("tasks", "id", "SET NULL")]
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()[0]
    assert "'review'" in sql and "tasks_new" not in sql
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 'tasks_new'").fetchone()[0] == 0
    # child tables still point at tasks, with their cascades
    for child in ("runs", "comments", "attachments"):
        refs = [tuple(r) for r in conn.execute(f"PRAGMA foreign_key_list({child})") if r["table"] == "tasks"]
        assert refs and all(r[6] == "CASCADE" for r in refs), child

    # the new status works; anything else is still refused
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tasks SET status = 'bogus' WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                     "VALUES (99, 'once', 'x', 'p', 1, 1)")  # no such project
    uid = conn.execute("SELECT uid FROM tasks WHERE id = 1").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO tasks (uid, project_id, kind, title, prompt, created_at, updated_at) "
                     "VALUES (?, 1, 'once', 'x', 'p', 1, 1)", (uid,))
    # defaults of the rebuilt table
    new_id = conn.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                          "VALUES (1, 'once', 'x', 'p', 1, 1)").lastrowid
    fresh = task_row(conn, new_id)
    assert (fresh["status"], fresh["enabled"], fresh["timeout_sec"], fresh["permission_mode"],
            fresh["use_browser"], fresh["retry_attempt"]) == ("todo", 1, 1800, "auto", 0, 0)
    assert fresh["uid"] and fresh["uid"] != uid

    # cascades and SET NULL still work
    conn.execute("DELETE FROM runs WHERE id = 1")
    assert conn.execute("SELECT run_id FROM comments WHERE id = 1").fetchone()[0] is None
    conn.execute("DELETE FROM agents WHERE id = 2")
    assert conn.execute("SELECT count(*) FROM tasks WHERE agent_id IS NOT NULL").fetchone()[0] == 0
    conn.execute("DELETE FROM tasks WHERE id = 1")
    assert conn.execute("SELECT count(*) FROM comments WHERE task_id = 1").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM attachments WHERE task_id = 1").fetchone()[0] == 0
    conn.execute("DELETE FROM projects WHERE id = 1")
    for table in ("tasks", "runs", "comments", "attachments", "repos"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    conn.close()
    db.connect(path).close()  # opening again is a no-op


def test_a_fresh_database_has_the_same_tasks_table(tmp_path):
    path = tmp_path / "old.db"
    build_old(path).close()
    upgraded = db.connect(path)
    fresh = db.connect(tmp_path / "fresh.db")
    assert schema(fresh, "tasks") == schema(upgraded, "tasks")
    for table in ("runs", "comments", "agents"):
        assert schema(fresh, table) == schema(upgraded, table)
    assert fresh.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert fresh.execute("PRAGMA foreign_key_check").fetchall() == []
    fresh.execute("INSERT INTO projects (key, name, created_at) VALUES ('N', 'New', 1)")
    fresh.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
                  "VALUES (1, 'once', 't', 'p', 'review', 1, 1)")
    fresh.execute("INSERT INTO runs (task_id, trigger, queued_at, message) VALUES (1, 'manual', 1, 'reply')")
    fresh.execute("INSERT INTO comments (task_id, author, body, created_at, sent_run_id) VALUES (1, 'you', 'x', 1, 1)")
    fresh.execute("DELETE FROM runs")
    assert fresh.execute("SELECT sent_run_id FROM comments").fetchone()[0] is None
    fresh.execute("DELETE FROM tasks")
    assert fresh.execute("SELECT count(*) FROM comments").fetchone()[0] == 0
    upgraded.close()
    fresh.close()


def test_a_migration_that_breaks_a_reference_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    build_old(path).close()
    broken = db.Rebuild(db.MIGRATIONS[REVIEW] + "\nDELETE FROM projects WHERE id = 1;")
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS[:REVIEW], broken])
    with pytest.raises(sqlite3.IntegrityError, match="broke"):
        db.connect(path)
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == REVIEW
    assert check.execute("SELECT count(*) FROM tasks").fetchone()[0] == 5
    check.close()


# ------------------------------------------------------------------ runner


@pytest.mark.parametrize(("prompt", "status", "state", "column"), [
    ("VERDICT", "ok", None, "review"),
    ("BLOCKED", "ok", "blocked", "blocked"),  # the agent reported it cannot go on: Blocked, not Review
    ("FAIL", "failed", None, "review"),
])
def test_a_finished_run_puts_the_task_in_review(conn, project, prompt, status, state, column):
    task_id = store.create_task(conn, project, "t", prompt)
    run_id = store.run_now(conn, task_id)
    assert execute(run_id) == status
    assert task_row(conn, task_id)["status"] == column
    assert (run_row(conn, run_id)["outcome"] == "blocked") == (state == "blocked")


def test_a_timed_out_run_puts_the_task_in_review(conn, project):
    task_id = store.create_task(conn, project, "t", "SLEEP", timeout_sec=60)
    conn.execute("UPDATE tasks SET timeout_sec = 1 WHERE id = ?", (task_id,))
    run_id = store.run_now(conn, task_id)
    assert execute(run_id) == "timeout"
    assert task_row(conn, task_id)["status"] == "review"


def test_a_status_set_during_the_run_wins(conn, project):
    task_id = store.create_task(conn, project, "t", "VERDICT")
    run_id = store.run_now(conn, task_id)
    store.set_status(conn, task_id, "canceled")  # someone changed it while the run was active
    assert execute(run_id) == "ok"
    assert task_row(conn, task_id)["status"] == "canceled"


def test_an_agent_may_close_tasks_without_review(conn, project):
    agent = store.create_agent(conn, "Closer", skip_review=True)
    assert agents.get(conn, agent)["skip_review"] == 1
    done = store.create_task(conn, project, "t", "VERDICT", agent_id=agent)
    assert execute(store.run_now(conn, done)) == "ok"
    assert task_row(conn, done)["status"] == "done"
    # blocked and failed runs still wait for a person: a blocked one in Blocked, a failed one in Review
    for prompt, column in (("BLOCKED", "blocked"), ("FAIL", "review")):
        task_id = store.create_task(conn, project, "t", prompt, agent_id=agent)
        execute(store.run_now(conn, task_id))
        assert task_row(conn, task_id)["status"] == column
    # the default agent does not skip review
    other = store.create_task(conn, project, "t", "VERDICT")
    execute(store.run_now(conn, other))
    assert task_row(conn, other)["status"] == "review"


def test_an_interrupted_run_still_continues(conn, project):
    task_id = store.create_task(conn, project, "t", "x")
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running', session_id = ?, pid = 1 WHERE id = ?", (SESSION, run_id))
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "interrupted", error="x")
    follow = runs_of(conn, task_id)[-1]
    assert (follow["status"], follow["resume_session"], follow["message"]) == ("queued", SESSION, None)
    assert task_row(conn, task_id)["status"] == "in_progress"


def test_a_reply_cut_off_before_claude_started_travels_on(conn, project):
    task_id, _ = in_review(conn, project)
    run_id = store.send_to_agent(conn, task_id, "Also b")
    conn.execute("UPDATE runs SET status = 'running', session_id = 'new' WHERE id = ?", (run_id,))
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "interrupted", error="x")
    assert runs_of(conn, task_id)[-1]["message"] == "Also b"


def test_a_resumed_reply_sends_only_the_reply(conn, project, repo, home, monkeypatch):
    save_session(home, repo)
    task_id, _ = in_review(conn, project, prompt="Write the word one into a.txt")
    run_id = store.send_to_agent(conn, task_id, "Now also <b>two</b>")
    run = run_row(conn, run_id)
    assert (run["status"], run["resume_session"], run["message"]) == ("queued", SESSION, "Now also <b>two</b>")
    argv = home / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv))
    assert execute(run_id) == "ok"
    sent = run_row(conn, run_id)["summary"]  # the fake claude echoes its stdin
    assert sent == ("done: The user reviewed your work and replied:\n\nNow also <b>two</b>\n\n"
                    "Continue the task accordingly. End with the RESULT line as before.")
    assert "Write the word one" not in sent
    args = json.loads(argv.read_text())
    assert args[args.index("--resume") + 1] == SESSION
    assert run_row(conn, run_id)["session_id"] == SESSION
    assert task_row(conn, task_id)["status"] == "review"


def test_a_fresh_reply_sends_the_prompt_the_previous_result_and_the_reply(conn, project):
    task_id, _ = in_review(conn, project, prompt="Write the word one into a.txt", summary="Wrote one. " + "x" * 4000)
    run_id = store.send_to_agent(conn, task_id, "Now also two")
    assert run_row(conn, run_id)["resume_session"] is None  # the session cannot be resumed here
    assert execute(run_id) == "ok"
    sent = run_row(conn, run_id)["summary"]
    assert sent.startswith("done: Write the word one into a.txt\n\nPrevious result:\nWrote one. xxx")
    assert sent.endswith("[cut]\n\nThe user replied:\nNow also two")
    assert len(sent) < 3200


def test_a_reply_is_refused_while_the_agent_works_and_for_recurring_tasks(conn, project):
    task_id, _ = in_review(conn, project)
    store.send_to_agent(conn, task_id, "one")
    before = snapshot(conn)
    with pytest.raises(store.Invalid, match="working"):
        store.send_to_agent(conn, task_id, "two")
    with pytest.raises(store.Invalid, match="empty"):
        store.send_to_agent(conn, task_id, "   ")
    recurring = store.create_task(conn, project, "r", "p", schedule="daily 09:00")
    with pytest.raises(store.Invalid, match="one-off"):
        store.send_to_agent(conn, recurring, "hi")
    assert snapshot(conn)[3:5] == before[3:5]  # no run or comment was added


def test_mcp_complete_task_moves_the_task_to_review(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    mcp_server.start_task(conn, task_id, SESSION)
    out = mcp_server.complete_task(conn, task_id, "Did it.", SESSION)
    assert out["status"] == "review" and task_row(conn, task_id)["status"] == "review"
    assert "user reviews it and closes it" in mcp_server.INSTRUCTIONS


# --------------------------------------------------------------------- web


def test_board_has_a_review_lane_with_counts_and_move_targets(client, conn, project):
    task_id, _ = in_review(conn, project, outcome="blocked", summary="No access.")
    store.create_task(conn, project, "Open one", "p")
    page = client.get("/tasks").text
    lane = page.split('data-lane="review"', 1)[1].split("</section>", 1)[0]
    assert f'id="ot-{task_id}"' in lane and 'id="count-review"' in lane and ">1</span>" in lane
    assert "is blocked · needs you" in lane and "badge s-blocked" in lane
    assert page.index('data-lane="in_progress"') < page.index('data-lane="review"') < page.index('data-lane="done"')
    # no "Move to" menu any more: a card moves by dragging it, or from its task page
    assert "Move to" not in page and "<select" not in page.split('data-lane="todo"', 1)[1].split("</section>", 1)[0]
    assert 'class="task-move" hidden' in lane and 'name="from_status" value="review"' in lane
    # the project tab and the "open" counts include Review
    assert views.project_tabs(conn, "once")["total"] == 2
    assert views.project_card(conn, project)["open"] == 2 and views.project_card(conn, project)["review"] == 1
    assert client.get("/partials/tasks/review").status_code == 200


def test_moving_a_card_to_and_from_review(client, conn, project, token):
    task_id = store.create_task(conn, project, "t", "p")
    move = lambda src, dst: client.post(f"/tasks/{task_id}/status", data={  # noqa: E731
        "_token": token, "ctx": "list", "from_status": src, "status": dst}, headers={"HX-Request": "true"})
    assert move("todo", "review").status_code == 200
    assert task_row(conn, task_id)["status"] == "review"
    assert move("review", "done").status_code == 200
    assert task_row(conn, task_id)["status"] == "done"
    assert runs_of(conn, task_id) == []


def test_task_page_in_review_shows_the_panel(client, conn, project):
    task_id, run_id = in_review(conn, project, summary="Wrote **one** <script>alert(1)</script>")
    conn.execute("UPDATE runs SET agent_id = (SELECT id FROM agents WHERE is_default = 1) WHERE id = ?", (run_id,))
    page = client.get(f"/tasks/{task_id}").text
    assert 'id="review"' in page and page.index('id="review"') < page.index('id="h-prompt"')
    panel = page.split('id="review"', 1)[1].split("</section>", 1)[0]
    assert "Approve" in panel and "Request changes" in panel and "Just comment" in panel
    assert "<strong>one</strong>" in panel and "<script>alert(1)" not in page and "&lt;script&gt;" in panel
    assert 'name="verdict" value="approve"' in panel and "Claude" in panel
    assert page.count('id="comment-form"') == 1  # the composer moved into the panel
    # seven status pills, Backlog first
    pills = page.split('class="status-pills"', 1)[1].split("</form>", 1)[0]
    assert pills.count('class="status-pill') == 7 and pills.index('value="backlog"') < pills.index('value="todo"') and 'value="review"' in pills
    assert 'aria-pressed="true"' in pills.split('value="review"', 1)[1].split("</button>", 1)[0]


def test_task_page_in_review_after_a_blocked_or_failed_run(client, conn, project):
    blocked, _ = in_review(conn, project, outcome="blocked", summary="No access to Ahrefs.")
    page = client.get(f"/tasks/{blocked}").text
    assert "review-panel st-blocked" in page and "needs you" in page and "badge s-blocked" in page
    failed, _ = in_review(conn, project, status="failed", outcome=None, summary=None, error="boom")
    page = client.get(f"/tasks/{failed}").text
    assert "review-panel st-failed" in page and "badge s-failed" in page and "boom" in page


def test_mark_as_done(client, conn, project, token):
    task_id, _ = in_review(conn, project)
    response = client.post(f"/tasks/{task_id}/status", data={
        "_token": token, "next": f"/tasks/{task_id}", "from_status": "review", "status": "done"},
        follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == f"/tasks/{task_id}"
    assert task_row(conn, task_id)["status"] == "done" and len(runs_of(conn, task_id)) == 1


def test_just_comment_keeps_review_and_runs_nothing(client, conn, project, token):
    task_id, _ = in_review(conn, project)
    response = client.post(f"/tasks/{task_id}/comments", data={"_token": token, "body": "<i>note</i>", "send": "note"},
                           headers={"HX-Request": "true"})
    assert response.status_code == 200 and "&lt;i&gt;note&lt;/i&gt;" in response.text  # escaped
    assert "<i>note</i>" not in response.text
    assert task_row(conn, task_id)["status"] == "review" and len(runs_of(conn, task_id)) == 1
    comment = conn.execute("SELECT * FROM comments WHERE task_id = ?", (task_id,)).fetchone()
    assert (comment["actor_id"], comment["author"], comment["sent_run_id"]) == (actors.owner_id(conn), "You", None)
    # the composer comes back for the same status
    assert 'id="comment-form"' in response.text and "Request changes" in response.text


def test_back_to_in_progress_sends_the_comment_to_the_agent(client, conn, project, repo, home, token):
    save_session(home, repo)
    agent = store.create_agent(conn, "Backend")
    task_id, run_id = in_review(conn, project)
    store.set_task_agent(conn, task_id, agent)
    same_agent(conn, run_id, agent)
    response = client.post(f"/tasks/{task_id}/comments", data={
        "_token": token, "body": "Now also <b>two</b>", "send": "agent"}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and response.headers["HX-Redirect"] == f"/tasks/{task_id}"
    run = runs_of(conn, task_id)[-1]
    assert (run["status"], run["message"], run["resume_session"], run["agent_id"]) == (
        "queued", "Now also <b>two</b>", SESSION, agent)
    # in Review the reply is the reviewer's verdict: a row of `reviews`, not a comment
    assert conn.execute("SELECT count(*) FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == 0
    verdict = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (task_id,)).fetchone()
    assert (verdict["verdict"], verdict["body"], verdict["sent_run_id"]) == (
        "request_changes", "Now also <b>two</b>", run["id"])
    assert task_row(conn, task_id)["status"] == "in_progress"

    page = client.get(f"/tasks/{task_id}").text
    assert "Changes requested" in page and "sent back to the assignee" in page
    assert "Now also <b>two</b>" not in page and "&lt;b&gt;two&lt;/b&gt;" in page
    # while the run is active the agent cannot be sent another message
    assert "The agent is working; send when it finishes" in page
    button = page.split('value="agent"', 1)[1].split(">", 1)[0]
    assert "disabled" in button and "data-busy" in button
    before = snapshot(conn)
    refused = client.post(f"/tasks/{task_id}/comments", data={"_token": token, "body": "more", "send": "agent"},
                          headers={"HX-Request": "true"})
    assert refused.status_code == 422 and "working" in refused.text
    assert snapshot(conn) == before

    assert execute(run["id"]) == "ok"
    assert "The user reviewed your work and replied" in run_row(conn, run["id"])["summary"]
    assert task_row(conn, task_id)["status"] == "review"
    assert "your reply" in client.get(f"/tasks/{task_id}").text  # the run's trigger in the feed


def test_send_to_agent_from_to_do_and_reopen_from_done(client, conn, project, token):
    task_id = store.create_task(conn, project, "t", "Do the thing")
    page = client.get(f"/tasks/{task_id}").text
    assert "Send to agent" in page and "Just comment" in page and "Reopen" not in page
    client.post(f"/tasks/{task_id}/comments", data={"_token": token, "body": "Use tabs", "send": "agent"},
                follow_redirects=False)
    run = runs_of(conn, task_id)[-1]
    assert (run["message"], run["resume_session"]) == ("Use tabs", None)
    assert execute(run["id"]) == "ok"
    assert run_row(conn, run["id"])["summary"] == "done: Do the thing\n\nThe user added:\nUse tabs"

    store.set_status(conn, task_id, "done")
    page = client.get(f"/tasks/{task_id}").text
    assert "Reopen" in page and "Send to agent" not in page
    client.post(f"/tasks/{task_id}/comments", data={"_token": token, "body": "", "send": "reopen"},
                follow_redirects=False)
    assert task_row(conn, task_id)["status"] == "in_progress" and len(runs_of(conn, task_id)) == 1
    store.set_status(conn, task_id, "canceled")
    response = client.post(f"/tasks/{task_id}/comments", data={"_token": token, "body": "again", "send": "reopen"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert task_row(conn, task_id)["status"] == "in_progress" and runs_of(conn, task_id)[-1]["message"] == "again"


@pytest.mark.parametrize("headers, data_token, status", [
    ({}, None, 403),
    ({"X-VT-Token": "wrong"}, None, 403),
    ({"Origin": "http://evil.example"}, "TOKEN", 403),
    ({"Sec-Fetch-Site": "cross-site"}, "TOKEN", 403),
    ({"Host": "evil.example"}, "TOKEN", 400),
])
def test_review_posts_are_guarded(client, conn, project, token, headers, data_token, status):
    task_id, _ = in_review(conn, project)
    before = snapshot(conn)
    form = {"_token": token if data_token == "TOKEN" else "x"} if data_token else {}
    for url, body in (
        (f"/tasks/{task_id}/comments", {"body": "go", "send": "agent"}),
        (f"/tasks/{task_id}/comments", {"body": "go", "send": "note"}),
        (f"/tasks/{task_id}/status", {"status": "done", "from_status": "review"}),
    ):
        response = client.post(url, data={**form, **body}, headers=headers, follow_redirects=False)
        assert response.status_code == status, (url, response.text)
    assert snapshot(conn) == before


def test_moving_a_card_from_review_to_in_progress_continues_the_agent_with_notes(
        client, conn, project, token, home, repo):
    task_id, run_id = in_review(conn, project)
    save_session(home, repo)
    owner = actors.owner_id(conn)
    store.add_comment(conn, task_id, "Also cover the footer.", owner)
    store.add_comment(conn, task_id, "And keep it short.", owner)
    move = lambda src, dst: client.post(f"/tasks/{task_id}/status", data={  # noqa: E731
        "_token": token, "ctx": "list", "from_status": src, "status": dst}, headers={"HX-Request": "true"})
    count = len(runs_of(conn, task_id))
    assert move("review", "in_progress").status_code == 200
    runs = runs_of(conn, task_id)
    assert len(runs) == count + 1
    resumed = runs[-1]
    assert resumed["status"] == "queued" and resumed["resume_session"] == SESSION
    assert resumed["message"] == "Also cover the footer.\n\nAnd keep it short."
    sent = conn.execute("SELECT DISTINCT sent_run_id FROM comments WHERE task_id = ? AND actor_id = ?",
                        (task_id, owner)).fetchall()
    assert [r[0] for r in sent] == [resumed["id"]]
    assert store.get_task(conn, task_id)["status"] == "in_progress"
    # An active run: the card does not move and nothing new starts
    assert move("in_progress", "review").status_code == 422
    assert len(runs_of(conn, task_id)) == count + 1


def test_moving_a_card_out_of_review_elsewhere_starts_nothing_until_the_queue_takes_it(client, conn, project, token):
    task_id, run_id = in_review(conn, project)
    move = lambda src, dst: client.post(f"/tasks/{task_id}/status", data={  # noqa: E731
        "_token": token, "ctx": "list", "from_status": src, "status": dst}, headers={"HX-Request": "true"})
    count = len(runs_of(conn, task_id))
    # Done and Canceled start nothing
    assert move("review", "done").status_code == 200
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (task_id,))
    assert move("review", "canceled").status_code == 200
    assert len(runs_of(conn, task_id)) == count
    # To do queues it: the scheduler's queue step starts a fresh agent
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (task_id,))
    assert move("review", "todo").status_code == 200
    assert len(runs_of(conn, task_id)) == count
    (taken,) = taskqueue.claim(conn, workers=2)
    fresh = runs_of(conn, task_id)[-1]
    assert (fresh["id"], fresh["resume_session"], fresh["message"]) == (taken, None, None)
    assert store.get_task(conn, task_id)["status"] == "in_progress"


def test_home_lists_review_tasks_once(client, conn, project):
    done, _ = in_review(conn, project, summary="Wrote one into a.txt.")
    blocked, _ = in_review(conn, project, outcome="blocked", summary="No access to Ahrefs.")
    failed, _ = in_review(conn, project, status="failed", outcome=None, summary=None, error="boom: it broke")
    attn = dashboard.attention(conn, db.now(), {"alive": True, "heartbeat": db.now()})
    rows = [r for r in attn["rows"] if r.get("task_id") in (done, blocked, failed)]
    assert len(rows) == 3 and {r["kind"] for r in rows} == {"review"}
    by_task = {r["task_id"]: r for r in rows}
    assert by_task[done]["reason"] == "Wrote one into a.txt."
    assert by_task[blocked]["reason"] == "Blocked: No access to Ahrefs."
    assert by_task[failed]["reason"] == "Failed: boom: it broke"
    assert by_task[done]["who"]["name"] == "Claude" and by_task[done]["href"] == f"/tasks/{done}"
    assert attn["rows"][0]["kind"] == "review"

    page = client.get("/").text
    section = page.split('id="attention"', 1)[1].split("</section>", 1)[0]
    # the title and the Review button, one row (the dialog after the list repeats every row)
    assert section.split("<dialog", 1)[0].count(f'href="/tasks/{blocked}"') == 2
    assert "Waiting for your review" in section and ">Review</a>" in section and "Run again" not in section
    assert dashboard.home(conn, db.now(), {"alive": True, "heartbeat": db.now()})["kpi"]["attention"] == 3
    # a person closing it takes it off the list
    store.set_status(conn, done, "done")
    attn = dashboard.attention(conn, db.now(), {"alive": True, "heartbeat": db.now()})
    assert done not in [r.get("task_id") for r in attn["rows"]]


def test_get_requests_change_nothing(client, conn, project):
    task_id, _ = in_review(conn, project)
    before = snapshot(conn)
    for url in ("/", "/tasks", f"/tasks/{task_id}", f"/partials/tasks/{task_id}/composer",
                f"/partials/tasks/{task_id}/feed", "/partials/tasks/board", "/partials/home/attention",
                "/partials/tasks/review", "/agents/new?blank=1"):
        assert client.get(url).status_code == 200, url
    assert snapshot(conn) == before


def test_composer_bar_polls_and_follows_the_run(client, conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    first = client.get(f"/partials/tasks/{task_id}/composer")
    assert first.status_code == 200 and 'data-status="todo"' in first.text and "data-busy" not in first.text
    version = re.search(r'composer\?v=([0-9a-f]+)', first.text).group(1)
    assert client.get(f"/partials/tasks/{task_id}/composer?v={version}").status_code == 204
    store.run_now(conn, task_id)
    busy = client.get(f"/partials/tasks/{task_id}/composer?v={version}")
    assert busy.status_code == 200 and "data-busy" in busy.text and 'data-status="in_progress"' in busy.text


def test_agent_form_has_the_close_without_review_option(client, conn, token):
    assert 'name="skip_review"' in client.get("/agents/new?blank=1").text
    response = client.post("/agents", data={"_token": token, "name": "Closer", "permission_mode": "auto",
                                            "skip_review": "1"}, follow_redirects=False)
    assert response.status_code == 303
    agent = store.find_agent(conn, "Closer")
    assert agent["skip_review"] == 1
    assert 'name="skip_review" value="1" aria-describedby="skip-review-hint" checked' in client.get(
        f"/agents/{agent['id']}/edit").text
    client.post(f"/agents/{agent['id']}", data={"_token": token, "name": "Closer", "permission_mode": "auto"},
                follow_redirects=False)
    assert agents.get(conn, agent["id"])["skip_review"] == 0


# ------------------------------------------------------- reviewers and verdicts


def reviews_of(conn, task_id):
    return conn.execute("SELECT * FROM reviews WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()


def actor_of_agent(conn, agent_id):
    return conn.execute("SELECT actor_id FROM agents WHERE id = ?", (agent_id,)).fetchone()[0]


def waiting(conn, project, reviewer=None, assignee=None):
    """A one-off task in Review, with its reviewer (an actor id) and assignee picked."""
    task_id = store.create_task(conn, project, "Write one", "Write the word one", assignee_id=assignee,
                                reviewer_id=reviewer)
    store.set_status(conn, task_id, "review")
    return task_id


def start_review_run(conn, task_id, session="aaaaaaaa-1111-4222-8333-444455556666"):
    """The review run of an agent reviewer, claimed as the runner does."""
    run = conn.execute("SELECT * FROM runs WHERE task_id = ? AND trigger = 'review'", (task_id,)).fetchone()
    conn.execute("UPDATE runs SET status = 'running', started_at = ?, session_id = ? WHERE id = ?",
                 (db.now(), session, run["id"]))
    return run["id"], session


def test_the_reviewer_is_the_task_s_then_the_project_s_then_the_owner(conn, project):
    from vibetrack import actors, reviews
    task_id = store.create_task(conn, project, "t", "p")
    assert reviews.reviewer_of(conn, store.get_task(conn, task_id))["id"] == actors.owner(conn)["id"]
    ann = store.create_person(conn, "Ann")
    store.set_project_reviewer(conn, project, ann)
    assert reviews.reviewer_of(conn, store.get_task(conn, task_id))["id"] == ann
    bob = store.create_person(conn, "Bob")
    store.set_task_reviewer(conn, task_id, bob)
    assert reviews.reviewer_of(conn, store.get_task(conn, task_id))["id"] == bob
    store.set_task_reviewer(conn, task_id, None)
    assert reviews.reviewer_of(conn, store.get_task(conn, task_id))["id"] == ann
    with pytest.raises(store.Invalid, match="does not exist"):
        store.set_task_reviewer(conn, task_id, 9999)
    with pytest.raises(store.Invalid, match="bad reviewer"):
        store.set_project_reviewer(conn, project, "x")
    recurring = store.create_task(conn, project, "r", "p", schedule="daily 09:00")
    with pytest.raises(store.Invalid, match="not reviewed"):
        store.set_task_reviewer(conn, recurring, bob)


def test_a_person_approves_and_the_task_is_done(conn, project):
    task_id = waiting(conn, project)
    review_id = store.submit_review(conn, task_id, "approve", "  looks good ")
    row = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
    assert (row["verdict"], row["body"], row["run_id"], row["sent_run_id"]) == ("approve", "looks good", None, None)
    assert row["reviewer_name"] == "You" and row["reviewer_id"] is not None
    assert task_row(conn, task_id)["status"] == "done"
    # a task that is not in Review gets no verdict
    with pytest.raises(store.Invalid, match="not in Review"):
        store.submit_review(conn, task_id, "approve")


def test_a_person_requests_changes_and_an_agent_assignee_gets_the_text(conn, project, home, repo):
    save_session(home, repo)
    agent = store.create_agent(conn, "Backend")
    task_id, run_id = in_review(conn, project)
    store.set_task_agent(conn, task_id, agent)
    same_agent(conn, run_id, agent)
    review_id = store.submit_review(conn, task_id, "request_changes", "Add a test")
    run = runs_of(conn, task_id)[-1]
    assert (run["status"], run["message"], run["agent_id"], run["resume_session"]) == ("queued", "Add a test", agent, SESSION)
    row = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
    assert (row["verdict"], row["body"], row["sent_run_id"]) == ("request_changes", "Add a test", run["id"])
    assert task_row(conn, task_id)["status"] == "in_progress"


def test_requesting_changes_from_a_person_s_task_puts_it_back_in_progress(conn, project):
    ann = store.create_person(conn, "Ann")
    task_id = waiting(conn, project, assignee=ann)
    store.submit_review(conn, task_id, "request_changes", "Please redo the footer")
    assert task_row(conn, task_id)["status"] == "in_progress"
    assert conn.execute("SELECT count(*) FROM runs WHERE task_id = ?", (task_id,)).fetchone()[0] == 0
    assert reviews_of(conn, task_id)[0]["sent_run_id"] is None


def test_bad_verdicts_are_refused_and_change_nothing(conn, project):
    task_id = waiting(conn, project)
    for verdict, body, message in (("maybe", "x", "approve or request_changes"),
                                   ("request_changes", "   ", "needs a text"),
                                   ("request_changes", "x" * 3000, "longer than"),
                                   ("approve", "y" * 3000, "longer than")):
        with pytest.raises(store.Invalid, match=message):
            store.submit_review(conn, task_id, verdict, body)
    with pytest.raises(store.Invalid, match="no task"):
        store.submit_review(conn, 999, "approve")
    assert reviews_of(conn, task_id) == [] and task_row(conn, task_id)["status"] == "review"


def test_an_agent_reviewer_gets_a_review_run_when_the_task_enters_review(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    task_id = waiting(conn, project, reviewer=actor_of_agent(conn, reviewer))
    (run,) = runs_of(conn, task_id)
    assert (run["trigger"], run["status"], run["agent_id"]) == ("review", "queued", reviewer)
    # a person's review makes no run, and the project's reviewer counts too
    assert runs_of(conn, waiting(conn, project)) == []
    store.set_project_reviewer(conn, project, actor_of_agent(conn, reviewer))
    other = store.create_task(conn, project, "o", "p")
    store.set_status(conn, other, "review")
    assert [r["trigger"] for r in runs_of(conn, other)] == ["review"]
    # picking an agent for a task already in Review starts its review
    third = waiting(conn, project, reviewer=store.create_person(conn, "Ann"))
    assert runs_of(conn, third) == []
    store.set_task_reviewer(conn, third, actor_of_agent(conn, reviewer))
    assert [r["trigger"] for r in runs_of(conn, third)] == ["review"]


@pytest.mark.parametrize("verdict", ["approve", "request_changes"])
def test_an_agent_and_a_person_leave_the_same_review_row(conn, project, verdict):
    reviewer = store.create_agent(conn, "Reviewer")
    actor = actor_of_agent(conn, reviewer)
    body = "Fine" if verdict == "approve" else "Rename the function"
    by_agent = waiting(conn, project, reviewer=actor)
    run_id, _ = start_review_run(conn, by_agent)
    store.submit_review(conn, by_agent, verdict, body, reviewer_id=actor, run_id=run_id)
    by_person = waiting(conn, project, assignee=store.create_person(conn, "Ann"))
    store.submit_review(conn, by_person, verdict, body)

    def shape(task_id):
        row = reviews_of(conn, task_id)[0]
        return (row["verdict"], row["body"], task_row(conn, task_id)["status"])

    assert shape(by_agent) == shape(by_person)
    assert shape(by_agent)[2] == ("done" if verdict == "approve" else "in_progress")
    agent_row = reviews_of(conn, by_agent)[0]
    assert (agent_row["reviewer_id"], agent_row["reviewer_name"], agent_row["run_id"]) == (actor, "Reviewer", run_id)


def test_requesting_changes_inside_the_review_run_reaches_the_assignee_when_it_ends(conn, project, home, repo):
    save_session(home, repo)
    worker = store.create_agent(conn, "Worker")
    reviewer = store.create_agent(conn, "Reviewer")
    task_id, work_run = in_review(conn, project)
    store.set_task_agent(conn, task_id, worker)
    same_agent(conn, work_run, worker)
    store.set_task_reviewer(conn, task_id, actor_of_agent(conn, reviewer))
    run_id, _ = start_review_run(conn, task_id)
    store.submit_review(conn, task_id, "request_changes", "Add a test", reviewer_id=actor_of_agent(conn, reviewer),
                        run_id=run_id)
    # the review run still holds the task: the text waits for it to end
    assert task_row(conn, task_id)["status"] == "in_progress" and reviews_of(conn, task_id)[0]["sent_run_id"] is None
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "ok", summary="reviewed", outcome="done")
    run = runs_of(conn, task_id)[-1]
    assert (run["trigger"], run["status"], run["agent_id"]) == ("manual", "queued", worker)
    assert "The review was done by the agent Reviewer" in run["message"] and "Add a test" in run["message"]
    assert run["resume_session"] == SESSION  # the review run's own session is never the one resumed
    assert reviews_of(conn, task_id)[0]["sent_run_id"] == run["id"]
    assert task_row(conn, task_id)["status"] == "in_progress"


def test_only_the_tasks_agent_reviewer_can_give_an_agent_verdict(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    stranger = store.create_agent(conn, "Stranger")
    task_id = waiting(conn, project, reviewer=actor_of_agent(conn, reviewer))
    with pytest.raises(store.Invalid, match="Reviewer reviews this task, not Stranger"):
        store.submit_review(conn, task_id, "approve", reviewer_id=actor_of_agent(conn, stranger))
    # a run id that is not the task's running review run is refused
    with pytest.raises(store.Invalid, match="not a running review run"):
        store.submit_review(conn, task_id, "approve", reviewer_id=actor_of_agent(conn, reviewer), run_id=999)
    # a person cannot step in while the agent is reviewing
    with pytest.raises(store.Invalid, match="working on this task"):
        store.submit_review(conn, task_id, "approve")
    assert reviews_of(conn, task_id) == []


def test_closing_a_task_from_review_is_an_approval(conn, project):
    task_id = waiting(conn, project)
    store.change_status(conn, task_id, "done")
    assert [r["verdict"] for r in reviews_of(conn, task_id)] == ["approve"]
    moved = waiting(conn, project)
    store.move_task(conn, moved, "review", "done")
    assert [r["verdict"] for r in reviews_of(conn, moved)] == ["approve"]
    # leaving a task that is not in Review writes nothing
    plain = store.create_task(conn, project, "p", "p")
    store.change_status(conn, plain, "done")
    assert reviews_of(conn, plain) == []


def test_skip_review_does_not_apply_when_a_reviewer_was_picked(conn, project):
    skipper = store.create_agent(conn, "Skipper", skip_review=True)
    task_id = store.create_task(conn, project, "t", "p", agent_id=skipper)
    run_id = store.run_now(conn, task_id)
    task = task_row(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running', agent_id = ? WHERE id = ?", (skipper, run_id))
    assert runner.skips_review(conn, run_row(conn, run_id), task) is True
    store.set_task_reviewer(conn, task_id, store.create_person(conn, "Ann"))
    assert runner.skips_review(conn, run_row(conn, run_id), task) is False
    store.set_task_reviewer(conn, task_id, None)
    store.set_project_reviewer(conn, project, store.create_person(conn, "Bob"))
    assert runner.skips_review(conn, run_row(conn, run_id), task) is False


def test_a_finished_run_goes_to_review_and_starts_the_agent_reviewer(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    task_id = store.create_task(conn, project, "t", "p", reviewer_id=actor_of_agent(conn, reviewer))
    run_id = store.run_now(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_id,))
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "ok", summary="done", outcome="done")
    assert task_row(conn, task_id)["status"] == "review"
    assert [(r["trigger"], r["status"]) for r in runs_of(conn, task_id)] == [("manual", "ok"), ("review", "queued")]


def test_a_review_run_that_ends_without_a_verdict_leaves_the_task_for_a_person(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    task_id = waiting(conn, project, reviewer=actor_of_agent(conn, reviewer))
    run_id, _ = start_review_run(conn, task_id)
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "failed", error="boom")
    assert task_row(conn, task_id)["status"] == "review" and reviews_of(conn, task_id) == []
    note = conn.execute("SELECT * FROM comments WHERE task_id = ?", (task_id,)).fetchone()
    assert note["actor_id"] == actors.system_id(conn) and "ended without a verdict" in note["body"]
    assert [r["trigger"] for r in runs_of(conn, task_id)] == ["review"]  # no loop of reviews


def test_an_interrupted_review_starts_again(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    task_id = waiting(conn, project, reviewer=actor_of_agent(conn, reviewer))
    run_id, _ = start_review_run(conn, task_id)
    runner.finish(conn, run_row(conn, run_id), task_row(conn, task_id), "interrupted", error="shutting down")
    assert [(r["trigger"], r["status"]) for r in runs_of(conn, task_id)] == [("review", "interrupted"), ("review", "queued")]


def test_deleting_the_reviewer_keeps_the_verdicts_with_its_name(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    actor = actor_of_agent(conn, reviewer)
    task_id = waiting(conn, project, reviewer=actor)
    run_id, _ = start_review_run(conn, task_id)
    store.submit_review(conn, task_id, "approve", "ok", reviewer_id=actor, run_id=run_id)
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = ?", (run_id,))
    store.delete_agent(conn, reviewer)
    row = reviews_of(conn, task_id)[0]
    assert (row["reviewer_id"], row["reviewer_name"]) == (None, "Reviewer")
    assert task_row(conn, task_id)["reviewer_id"] is None


def test_an_epic_in_review_waits_for_its_plan_not_for_an_agent_reviewer(conn, project):
    reviewer = store.create_agent(conn, "Reviewer")
    epic = store.create_task(conn, project, "Epic", "Plan it", reviewer_id=actor_of_agent(conn, reviewer))
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (epic,))
    store.set_status(conn, epic, "review")
    assert runs_of(conn, epic) == []


# ----------------------------------------------------------------- Blocked


def blocked(conn, project, reason="Need the staging API key.", session=SESSION, agent=None):
    """A one-off task whose agent reported it is blocked: (task id, run id)."""
    task_id, run_id = in_review(conn, project, outcome="blocked", summary=reason, session=session)
    conn.execute("UPDATE tasks SET status = 'blocked', blocked_reason = ? WHERE id = ?", (reason, task_id))
    if agent is not None:
        store.set_task_agent(conn, task_id, agent)
    return task_id, run_id


def test_a_reply_brings_a_blocked_task_back_to_work(conn, project, repo, home):
    save_session(home, repo)
    task_id, _ = blocked(conn, project)
    run_id = store.send_to_agent(conn, task_id, "Use the key in .env.staging")
    row = task_row(conn, task_id)
    assert (row["status"], row["blocked_reason"]) == ("in_progress", None)
    run = run_row(conn, run_id)
    assert (run["status"], run["message"], run["resume_session"]) == ("queued", "Use the key in .env.staging", SESSION)
    # the reply is a comment sent to the agent; while it works the task is not Blocked any more
    assert conn.execute("SELECT sent_run_id FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == run_id
    assert execute(run_id) == "ok" and task_row(conn, task_id)["status"] == "review"


def test_a_blocked_card_moves_on_by_hand(conn, project, repo, home):
    save_session(home, repo)
    task_id, _ = blocked(conn, project)
    store.add_comment(conn, task_id, "The key is in the vault", actors.owner_id(conn))
    # into In progress: the agent continues with the notes written since its run, like from Review
    run_id = store.move_task(conn, task_id, "blocked", "in_progress")
    row = task_row(conn, task_id)
    assert (row["status"], row["blocked_reason"]) == ("in_progress", None)
    assert run_row(conn, run_id)["message"] == "The key is in the vault"
    assert run_row(conn, run_id)["resume_session"] == SESSION
    # the other ways out clear the reason too: Review, Done, Backlog
    for target in ("review", "done", "backlog"):
        other, _ = blocked(conn, project)
        assert store.move_task(conn, other, "blocked", target) is None
        assert (task_row(conn, other)["status"], task_row(conn, other)["blocked_reason"]) == (target, None)
    # and a person can put a task in Blocked by hand, from the task page, without a reason
    plain = store.create_task(conn, project, "t", "p")
    store.change_status(conn, plain, "blocked")
    assert (task_row(conn, plain)["status"], task_row(conn, plain)["blocked_reason"]) == ("blocked", None)
    # the card is stale: it moved already
    with pytest.raises(store.Invalid, match="already moved"):
        store.move_task(conn, plain, "todo", "review")


def test_a_blocked_task_of_a_person_is_reopened_without_an_agent(conn, project):
    ann = store.create_person(conn, "Ann")
    task_id = store.create_task(conn, project, "t", "p", assignee_id=ann)
    store.set_status(conn, task_id, "blocked", "Waiting for the contract")
    assert store.reopen(conn, task_id, "Signed, go on") is None
    row = task_row(conn, task_id)
    assert (row["status"], row["blocked_reason"]) == ("in_progress", None)
    assert runs_of(conn, task_id) == []  # no agent runs a person's task
    assert conn.execute("SELECT body FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == "Signed, go on"


def test_blocked_by_a_session_over_mcp_and_back(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    mcp_server.start_task(conn, task_id, SESSION)
    out = mcp_server.block_task(conn, task_id, "Which database do we use?", SESSION)
    assert out["status"] == "blocked" and task_row(conn, task_id)["blocked_reason"] == "Which database do we use?"
    assert mcp_server.get_task(conn, task_id)["blocked"]["reason"] == "Which database do we use?"
    store.send_to_agent(conn, task_id, "Postgres")
    assert task_row(conn, task_id)["status"] == "in_progress" and task_row(conn, task_id)["blocked_reason"] is None


def test_a_failed_or_timed_out_run_stays_in_review_with_no_blocked_reason(conn, project):
    for prompt in ("FAIL", "VERDICT"):
        task_id = store.create_task(conn, project, "t", prompt)
        execute(store.run_now(conn, task_id))
        row = task_row(conn, task_id)
        assert (row["status"], row["blocked_reason"]) == ("review", None)


def test_the_board_has_a_blocked_lane_with_the_reason_and_who_hears_of_it(client, conn, project):
    boss = store.create_person(conn, "Dana")
    store.set_project_escalation(conn, project, boss)
    task_id, _ = blocked(conn, project, reason="Need the <b>staging</b> key.")
    store.create_task(conn, project, "Open one", "p")
    page = client.get("/tasks").text
    assert page.index('data-lane="in_progress"') < page.index('data-lane="blocked"') < page.index('data-lane="review"')
    lane = page.split('data-lane="blocked"', 1)[1].split("</section>", 1)[0]
    assert f'id="ot-{task_id}"' in lane and 'id="count-blocked"' in lane and ">1</span>" in lane
    assert "Need the &lt;b&gt;staging&lt;/b&gt; key." in lane and "<b>staging</b>" not in lane
    assert "Escalated to" in lane and "Dana" in lane and "is blocked · needs an answer" in lane
    assert "card-blocked" not in page.split('data-lane="review"', 1)[1].split("</section>", 1)[0]
    # no reason and nobody named: the owner of the board
    other, _ = blocked(conn, project, reason=None)
    store.set_project_escalation(conn, project, "")
    lane = client.get("/partials/tasks/blocked").text
    assert "The agent gave no reason" in lane and "Escalated to" in lane and "You" in lane and "Dana" not in lane
    assert client.get("/partials/tasks/blocked?project=SITE").status_code == 200
    assert other


def test_the_task_page_of_a_blocked_task_asks_for_an_answer(client, conn, project, token):
    task_id, _ = blocked(conn, project, reason="Need the staging key.")
    page = client.get(f"/tasks/{task_id}").text
    assert 'id="blocked"' in page and 'id="review"' not in page
    assert page.index('id="blocked"') < page.index('id="h-prompt"')
    panel = page.split('id="blocked"', 1)[1].split("</section>", 1)[0]
    assert "Need the staging key." in panel and "Escalated to" in panel and "Answer the agent" in panel
    assert page.count('id="comment-form"') == 1  # the composer is in the panel
    pills = page.split('class="status-pills"', 1)[1].split("</form>", 1)[0]
    assert 'value="blocked"' in pills and 'aria-pressed="true"' in pills.split('value="blocked"', 1)[1].split("</button>", 1)[0]
    # answering from the page sends it to the agent and the task leaves Blocked
    response = client.post(f"/tasks/{task_id}/comments", data={
        "_token": token, "body": "Use the vault", "send": "agent"}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and response.headers["HX-Redirect"] == f"/tasks/{task_id}"
    assert task_row(conn, task_id)["status"] == "in_progress"
    assert 'id="blocked"' not in client.get(f"/tasks/{task_id}").text


def test_dragging_a_card_into_and_out_of_blocked(client, conn, project, token):
    task_id = store.create_task(conn, project, "t", "p")
    move = lambda src, dst: client.post(f"/tasks/{task_id}/status", data={  # noqa: E731
        "_token": token, "ctx": "list", "from_status": src, "status": dst}, headers={"HX-Request": "true"})
    assert move("todo", "blocked").status_code == 200 and task_row(conn, task_id)["status"] == "blocked"
    assert move("blocked", "review").status_code == 200 and task_row(conn, task_id)["status"] == "review"
    assert client.post(f"/tasks/{task_id}/status", data={"_token": token, "ctx": "list", "from_status": "review",
                                                          "status": "stuck"}, headers={"HX-Request": "true"}).status_code == 422
