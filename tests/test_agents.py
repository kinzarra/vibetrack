"""Agents: the table, how agent and task settings combine into a run, the
dashboard pages and actions, the CLI, the MCP view and the migration."""

import json
import sqlite3
import sys
import threading
from pathlib import Path

import anyio
import pytest

from conftest import logged_in, plain_project

from vibetrack import agents, cli, db, mcp_server, runner, scheduler, store, taskqueue
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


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
def repo(home):
    path = home / "repo"
    path.mkdir()
    return path


@pytest.fixture
def project(conn, repo):
    return plain_project(conn, "Site", "SITE", [str(repo)])


@pytest.fixture
def client(home):
    app = create_app(PORT)
    test_client = logged_in(app, BASE)
    test_client.token = app.state.token
    return test_client


def task_row(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def default_id(conn):
    return agents.default(conn)["id"]


def command(conn, task_id):
    task = task_row(conn, task_id)
    return runner.build_command("claude", task, "sid", [], None, settings=agents.resolve(conn, task))


def opt(cmd, flag):
    """A flag's value, given as `--flag value` or `--flag=value`."""
    if flag in cmd:
        return cmd[cmd.index(flag) + 1]
    return next((arg.split("=", 1)[1] for arg in cmd if arg.startswith(flag + "=")), None)


# ------------------------------------------------------------ the table


def test_migration_creates_the_default_agent(conn):
    rows = conn.execute("SELECT * FROM agents").fetchall()
    assert len(rows) == 1
    claude = rows[0]
    assert (claude["name"], claude["role"], claude["model"], claude["effort"], claude["permission_mode"],
            claude["allowed_tools"], claude["instructions"], claude["is_default"], claude["use_browser"]) == (
        "Claude", "General", None, None, "auto", None, "", 1, 0)
    assert len(claude["uid"]) == 36


def test_default_agent_can_be_edited_but_not_deleted(conn):
    claude = default_id(conn)
    store.update_agent(conn, claude, name="Main", role="Everything")
    assert agents.default(conn)["name"] == "Main"
    with pytest.raises(store.Invalid, match="default agent cannot be deleted"):
        store.delete_agent(conn, claude)


def test_make_default_leaves_exactly_one(conn):
    backend = store.create_agent(conn, "Backend", "Backend engineer")
    store.make_default_agent(conn, backend)
    defaults = conn.execute("SELECT id FROM agents WHERE is_default = 1").fetchall()
    assert [r["id"] for r in defaults] == [backend]
    store.make_default_agent(conn, backend)  # again: still one
    assert conn.execute("SELECT count(*) FROM agents WHERE is_default = 1").fetchone()[0] == 1
    store.delete_agent(conn, 1)  # the old default is an ordinary agent now


def test_names_are_unique_ignoring_case(conn):
    store.create_agent(conn, "Backend")
    with pytest.raises(store.Invalid) as error:
        store.create_agent(conn, "backend")
    assert error.value.field == "name"
    with pytest.raises(store.Invalid):
        store.update_agent(conn, default_id(conn), name="BACKEND")


@pytest.mark.parametrize("fields, field", [
    ({"name": ""}, "name"),
    ({"name": "x" * 41}, "name"),
    ({"name": "two\nlines"}, "name"),
    ({"role": "r" * 61}, "role"),
    ({"instructions": "i" * 8001}, "instructions"),
    ({"model": "opus; rm -rf"}, "model"),
    ({"model": "--dangerously-skip-permissions x"}, "model"),
    ({"model": "m" * 81}, "model"),
    ({"effort": "extreme"}, "effort"),
    ({"color": 16}, "color"),
    ({"color": "red"}, "color"),
    ({"permission_mode": "bypassPermissions"}, "permission_mode"),
])
def test_bad_agent_fields_are_refused(conn, fields, field):
    values = {"name": "Ok", **fields}
    with pytest.raises(store.Invalid) as error:
        store.create_agent(conn, **values)
    assert error.value.field == field


def test_agent_field_limits_are_inclusive(conn):
    agent_id = store.create_agent(conn, "n" * 40, "r" * 60, color=7, model="claude-opus-4-1[1m]",
                                  effort="xhigh", instructions="i" * 8000)
    row = agents.get(conn, agent_id)
    assert (row["color"], row["model"], row["effort"]) == (7, "claude-opus-4-1[1m]", "xhigh")
    for effort in agents.EFFORTS:
        store.update_agent(conn, agent_id, effort=effort)


# ------------------------------------------------------------- resolve


def test_task_agent_over_project_agent_over_default(conn, project):
    backend = store.create_agent(conn, "Backend", model="sonnet")
    writer = store.create_agent(conn, "Writer", model="haiku")
    task_id = store.create_task(conn, project, "t", "p")
    assert agents.resolve(conn, task_row(conn, task_id))["agent"]["name"] == "Claude"

    store.set_project_agent(conn, project, backend)
    assert agents.resolve(conn, task_row(conn, task_id))["agent"]["name"] == "Backend"
    assert task_row(conn, task_id)["agent_id"] is None  # follows the project

    store.set_task_agent(conn, task_id, writer)
    settings = agents.resolve(conn, task_row(conn, task_id))
    assert (settings["agent"]["name"], settings["model"]) == ("Writer", "haiku")

    # choosing the project's agent again means "follow the project"
    store.set_task_agent(conn, task_id, backend)
    assert task_row(conn, task_id)["agent_id"] is None


def test_task_model_overrides_the_agent_model(conn, project):
    backend = store.create_agent(conn, "Backend", model="sonnet", effort="high")
    task_id = store.create_task(conn, project, "t", "p", model="opus", agent_id=backend)
    cmd = command(conn, task_id)
    assert opt(cmd, "--model") == "opus" and opt(cmd, "--effort") == "high"
    store.update_task(conn, task_id, model="")
    assert opt(command(conn, task_id), "--model") == "sonnet"


@pytest.mark.parametrize("agent_mode, task_mode, effective", [
    ("auto", "auto", "auto"),
    ("auto", "acceptEdits", "acceptEdits"),
    ("auto", "default", "default"),
    ("acceptEdits", "auto", "acceptEdits"),
    ("default", "auto", "default"),
    ("default", "acceptEdits", "default"),
    ("acceptEdits", "default", "default"),
])
def test_the_stricter_access_wins(conn, project, agent_mode, task_mode, effective):
    agent = store.create_agent(conn, "A", permission_mode=agent_mode)
    task_id = store.create_task(conn, project, "t", "p", permission_mode=task_mode, agent_id=agent)
    assert agents.resolve(conn, task_row(conn, task_id))["permission_mode"] == effective
    cmd = command(conn, task_id)
    assert opt(cmd, "--permission-mode") == (effective if effective != "default" else "dontAsk")


def test_allowed_tools_are_the_union(conn, project):
    agent = store.create_agent(conn, "A", allowed_tools="Bash(git *) WebSearch")
    task_id = store.create_task(conn, project, "t", "p", allowed_tools="WebSearch, Edit", agent_id=agent)
    assert opt(command(conn, task_id), "--allowed-tools") == "Bash(git *) WebSearch Edit"


def test_instructions_go_into_the_system_prompt_as_a_block(conn, project):
    agent = store.create_agent(conn, "Backend", "Backend engineer",
                               instructions="Write tests first.\nNever touch prod.")
    task_id = store.create_task(conn, project, "t", "p", agent_id=agent)
    system = opt(command(conn, task_id), "--append-system-prompt")
    assert system.startswith(runner.SYSTEM_NOTE)
    assert 'Your role and working rules, set by the user (agent "Backend", "Backend engineer")' in system
    assert "Write tests first.\nNever touch prod.\n--- End of your role and working rules ---" in system


def test_plain_default_agent_changes_nothing(conn, project):
    task_id = store.create_task(conn, project, "t", "p", model="haiku", allowed_tools="Read, Edit",
                                permission_mode="acceptEdits")
    task = task_row(conn, task_id)
    today = runner.build_command("claude", task, "sid", ["/x"], "note")
    assert runner.build_command("claude", task, "sid", ["/x"], "note", settings=agents.resolve(conn, task)) == today
    assert "--effort" not in today and "--chrome" not in today
    assert opt(today, "--append-system-prompt") == runner.SYSTEM_NOTE + "\n\nnote"


def test_runs_record_their_agent(conn, project):
    backend = store.create_agent(conn, "Backend")
    once = store.create_task(conn, project, "once", "p", agent_id=backend)
    recurring = store.create_task(conn, project, "rec", "p", schedule="every 1h")
    store.set_project_agent(conn, project, backend)

    assert run_row(conn, store.run_now(conn, once))["agent_id"] == backend
    conn.execute("UPDATE runs SET status = 'ok'")
    store.set_status(conn, once, "todo")
    (taken,) = taskqueue.claim(conn, workers=2)  # the To do queue
    assert run_row(conn, taken)["agent_id"] == backend
    conn.execute("UPDATE runs SET status = 'ok'")

    conn.execute("UPDATE tasks SET next_run_at = 1 WHERE id = ?", (recurring,))
    (scheduled,) = scheduler.claim_due(conn)
    assert run_row(conn, scheduled)["agent_id"] == backend  # through the project

    # a continued run keeps its agent even after the task moved to another one
    conn.execute("UPDATE runs SET status = 'running', session_id = 'sid' WHERE id = ?", (scheduled,))
    store.set_project_agent(conn, project, default_id(conn))
    runner.finish(conn, run_row(conn, scheduled), task_row(conn, recurring), "interrupted", error="x")
    follow = conn.execute("SELECT * FROM runs WHERE id > ? ORDER BY id", (scheduled,)).fetchone()
    assert follow["agent_id"] == backend and follow["resume_session"] == "sid"


def test_a_run_executes_with_its_agent(conn, project, home):
    agent = store.create_agent(conn, "Backend", model="sonnet", effort="low", instructions="Be brief.")
    task_id = store.create_task(conn, project, "t", "hello", agent_id=agent)
    run_id = store.run_now(conn, task_id)
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    argv = json.loads((home / "argv.json").read_text())
    assert opt(argv, "--model") == "sonnet" and opt(argv, "--effort") == "low"
    assert "Be brief." in opt(argv, "--append-system-prompt")
    assert run_row(conn, run_id)["agent_id"] == agent

    # a run queued without an agent gets the task's agent when it starts
    run_id = db.queue_run(conn, task_id, "manual")
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    assert run_row(conn, run_id)["agent_id"] == agent


def test_deleting_an_agent_falls_back(conn, project):
    backend = store.create_agent(conn, "Backend")
    writer = store.create_agent(conn, "Writer")
    store.set_project_agent(conn, project, backend)
    task_id = store.create_task(conn, project, "t", "p", agent_id=writer)
    store.delete_agent(conn, writer)
    assert task_row(conn, task_id)["agent_id"] is None
    assert agents.for_task(conn, task_row(conn, task_id))["name"] == "Backend"
    store.delete_agent(conn, backend)
    assert agents.for_task(conn, task_row(conn, task_id))["name"] == "Claude"


def test_usage_still_names_a_deleted_agent(conn, project):
    from vibetrack import spend
    writer = store.create_agent(conn, "Writer")
    task_id = store.create_task(conn, project, "t", "p", agent_id=writer)
    for agent_id, cost in ((writer, 2.0), (writer, 1.0), (None, 0.5)):
        conn.execute("INSERT INTO runs (task_id, trigger, attempt, queued_at, status, agent_id, cost_usd) "
                     "VALUES (?, 'manual', 1, ?, 'ok', ?, ?)", (task_id, db.now(), agent_id, cost))
    conn.commit()
    store.delete_agent(conn, writer)
    rows = {r["name"]: (r["runs"], r["cost"]) for r in spend.summary(conn, days=7)["by_agent"]}
    # the nameless run is from before names were kept: its agent is gone too
    assert rows == {"Writer (deleted)": (2, 3.0), "Deleted agent": (1, 0.5)}


def test_deleting_an_agent_with_an_active_run_is_refused(conn, project):
    backend = store.create_agent(conn, "Backend")
    task_id = store.create_task(conn, project, "t", "p", agent_id=backend)
    run_id = store.run_now(conn, task_id)
    with pytest.raises(store.Invalid, match="running"):
        store.delete_agent(conn, backend)
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = ?", (run_id,))
    store.delete_agent(conn, backend)
    assert run_row(conn, run_id)["agent_id"] is None


# ------------------------------------------------------------- browser


def test_chrome_only_when_the_agent_or_the_task_turns_it_on(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    cmd = command(conn, task_id)
    assert "--chrome" not in cmd and "--no-chrome" not in cmd
    assert agents.BROWSER_NOTE not in opt(cmd, "--append-system-prompt")

    store.update_task(conn, task_id, use_browser=True)
    cmd = command(conn, task_id)
    assert "--chrome" in cmd and agents.BROWSER_NOTE in opt(cmd, "--append-system-prompt")
    assert opt(cmd, "--allowed-tools") is None  # auto mode needs no allow rule

    store.update_task(conn, task_id, use_browser=False)
    browsing = store.create_agent(conn, "Researcher", use_browser=True)
    store.set_task_agent(conn, task_id, browsing)
    assert "--chrome" in command(conn, task_id)


@pytest.mark.parametrize("mode", ["default", "acceptEdits"])
def test_strict_access_with_browser_allows_the_chrome_tools(conn, project, mode):
    agent = store.create_agent(conn, "Locked", permission_mode=mode, use_browser=True, allowed_tools="Read")
    task_id = store.create_task(conn, project, "t", "p", agent_id=agent)
    cmd = command(conn, task_id)
    assert "--chrome" in cmd and opt(cmd, "--allowed-tools") == f"Read mcp__claude-in-chrome__* {agents.TRACKER_TOOLS}"
    # the task's own browser flag under a task-locked mode, without any agent tools
    task2 = store.create_task(conn, project, "t2", "p", permission_mode=mode, use_browser=True)
    assert opt(command(conn, task2), "--allowed-tools") == f"mcp__claude-in-chrome__* {agents.TRACKER_TOOLS}"


# --------------------------------------------------------------- migration


def test_a_database_at_the_previous_version_is_upgraded(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    previous = len(db.MIGRATIONS) - 1
    for script in db.MIGRATIONS[:previous]:
        db.apply_migration(old, script)
    old.execute(f"PRAGMA user_version = {previous}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO repos (project_id, path) VALUES (1, '/x')")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, model, allowed_tools, permission_mode, "
                "created_at, updated_at) VALUES (1, 'once', 't', 'p', 'haiku', 'Read', 'acceptEdits', 1, 1)")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (1, 'manual', 'ok', 1)")
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    task = task_row(conn, 1)
    assert (task["title"], task["agent_id"], task["use_browser"], task["model"]) == ("t", None, 0, "haiku")
    assert conn.execute("SELECT agent_id FROM projects").fetchone()[0] is None
    assert conn.execute("SELECT agent_id FROM runs").fetchone()[0] is None
    assert [tuple(r) for r in conn.execute("SELECT name, is_default, use_browser FROM agents")] == [("Claude", 1, 0)]
    # the old task runs exactly as before
    cmd = runner.build_command("claude", task, "sid", [], None, settings=agents.resolve(conn, task))
    assert cmd == runner.build_command("claude", task, "sid", [], None)
    conn.close()
    db.connect(path).close()  # opening again is a no-op


# ------------------------------------------------------------------- MCP


def test_mcp_get_task_includes_the_agent_and_the_tool_set_is_unchanged(conn, project):
    agent = store.create_agent(conn, "Backend", "Backend engineer", instructions="Tests first.")
    task_id = store.create_task(conn, project, "t", "p", agent_id=agent)
    assert mcp_server.get_task(conn, task_id)["agent"] == {
        "name": "Backend", "role": "Backend engineer", "instructions": "Tests first."}
    assert mcp_server.start_task(conn, f"SITE-{task_id}")["agent"]["name"] == "Backend"
    other = store.create_task(conn, project, "o", "p")
    assert mcp_server.get_task(conn, other)["agent"]["name"] == "Claude"
    tools = anyio.run(mcp_server.build_server().list_tools)
    assert {t.name for t in tools} == mcp_server.TOOL_NAMES
    assert not any("agent" in t.name for t in tools)


# ------------------------------------------------------------------- CLI


def test_cli_agent_list_and_task_add_with_agent(conn, project, capsys):
    store.create_agent(conn, "Backend", "Backend engineer", model="sonnet", use_browser=True)
    cli.main(["agent", "list"])
    out = capsys.readouterr().out
    assert "Claude (default)" in out and "Backend engineer" in out and "sonnet" in out and "browser" in out
    cli.main(["task", "add", "--project", "SITE", "--title", "t", "--prompt", "p", "--agent", "backend"])
    task = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchone()
    assert agents.get(conn, task["agent_id"])["name"] == "Backend"
    with pytest.raises(SystemExit, match="no agent"):
        cli.main(["task", "add", "--project", "SITE", "--title", "t", "--prompt", "p", "--agent", "Nobody"])


# ------------------------------------------------------------------- web


def post(client, url, data, **kwargs):
    return client.post(url, data={"_token": client.token, **data}, follow_redirects=False, **kwargs)


def snapshot(conn):
    return [[tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("agents", "projects", "tasks", "runs")]


def test_agent_pages_render_on_an_empty_database(client):
    page = client.get("/agents")
    assert page.status_code == 200 and "Claude" in page.text and "Default" in page.text
    assert 'href="/agents" aria-current="page"' in page.text
    assert client.get("/agents/new").status_code == 200
    assert client.get("/agents/1/edit").status_code == 200
    assert client.get("/agents/99/edit").status_code == 404
    for url in ("/tasks", "/projects", "/tasks/new?kind=once", "/recurring"):
        assert client.get(url).status_code == 200, url


def test_agent_card_folds_the_rules_and_escapes_them(client, conn):
    store.create_agent(conn, "Backend", instructions="<b>Tests</b> first.\nThen the linter.")
    cards = client.get("/agents").text
    assert 'class="psection pfold acard-rules-fold"' in cards and "Working rules" in cards
    assert "&lt;b&gt;Tests&lt;/b&gt; first." in cards and "<b>Tests</b>" not in cards
    assert "Runs this week" in cards and "Runs in 7 days" not in cards


def test_create_edit_and_delete_an_agent(client, conn):
    created = post(client, "/agents", {
        "name": "Backend", "role": "Backend engineer", "color": "3", "model": "sonnet", "effort": "high",
        "permission_mode": "acceptEdits", "tool_preset": ["shell", "browser"], "allowed_tools": "Read",
        "instructions": "Tests first.",
    })
    assert created.status_code == 303
    agent = conn.execute("SELECT * FROM agents WHERE name = 'Backend'").fetchone()
    assert (agent["color"], agent["model"], agent["effort"], agent["permission_mode"], agent["allowed_tools"],
            agent["use_browser"]) == (3, "sonnet", "high", "acceptEdits", "Bash Read", 1)

    form = client.get(f"/agents/{agent['id']}/edit").text
    assert 'name="tool_preset" value="shell" checked' in form
    assert 'name="tool_preset" value="browser" aria-describedby="browser-hint" checked' in form
    assert 'name="effort" value="high" checked' in form and 'name="color" value="3" checked' in form
    assert "Tests first." in form

    cards = client.get("/agents").text
    assert "Backend engineer" in cards and "sonnet" in cards and "Browser (Chrome)" in cards
    assert "Edits only" in cards and "Shell" in cards

    updated = post(client, f"/agents/{agent['id']}", {"name": "Backend", "role": "", "color": "1",
                                                     "permission_mode": "auto", "effort": "", "model": ""})
    assert updated.status_code == 303
    agent = agents.get(conn, agent["id"])
    assert (agent["use_browser"], agent["allowed_tools"], agent["effort"]) == (0, None, None)

    bad = post(client, "/agents", {"name": "backend", "permission_mode": "auto"})
    assert bad.status_code == 422 and "already exists" in bad.text
    bad = post(client, "/agents", {"name": "Other", "model": "x y", "permission_mode": "auto"})
    assert bad.status_code == 422 and 'aria-invalid="true" aria-describedby="e-model"' in bad.text

    assert post(client, f"/agents/{agent['id']}/default", {}).status_code == 303
    assert agents.default(conn)["id"] == agent["id"]
    refused = post(client, f"/agents/{agent['id']}/delete", {})
    assert refused.status_code == 422 and "cannot be deleted" in refused.text
    assert post(client, "/agents/1/delete", {}).status_code == 303
    assert agents.get(conn, 1) is None


def test_max_parallel_defaults_to_one_and_stays_between_1_and_5(conn):
    assert agents.max_parallel(agents.default(conn)) == 1
    agent = store.create_agent(conn, "Backend", max_parallel=5)
    assert agents.get(conn, agent)["max_parallel"] == 5
    store.update_agent(conn, agent, max_parallel="2")
    assert agents.get(conn, agent)["max_parallel"] == 2
    store.update_agent(conn, agent, max_parallel="")  # an empty field is the default
    assert agents.get(conn, agent)["max_parallel"] == 1
    for bad in (0, 6, -1, "many", "2.5", True):
        with pytest.raises(store.Invalid, match="from 1 to 5") as error:
            store.update_agent(conn, agent, max_parallel=bad)
        assert error.value.field == "max_parallel"
    with pytest.raises(store.Invalid, match="from 1 to 5"):
        store.create_agent(conn, "Other", max_parallel=9)
    assert agents.get(conn, agent)["max_parallel"] == 1
    # the database refuses a value out of range too
    with pytest.raises(Exception, match="CHECK"):
        conn.execute("UPDATE agents SET max_parallel = 7 WHERE id = ?", (agent,))


def test_the_agent_form_has_tasks_at_once(client, conn):
    form = client.get("/agents/new?blank=1").text
    assert 'name="max_parallel"' in form and 'min="1" max="5"' in form
    assert "Tasks at once" in form and "subscription limit faster" in form
    created = post(client, "/agents", {"name": "Backend", "permission_mode": "auto", "max_parallel": "3"})
    assert created.status_code == 303
    agent = conn.execute("SELECT * FROM agents WHERE name = 'Backend'").fetchone()
    assert agent["max_parallel"] == 3
    assert 'name="max_parallel"' in client.get(f"/agents/{agent['id']}/edit").text
    assert 'value="3"' in client.get(f"/agents/{agent['id']}/edit").text
    # a post without the field leaves the value alone
    post(client, f"/agents/{agent['id']}", {"name": "Backend", "permission_mode": "auto"})
    assert agents.get(conn, agent["id"])["max_parallel"] == 3
    bad = post(client, f"/agents/{agent['id']}", {"name": "Backend", "permission_mode": "auto", "max_parallel": "6"})
    assert bad.status_code == 422 and 'aria-describedby="a-parallel-hint e-max_parallel"' in bad.text
    assert agents.get(conn, agent["id"])["max_parallel"] == 3


def test_agent_posts_need_the_token(client, conn):
    before = snapshot(conn)
    assert client.post("/agents", data={"name": "X"}).status_code == 403
    assert client.post("/agents/1/delete", data={}).status_code == 403
    assert client.post("/agents/1", data={"_token": "nope", "name": "Y"}).status_code == 403
    assert snapshot(conn) == before


def test_gets_never_change_data(client, conn, project):
    store.create_task(conn, project, "t", "p")
    before = snapshot(conn)
    for url in ("/agents", "/agents/new", "/agents/1/edit", "/tasks/1", "/tasks/new?kind=once&agent=1",
                "/projects/1/edit", "/tasks", "/agents/1/delete", "/agents/1/default"):
        client.get(url)
    assert snapshot(conn) == before


def test_text_is_escaped(client, conn, project):
    evil = "<script>alert(1)</script>"
    agent = store.create_agent(conn, "<b>x</b>", evil[:60], instructions=evil)
    task_id = store.create_task(conn, project, "t", "p", agent_id=agent)
    store.run_now(conn, task_id)
    for url in ("/agents", f"/agents/{agent}/edit", f"/tasks/{task_id}", "/tasks", "/tasks/new?kind=once",
                f"/tasks/{task_id}/edit", "/projects", "/projects/1/edit"):
        text = client.get(url).text
        assert "<script>alert" not in text and "<b>x</b>" not in text, url
    assert "&lt;script&gt;" in client.get("/agents").text


def test_switching_a_task_agent(client, conn, project):
    backend = store.create_agent(conn, "Backend", "Backend engineer", model="sonnet")
    task_id = store.create_task(conn, project, "t", "p")
    page = client.get(f"/tasks/{task_id}").text
    assert 'id="h-agent"' in page and "Claude" in page and "default agent" in page

    response = client.post(f"/tasks/{task_id}/agent", data={"agent_id": str(backend)},
                           headers={"HX-Request": "true", "X-VT-Token": client.token})
    assert response.status_code == 200 and "Backend engineer" in response.text and "sonnet" in response.text
    assert task_row(conn, task_id)["agent_id"] == backend
    assert client.post(f"/tasks/{task_id}/agent", data={"agent_id": str(backend)}).status_code == 403
    missing = post(client, f"/tasks/{task_id}/agent", {"agent_id": "999"})
    assert missing.status_code == 422 and task_row(conn, task_id)["agent_id"] == backend

    board = client.get("/tasks").text
    assert 'class="card-agent"' in board and "Backend" in board
    post(client, f"/tasks/{task_id}/agent", {"agent_id": str(default_id(conn))})
    assert 'class="card-agent"' not in client.get("/tasks").text  # the default agent keeps cards clean


def test_project_agent_preselects_in_the_task_forms(client, conn, project):
    backend = store.create_agent(conn, "Backend")
    assert post(client, f"/projects/{project}/agent",
                {"agent_id": str(backend), "next": f"/projects/{project}/edit"}).status_code == 303
    assert conn.execute("SELECT agent_id FROM projects").fetchone()[0] == backend
    # the task pickers offer actors (agents and people); the project page, agents
    actor = store.get_agent(conn, backend)["actor_id"]
    selected = f'<option value="{actor}" selected>Backend</option>'
    assert selected in client.get("/tasks/new?kind=once&project=SITE").text
    assert selected in client.get("/tasks").text  # the dialog
    assert f'data-agent-id="{actor}"' in client.get("/tasks").text
    assert f'<option value="{backend}" selected>Backend</option>' in client.get(f"/projects/{project}/edit").text
    projects = client.get("/projects").text
    assert 'class="pcard-agent"' in projects and "Backend" in projects
    # "New task with this agent" picks it and stops following the project
    assert 'selected>Claude · General</option>' in client.get(
        f"/tasks/new?kind=once&project=SITE&agent={default_id(conn)}").text
    # the default agent stored on a project is NULL: the project follows the default
    post(client, f"/projects/{project}/agent", {"agent_id": str(default_id(conn))})
    assert conn.execute("SELECT agent_id FROM projects").fetchone()[0] is None


def test_task_form_saves_agent_and_browser(client, conn, project):
    backend = store.create_agent(conn, "Backend")
    created = post(client, "/tasks", {"kind": "once", "project_id": str(project), "title": "t", "prompt": "p",
                                      "agent_id": str(backend), "permission_mode": "auto",
                                      "tool_preset": ["browser"], "timeout_sec": "1800"})
    assert created.status_code == 303
    task = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchone()
    assert (task["agent_id"], task["use_browser"]) == (backend, 1)
    form = client.get(f"/tasks/{task['id']}/edit").text
    assert 'name="tool_preset" value="browser" aria-describedby="browser-hint" checked' in form
    assert f'<option value="{store.get_agent(conn, backend)["actor_id"]}" selected>Backend</option>' in form
    assert "Same as agent" in form and "Browser (Chrome)" in form
    assert "on (Chrome)" in client.get(f"/tasks/{task['id']}").text

    saved = post(client, f"/tasks/{task['id']}", {"project_id": str(project), "title": "t", "prompt": "p",
                                                  "permission_mode": "auto", "timeout_sec": "1800"})
    assert saved.status_code == 303
    task = task_row(conn, task["id"])
    assert (task["agent_id"], task["use_browser"]) == (backend, 0)  # no agent field: agent kept

    # the board dialog: agent picked, browser untouched
    response = client.post("/tasks", data={"_token": client.token, "kind": "once", "ctx": "list",
                                           "project_id": str(project), "title": "quick", "agent_id": str(backend)},
                           headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert task_row(conn, conn.execute("SELECT max(id) FROM tasks").fetchone()[0])["agent_id"] == backend


def test_board_shows_the_named_agent_on_a_live_run(client, conn, project):
    backend = store.create_agent(conn, "Backend", color=3)
    task_id = store.create_task(conn, project, "t", "p", agent_id=backend)
    run_id = store.run_now(conn, task_id)
    session = "0b0e6f0e-1111-4222-8333-444455556666"
    conn.execute("UPDATE runs SET status = 'running', started_at = ?, session_id = ? WHERE id = ?",
                 (db.now(), session, run_id))
    board = client.get("/tasks").text
    assert "Backend is working" in board and "Juno" not in board
    cards = client.get("/agents").text
    assert "1 working" in cards and "pcard-live" in cards
    run_page = client.get(f"/runs/{run_id}").text
    assert "Backend" in run_page and "Juno" not in run_page

    # the default agent is shown as itself, never as a made-up session name
    plain = store.create_task(conn, project, "u", "p")
    other = store.run_now(conn, plain)
    session = "1b0e6f0e-1111-4222-8333-444455556666"
    conn.execute("UPDATE runs SET status = 'running', started_at = ?, session_id = ? WHERE id = ?",
                 (db.now(), session, other))
    name = agents.identity(session)["name"]
    board = client.get("/tasks").text
    assert "Claude is working" in board and name not in board


def test_agent_settings_keep_all_mcp_options_and_existing_rules(client, conn, home, monkeypatch):
    names = [f"connector-{i:02}" for i in range(40)]
    (home / ".claude.json").write_text(json.dumps({"mcpServers": dict.fromkeys(names, {})}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    agent_id = store.create_agent(conn, name="Research", allowed_tools="mcp__connector-39__* Read")
    page = client.get(f"/agents/{agent_id}/edit").text
    assert page.count('data-mcp-option') == 40
    assert '1 / 40 allowed' in page
    assert 'value="mcp:connector-39" checked' in page
    assert '<details class="custom-tools" open>' in page
    assert 'name="allowed_tools" value="Read"' in page


def test_done_card_keeps_the_agent_that_did_the_work(client, conn, project):
    backend = store.create_agent(conn, name="Backend", role="Backend engineer", color=1)
    task_id = store.create_task(conn, project, "Ship it", "p", agent_id=backend)
    run_id = store.run_now(conn, task_id)
    session = "2b0e6f0e-1111-4222-8333-444455556666"
    conn.execute("UPDATE runs SET status = 'ok', outcome = 'done', session_id = ?, started_at = ?, "
                 "finished_at = ? WHERE id = ?", (session, db.now() - 9, db.now(), run_id))
    conn.execute("UPDATE tasks SET status = 'done', claimed_at = ?, claimed_session = ? WHERE id = ?",
                 (db.now() - 9, session, task_id))
    board = client.get("/tasks").text
    assert "Backend finished it" in board and "Claude finished it" not in board
    page = client.get(f"/tasks/{task_id}").text
    runbox = page.split('id="runbox"')[1].split('id="run-runbox')[0]
    assert "<strong>Backend</strong>" in runbox and "<strong>Claude</strong>" not in runbox

    # a session no run knows (an interactive Claude Code session) stays "Claude"
    other = store.create_task(conn, project, "By hand", "p")
    conn.execute("UPDATE tasks SET status = 'done', claimed_at = ?, claimed_session = ? WHERE id = ?",
                 (db.now(), "3b0e6f0e-1111-4222-8333-444455556666", other))
    assert "Claude finished it" in client.get("/tasks").text


def test_the_trackers_own_tools_are_allowed_in_every_access_mode():
    """A Locked agent (a Product Owner) still reads the tracker and files new
    tasks in Backlog; the tools that change a task's status are not given."""
    for mode in ("default", "acceptEdits"):
        tools = agents.with_browser_tools(
            {"use_browser": False, "permission_mode": mode, "allowed_tools": "Edit(marketing/**)"})["allowed_tools"]
        assert "Edit(marketing/**)" in tools.split() and "mcp__vibetrack__create_task" in tools.split()
        assert "mcp__vibetrack__list_tasks" in tools and "complete_task" not in tools and "start_task" not in tools
    auto = agents.with_browser_tools({"use_browser": False, "permission_mode": "auto", "allowed_tools": None})
    assert auto["allowed_tools"] is None  # Auto needs no allow-list
