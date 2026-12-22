"""The MCP server: tool functions, the exposed tool set, and a real stdio
round trip through the SDK client."""

import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from vibetrack import actors, agents, db, mcp_server, store, taskqueue

SRC = str(Path(__file__).parent.parent / "src")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    monkeypatch.delenv(mcp_server.SESSION_ENV, raising=False)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def data(conn, home):
    api, web, other = home / "api", home / "web", home / "other"
    for path in (api, web, other):
        path.mkdir()
    land = store.create_project(conn, "Landing", "LAND", [str(web), str(api)], ["frontend", "backend"])
    misc = store.create_project(conn, "Misc", "MISC", [str(other)])
    once = store.create_task(conn, land, "Fix the footer", "Fix the footer links.")
    done = store.create_task(conn, land, "Old one", "done already")
    store.set_status(conn, done, "done")
    recurring = store.create_task(conn, land, "Deps", "check deps", schedule="daily 09:00")
    other_task = store.create_task(conn, misc, "Misc task", "something")
    return {"land": land, "misc": misc, "once": once, "done": done, "recurring": recurring,
            "other": other_task, "other_number": 1, "web": web, "api": api, "other_dir": other}


def ids(result):
    return [t["id"] for t in result["tasks"]]


# ------------------------------------------------------------------ tools


def test_exposed_tools_are_exactly_the_safe_set():
    tools = anyio.run(mcp_server.build_server().list_tools)
    assert {t.name for t in tools} == mcp_server.TOOL_NAMES == {
        "list_projects", "list_tasks", "get_task", "start_task",
        "complete_task", "block_task", "add_comment", "create_task", "review_task",
    }
    # None of them can take a schedule, model, tools, budget or enabled flag.
    for tool in tools:
        assert not set(tool.input_schema.get("properties", {})) & {
            "schedule", "model", "allowed_tools", "max_budget_usd", "enabled", "timeout_sec",
        }, tool.name


def test_list_projects_has_repo_labels(conn, data):
    projects = mcp_server.list_projects(conn)["projects"]
    land = next(p for p in projects if p["key"] == "LAND")
    assert [(r["path"], r["label"]) for r in land["repositories"]] == [
        (str(data["web"].resolve()), "frontend"), (str(data["api"].resolve()), "backend"),
    ]


def test_list_tasks_scope_follows_the_working_directory(conn, data):
    (data["api"] / "src").mkdir()
    inside = mcp_server.list_tasks(conn, cwd=str(data["api"] / "src"))
    assert set(ids(inside)) == {f"LAND-{data['once']}", f"LAND-{data['recurring']}"}
    assert "Only project LAND" in inside["scope"] and "all_projects=true" in inside["scope"]
    everywhere = mcp_server.list_tasks(conn, cwd=str(data["api"]), all_projects=True)
    assert f"MISC-{data['other_number']}" in ids(everywhere) and "scope" not in everywhere
    outside = mcp_server.list_tasks(conn, cwd="/")
    assert f"MISC-{data['other_number']}" in ids(outside) and "scope" not in outside
    closed = mcp_server.list_tasks(conn, cwd="/", include_closed=True)
    assert f"LAND-{data['done']}" in ids(closed) and f"LAND-{data['done']}" not in ids(outside)
    only = mcp_server.list_tasks(conn, cwd=str(data["api"]), project="misc", kind="once")
    assert ids(only) == [f"MISC-{data['other_number']}"]
    row = next(t for t in outside["tasks"] if t["kind"] == "recurring")
    assert row["schedule"] == "daily 09:00" and row["status"] == "enabled" and row["next_run"]
    with pytest.raises(store.Invalid):
        mcp_server.list_tasks(conn, kind="weekly")
    with pytest.raises(store.NotFound):
        mcp_server.list_tasks(conn, project="NOPE")


def test_task_ids_and_errors(conn, data):
    once = data["once"]
    assert mcp_server.get_task(conn, f"LAND-{once}")["id"] == f"LAND-{once}"
    assert mcp_server.get_task(conn, str(once))["title"] == "Fix the footer"
    assert mcp_server.get_task(conn, f"land-{once}")["id"] == f"LAND-{once}"
    # MISC-1 is MISC's own first task, not task 1 of LAND
    assert mcp_server.get_task(conn, f"MISC-{once}")["title"] == "Misc task"
    with pytest.raises(store.Invalid, match="belongs to project LAND"):
        mcp_server.get_task(conn, f"MISC-{data['recurring']}")
    with pytest.raises(store.NotFound):
        mcp_server.get_task(conn, "LAND-999")
    with pytest.raises(store.Invalid, match="bad task id"):
        mcp_server.get_task(conn, "LAND-12; DROP TABLE")


def test_a_task_is_named_by_its_number_in_its_project(conn, data):
    # MISC's first task has global id 4, but its number is 1
    assert data["other"] == 4
    assert mcp_server.get_task(conn, "MISC-1")["id"] == "MISC-1"
    created = mcp_server.create_task(conn, "MISC", "Second", "p")
    assert created["id"] == "MISC-2"
    assert mcp_server.create_task(conn, "LAND", "Fourth", "p", repository="backend")["id"] == "LAND-4"
    assert {t["id"] for t in mcp_server.list_tasks(conn, project="MISC")["tasks"]} == {"MISC-1", "MISC-2"}
    assert mcp_server.add_comment(conn, "MISC-2", "hello")["id"] == "MISC-2"
    started = mcp_server.start_task(conn, "MISC-2")
    assert started["id"] == "MISC-2" and started["status"] == "in_progress"
    assert mcp_server.complete_task(conn, "misc-2", "done")["id"] == "MISC-2"
    # a subtask and a dependency are named the same way
    sub = mcp_server.create_task(conn, "MISC", "Sub", "p", parent="MISC-1", depends_on=["MISC-2"])
    assert sub["id"] == "MISC-3" and sub["parent"] == "MISC-1"
    assert mcp_server.get_task(conn, "MISC-1")["subtasks"] == [{"id": "MISC-3", "title": "Sub", "status": "backlog"}]


def test_an_old_reference_still_finds_its_task(conn, data):
    # MISC-4 was this task's name while the number was the global id
    assert mcp_server.get_task(conn, f"MISC-{data['other']}")["id"] == "MISC-1"
    assert mcp_server.get_task(conn, str(data["other"]))["id"] == "MISC-1"
    # when MISC also has a task numbered 4, the number wins over the old id
    for title in ("two", "three", "four"):
        mcp_server.create_task(conn, "MISC", title, "p")
    assert mcp_server.get_task(conn, "MISC-4")["title"] == "four"
    assert mcp_server.get_task(conn, "4")["title"] == "Misc task"  # outside any project: the global id


def test_a_bare_number_means_the_project_of_the_working_directory(conn, data):
    mcp_server.create_task(conn, "MISC", "Second", "p")
    inside = str(data["other_dir"])
    assert mcp_server.get_task(conn, "2", cwd=inside)["id"] == "MISC-2"
    assert mcp_server.get_task(conn, "1", cwd=inside)["id"] == "MISC-1"
    assert mcp_server.get_task(conn, "2")["id"] == "LAND-2"  # no project: the global id, as before
    assert mcp_server.get_task(conn, "2", cwd="/")["id"] == "LAND-2"
    # a number the project does not have falls back to the global id
    assert mcp_server.get_task(conn, "3", cwd=inside)["id"] == "LAND-3"
    assert mcp_server.add_comment(conn, "2", "hi", cwd=inside)["id"] == "MISC-2"
    assert mcp_server.start_task(conn, "2", cwd=inside)["id"] == "MISC-2"
    assert mcp_server.complete_task(conn, "2", "ok", cwd=inside)["id"] == "MISC-2"


def test_a_task_of_another_project_is_named_in_the_error(conn, data):
    with pytest.raises(store.Invalid, match=r"task id 3 belongs to project LAND \(LAND-3\), not MISC"):
        mcp_server.get_task(conn, "MISC-3")
    with pytest.raises(store.NotFound, match="no task MISC-9"):
        mcp_server.get_task(conn, "MISC-9")
    with pytest.raises(store.NotFound, match="no project 'NOPE'"):
        mcp_server.add_comment(conn, "NOPE-99", "x")


def test_ref_is_the_project_key_and_the_number(conn, data):
    row = mcp_server.find_task(conn, data["other"])
    assert (row["id"], row["number"]) == (4, 1)
    assert mcp_server.ref(row) == "MISC-1"


def test_get_task_payload(conn, data):
    store.add_comment(conn, data["once"], "note", actors.owner_id(conn))
    task = mcp_server.get_task(conn, data["once"])
    assert task["prompt"] == "Fix the footer links." and task["status"] == "todo"
    assert task["project"] == {"key": "LAND", "name": "Landing"}
    assert [(r["label"], r["main"]) for r in task["repositories"]] == [("frontend", True), ("backend", False)]
    assert task["activity"][0]["body"] == "note"
    # the feed names the author from its actor, with the kind
    assert (task["activity"][0]["author"], task["activity"][0]["author_kind"]) == ("You", "human")


def test_start_and_complete_a_one_off_task(conn, data):
    once = data["once"]
    started = mcp_server.start_task(conn, f"LAND-{once}", "sess-1")
    assert started["status"] == "in_progress" and started["prompt"] == "Fix the footer links."
    assert (started["activity"][0]["author"], started["activity"][0]["author_kind"]) == ("Claude", "agent")
    done = mcp_server.complete_task(conn, once, "  Fixed the links.\nAll good.  ", "sess-1")
    assert done == {"id": f"LAND-{once}", "status": "review", "summary": "Fixed the links.\nAll good.",
                    "note": "The task is in Review: the user reviews it and closes it."}
    assert store.get_task(conn, once)["status"] == "review"
    comments = conn.execute("SELECT a.kind, a.name, c.body, c.session_id FROM comments c "
                            "JOIN actors a ON a.id = c.actor_id WHERE c.task_id = ? ORDER BY c.id",
                            (once,)).fetchall()
    assert [tuple(c) for c in comments] == [
        ("agent", "Claude", "Started working on this task.", "sess-1"),
        ("agent", "Claude", "Fixed the links.\nAll good.", "sess-1"),
    ]


def test_a_session_writes_as_the_agent_of_the_task(conn, data):
    # the task's agent, else its project's, else the default agent; a person's task too
    backend = store.create_agent(conn, "Backend")
    store.set_task_agent(conn, data["once"], backend)
    mcp_server.add_comment(conn, data["once"], "from a session", "sess-1")
    mcp_server.add_comment(conn, data["recurring"], "default one")
    ann = store.create_person(conn, "Ann")
    store.set_task_assignee(conn, data["once"], ann)
    mcp_server.add_comment(conn, data["once"], "on a person's task")
    rows = conn.execute("SELECT a.kind, a.name, c.session_id FROM comments c JOIN actors a ON a.id = c.actor_id "
                        "ORDER BY c.id").fetchall()
    assert [tuple(r) for r in rows] == [("agent", "Backend", "sess-1"), ("agent", "Claude", None),
                                        ("agent", "Claude", None)]
    feed = mcp_server.get_task(conn, data["once"])["activity"]
    assert [(a["author"], a["author_kind"]) for a in feed] == [("Claude", "agent"), ("Backend", "agent")]


def snapshot(conn, task_id):
    task = store.get_task(conn, task_id)
    comments = conn.execute("SELECT count(*) FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0]
    return task["status"], task["claimed_at"], task["claimed_session"], comments


@pytest.mark.parametrize("run_status", ["queued", "running"])
def test_a_task_the_agent_runs_cannot_be_started_or_completed(conn, data, run_status):
    once = data["once"]
    conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (?, 'manual', ?, 0)",
                 (once, run_status))
    before = snapshot(conn, once)
    for call in (lambda: mcp_server.start_task(conn, f"LAND-{once}", "sess-1"),
                 lambda: mcp_server.complete_task(conn, once, "Done.", "sess-1")):
        with pytest.raises(store.Invalid, match="agent is running this task"):
            call()
    assert snapshot(conn, once) == before == ("todo", None, None, 0)
    # Notes are still welcome while the agent works.
    mcp_server.add_comment(conn, once, "fyi")
    # Once the run is over the task can be taken.
    conn.execute("UPDATE runs SET status = 'ok' WHERE task_id = ?", (once,))
    assert mcp_server.start_task(conn, once, "sess-1")["status"] == "in_progress"


@pytest.mark.parametrize("status", ["done", "canceled"])
def test_a_closed_task_is_not_reopened(conn, data, status):
    task_id = data["done"]
    store.set_status(conn, task_id, status)
    before = snapshot(conn, task_id)
    with pytest.raises(store.Invalid, match=f"This task is {status}"):
        mcp_server.start_task(conn, task_id, "sess-1")
    with pytest.raises(store.Invalid, match=f"This task is {status}"):
        mcp_server.complete_task(conn, task_id, "Done.", "sess-1")
    assert snapshot(conn, task_id) == before


def test_server_refuses_a_busy_task_readably(conn, data):
    conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (?, 'manual', 'running', 0)",
                 (data["once"],))
    refused = call(mcp_server.build_server(), "start_task", {"id": f"LAND-{data['once']}"})
    assert refused.is_error and store.AGENT_BUSY in text_of(refused)
    assert store.get_task(conn, data["once"])["status"] == "todo"


def test_starting_again_from_the_same_session_is_a_no_op(conn, data):
    once = data["once"]
    mcp_server.start_task(conn, once, "sess-1")
    first = snapshot(conn, once)
    again = mcp_server.start_task(conn, once, "sess-1")
    assert again["status"] == "in_progress" and snapshot(conn, once) == first
    # Another session may take it over (e.g. the user resumed elsewhere).
    mcp_server.start_task(conn, once, "sess-2")
    status, _, session, comments = snapshot(conn, once)
    assert (status, session, comments) == ("in_progress", "sess-2", 2)


def test_recurring_tasks_cannot_be_started_or_completed(conn, data):
    recurring = data["recurring"]
    for call in (lambda: mcp_server.start_task(conn, recurring),
                 lambda: mcp_server.complete_task(conn, recurring, "done")):
        with pytest.raises(store.Invalid, match="recurring task"):
            call()
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0
    mcp_server.add_comment(conn, recurring, "looked at it")
    assert conn.execute("SELECT a.kind FROM comments c JOIN actors a ON a.id = c.actor_id").fetchone()[0] == "agent"


def test_validation_limits(conn, data):
    once = data["once"]
    for summary in ("", "   ", "x" * (store.COMMENT_MAX + 1)):
        with pytest.raises(store.Invalid):
            mcp_server.complete_task(conn, once, summary)
    assert store.get_task(conn, once)["status"] == "todo"
    mcp_server.complete_task(conn, once, "x" * store.COMMENT_MAX)
    with pytest.raises(store.Invalid):
        mcp_server.add_comment(conn, once, "x" * (store.COMMENT_MAX + 1))
    with pytest.raises(store.Invalid):
        mcp_server.create_task(conn, "LAND", "", "prompt")
    with pytest.raises(store.Invalid):
        mcp_server.create_task(conn, "LAND", "t" * (store.TITLE_MAX + 1), "prompt")


def test_create_task_makes_a_one_off_in_backlog(conn, data):
    created = mcp_server.create_task(conn, "land", "Later", "Do it later.", "sess-2", repository="frontend")
    assert created["status"] == "backlog" and "To do" in created["note"]
    task_id = store.task_id_by_ref(conn, created["id"])
    task = store.get_task(conn, task_id)
    assert (task["kind"], task["status"], task["schedule"], task["enabled"]) == ("once", "backlog", None, 1)
    # the queue does not take it: a session never starts an agent
    taskqueue.claim(conn, workers=5)
    assert not store.has_active_run(conn, task_id) and store.get_task(conn, task_id)["status"] == "backlog"
    assert conn.execute("SELECT session_id FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == "sess-2"


def test_create_task_without_the_new_parameters_answers_as_before(conn, data):
    created = mcp_server.create_task(conn, "MISC", "Plain", "Just this.")
    assert set(created) == {"id", "status", "kind", "note"}
    row = store.get_task(conn, store.task_id_by_ref(conn, created["id"]))
    assert (row["parent_id"], row["priority"], row["due_at"], row["agent_id"]) == (None, 2, None, None)


def test_create_task_breaks_work_down(conn, data):
    backend = store.create_agent(conn, "Backend", role="API")
    first = mcp_server.create_task(conn, "LAND", "Schema", "Add the table.", repository="frontend")["id"]
    created = mcp_server.create_task(
        conn, "LAND", "API", "Expose it.", "sess-1", parent=f"LAND-{data['once']}", assignee="backend",
        priority="P1", due="2030-03-15", depends_on=[first, f"MISC-{data['other_number']}"],
    )
    assert created["status"] == "backlog"
    assert (created["parent"], created["assignee"], created["priority"], created["due"]) == (
        f"LAND-{data['once']}", {"kind": "agent", "name": "Backend"}, "P1", "2030-03-15")
    # by task id: the MISC task is older
    assert [d["id"] for d in created["depends_on"]] == [f"MISC-{data['other_number']}", first]
    assert created["waiting_for"] == [f"MISC-{data['other_number']}", first]
    task_id = store.task_id_by_ref(conn, created["id"])
    assert store.get_task(conn, task_id)["agent_id"] == backend

    task = mcp_server.get_task(conn, created["id"])
    assert (task["priority"], task["due"], task["parent"], task["assignee"]) == (
        "P1", "2030-03-15", f"LAND-{data['once']}", {"kind": "agent", "name": "Backend"})
    assert task["agent"]["name"] == "Backend" and task["subtasks"] == []
    parent = mcp_server.get_task(conn, f"LAND-{data['once']}")
    assert parent["subtasks"] == [{"id": created["id"], "title": "API", "status": "backlog"}]
    assert (parent["priority"], parent["due"], parent["parent"], parent["depends_on"]) == ("P2", None, None, [])

    listed = {t["id"]: t for t in mcp_server.list_tasks(conn, project="LAND")["tasks"]}
    assert listed[created["id"]]["depends_on"] == [f"MISC-{data['other_number']}", first]
    assert listed[created["id"]]["assignee"] == {"kind": "agent", "name": "Backend"} and listed[created["id"]]["priority"] == "P1"
    assert listed[f"LAND-{data['once']}"]["subtasks"] == [created["id"]]
    assert "parent" not in listed[first] and "due" not in listed[first]
    # a session still never starts anything
    taskqueue.claim(conn, workers=5)
    assert not store.has_active_run(conn, task_id)


def test_get_task_and_list_tasks_name_the_assignee_with_its_kind(conn, data):
    once = f"LAND-{data['once']}"
    # an agent: the assignee and the agent fields the task always had
    task = mcp_server.get_task(conn, once)
    assert task["assignee"] == {"kind": "agent", "name": "Claude"}
    assert task["agent"] == {"name": "Claude", "role": "General", "instructions": ""}
    assert "assignee" not in {t["id"]: t for t in mcp_server.list_tasks(conn, project="LAND")["tasks"]}[once]
    recurring = mcp_server.get_task(conn, f"LAND-{data['recurring']}")
    assert recurring["assignee"] == {"kind": "agent", "name": "Claude"} and recurring["agent"]["name"] == "Claude"
    # a person: no agent, and a note saying so
    ann = store.create_person(conn, "Ann", "ann@example.com")
    store.set_task_assignee(conn, data["once"], ann)
    task = mcp_server.get_task(conn, once)
    assert task["assignee"] == {"kind": "human", "name": "Ann"}
    assert "agent" not in task and "a person" in task["note"]
    listed = {t["id"]: t for t in mcp_server.list_tasks(conn, project="LAND")["tasks"]}
    assert listed[once]["assignee"] == {"kind": "human", "name": "Ann"}
    started = mcp_server.start_task(conn, once, "sess-1")
    assert started["assignee"] == {"kind": "human", "name": "Ann"}
    # create_task takes a person's name too, and the task stays theirs
    created = mcp_server.create_task(conn, "LAND", "Call the client", "Ask about the copy.", assignee="ann",
                                      repository="frontend")
    assert created["assignee"] == {"kind": "human", "name": "Ann"}
    row = store.get_task(conn, store.task_id_by_ref(conn, created["id"]))
    assert (row["assignee_id"], row["agent_id"], row["status"]) == (ann, None, "backlog")


@pytest.mark.parametrize("kwargs, message", [
    ({"parent": "LAND-999"}, "no task LAND-999"),
    ({"parent": "MISC-{other_number}"}, "same project"),
    ({"assignee": "Nobody"}, "no agent or person 'Nobody'; known: Claude, You"),
    ({"priority": "P7"}, "priority is P0"),
    ({"due": "next friday"}, "ISO date"),
    ({"depends_on": ["LAND-999"]}, "no task LAND-999"),
    ({"depends_on": ["MISC-{recurring}"]}, "belongs to project LAND"),
])
def test_create_task_refuses_bad_breakdowns_and_saves_nothing(conn, data, kwargs, message):
    kwargs = {k: (v.format(**data) if isinstance(v, str) else [x.format(**data) for x in v])
              for k, v in kwargs.items()}
    before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    with pytest.raises(store.Invalid, match=message):
        mcp_server.create_task(conn, "LAND", "T", "p", **{"repository": "frontend", **kwargs})
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before


def test_server_create_task_takes_the_new_parameters(conn, data):
    server = mcp_server.build_server()
    plain = call(server, "create_task", {"project": "MISC", "title": "Plain", "prompt": "p"})
    assert not plain.is_error and set(json.loads(text_of(plain))) == {"id", "status", "kind", "note"}
    first = json.loads(text_of(call(server, "create_task", {
        "project": "LAND", "title": "First", "prompt": "p", "parent": f"LAND-{data['once']}"})))["id"]
    sub = call(server, "create_task", {"project": "LAND", "title": "Sub", "prompt": "p",
                                       "parent": f"LAND-{data['once']}", "priority": 0,
                                       "due": "2030-01-01", "depends_on": [first]})
    assert not sub.is_error, text_of(sub)
    payload = json.loads(text_of(sub))
    assert (payload["parent"], payload["priority"], payload["waiting_for"]) == (
        f"LAND-{data['once']}", "P0", [first])
    bad = call(server, "create_task", {"project": "MISC", "title": "Bad", "prompt": "p", "assignee": "Ghost"})
    assert bad.is_error and "no agent or person 'Ghost'" in text_of(bad)


# -------------------------------------------------------------- the server


def call(server, name, args):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)
    return anyio.run(go)


def text_of(result):
    return "".join(getattr(c, "text", "") for c in result.content)


def test_server_errors_are_readable_and_session_id_is_stored(conn, data, monkeypatch):
    server = mcp_server.build_server()
    refused = call(server, "start_task", {"id": f"LAND-{data['recurring']}"})
    assert refused.is_error and "recurring task" in text_of(refused) and "Traceback" not in text_of(refused)
    missing = call(server, "get_task", {"id": "LAND-999"})
    assert missing.is_error and "no task" in text_of(missing)
    monkeypatch.setenv(mcp_server.SESSION_ENV, "0f6c2a1e-7d3b-4c55-9a51-3f2f4f0a9b11")
    ok = call(server, "add_comment", {"id": str(data["once"]), "body": "hello"})
    assert not ok.is_error
    monkeypatch.setenv(mcp_server.SESSION_ENV, "bad id; rm -rf")
    call(server, "add_comment", {"id": str(data["once"]), "body": "again"})
    monkeypatch.delenv(mcp_server.SESSION_ENV)
    call(server, "add_comment", {"id": str(data["once"]), "body": "no session"})
    rows = conn.execute("SELECT session_id FROM comments ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["0f6c2a1e-7d3b-4c55-9a51-3f2f4f0a9b11", None, None]


def test_real_stdio_round_trip(data, home):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "vibetrack", "mcp"], cwd=str(data["api"]),
        env={"VIBETRACK_HOME": str(home / "vt"), "PYTHONPATH": SRC},
    )

    async def go():
        async with Client(params) as client:
            tools = await client.list_tools()
            listed = await client.call_tool("list_tasks", {})
            started = await client.call_tool("start_task", {"id": f"LAND-{data['once']}"})
            return tools, listed, started

    tools, listed, started = anyio.run(go)
    assert {t.name for t in tools.tools} == mcp_server.TOOL_NAMES
    payload = listed.structured_content or json.loads(text_of(listed))
    assert "Only project LAND" in payload["scope"]
    assert f"LAND-{data['once']}" in ids(payload) and f"MISC-{data['other_number']}" not in ids(payload)
    assert not started.is_error
    conn = db.connect()
    assert store.get_task(conn, data["once"])["status"] == "in_progress"
    conn.close()


# -------------------------------------------------------------- review_task


SESSION = "bbbbbbbb-1111-4222-8333-444455556666"


def under_review(conn, data, name="Reviewer"):
    """The task in Review with an agent reviewer whose review run is running in SESSION."""
    agent = store.create_agent(conn, name)
    actor = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (agent,)).fetchone()[0]
    task_id = data["once"]
    store.set_task_reviewer(conn, task_id, actor)
    store.set_status(conn, task_id, "review")
    run = conn.execute("SELECT id FROM runs WHERE task_id = ? AND trigger = 'review'", (task_id,)).fetchone()["id"]
    conn.execute("UPDATE runs SET status = 'running', session_id = ? WHERE id = ?", (SESSION, run))
    return task_id, actor, run


def test_review_task_records_the_verdict_like_a_person_s(conn, data):
    task_id, actor, run = under_review(conn, data)
    out = mcp_server.review_task(conn, f"LAND-{data['once']}", "approve", " fine ", SESSION)
    assert out["verdict"] == "approve" and out["status"] == "done"
    row = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (task_id,)).fetchone()
    assert (row["verdict"], row["body"], row["run_id"], row["reviewer_id"]) == ("approve", "fine", run, actor)


def test_review_task_request_changes_needs_a_text(conn, data):
    task_id, actor, run = under_review(conn, data)
    with pytest.raises(store.Invalid, match="needs a text"):
        mcp_server.review_task(conn, f"LAND-{data['once']}", "request_changes", "", SESSION)
    with pytest.raises(store.Invalid, match="approve or request_changes"):
        mcp_server.review_task(conn, f"LAND-{data['once']}", "reject", "x", SESSION)
    out = mcp_server.review_task(conn, f"LAND-{data['once']}", "request_changes", "Fix the links", SESSION)
    assert out["status"] == "in_progress" and "works on the task" in out["note"]
    assert conn.execute("SELECT count(*) FROM reviews").fetchone()[0] == 1


def test_review_task_works_only_inside_the_tasks_running_review_run(conn, data):
    ref = f"LAND-{data['once']}"
    # a task in Review that a person reviews, a session with no run, a recurring task
    store.set_status(conn, data["once"], "review")
    for sid in (None, SESSION):
        with pytest.raises(store.Invalid, match="not being reviewed by this session"):
            mcp_server.review_task(conn, ref, "approve", None, sid)
    with pytest.raises(store.Invalid, match="recurring"):
        mcp_server.review_task(conn, f"LAND-{data['recurring']}", "approve", None, SESSION)
    task_id, actor, run = under_review(conn, data)
    with pytest.raises(store.Invalid, match="not being reviewed by this session"):
        mcp_server.review_task(conn, ref, "approve", None, "cccccccc-1111-4222-8333-444455556666")
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = ?", (run,))
    with pytest.raises(store.Invalid, match="not being reviewed by this session"):
        mcp_server.review_task(conn, ref, "approve", None, SESSION)
    assert conn.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0


def test_review_task_over_stdio_uses_the_session_of_the_server(home, conn, data, monkeypatch):
    task_id, actor, run = under_review(conn, data)
    monkeypatch.setenv(mcp_server.SESSION_ENV, SESSION)
    server = mcp_server.build_server()
    result = anyio.run(lambda: server.call_tool("review_task", {"id": f"LAND-{task_id}", "verdict": "approve"}))
    assert not getattr(result, "isError", False)
    assert conn.execute("SELECT verdict FROM reviews WHERE task_id = ?", (task_id,)).fetchone()[0] == "approve"


# ----------------------------------------------------------------- Blocked


def test_block_task_moves_a_task_to_blocked_with_the_reason_and_who_hears_of_it(conn, data):
    once = data["once"]
    ann = store.create_person(conn, "Ann")
    store.set_project_escalation(conn, data["land"], ann)
    mcp_server.start_task(conn, f"LAND-{once}", "sess-1")
    out = mcp_server.block_task(conn, f"LAND-{once}", "  I need the staging API key.  ", "sess-1")
    assert out["id"] == f"LAND-{once}" and out["status"] == "blocked" and out["reason"] == "I need the staging API key."
    assert out["escalated_to"] == {"kind": "human", "name": "Ann"}
    row = store.get_task(conn, once)
    assert (row["status"], row["blocked_reason"]) == ("blocked", "I need the staging API key.")
    comment = conn.execute("SELECT author, body, session_id FROM comments WHERE task_id = ? ORDER BY id DESC",
                           (once,)).fetchone()
    assert tuple(comment) == ("Claude", "I need the staging API key.", "sess-1")
    shown = mcp_server.get_task(conn, f"LAND-{once}")
    assert shown["status"] == "blocked"
    assert shown["blocked"] == {"reason": "I need the staging API key.", "escalated_to": {"kind": "human", "name": "Ann"}}
    assert mcp_server.list_tasks(conn, project="LAND")["tasks"][0]["status"] == "blocked"
    # a task that is not blocked has no such key
    other = mcp_server.get_task(conn, f"LAND-{data['recurring']}")
    assert "blocked" not in other and "blocked" not in mcp_server.get_task(conn, f"MISC-{data['other_number']}")


def test_block_task_without_a_project_choice_names_the_owner(conn, data):
    mcp_server.start_task(conn, f"LAND-{data['once']}", "sess-1")
    out = mcp_server.block_task(conn, f"LAND-{data['once']}", "Which branch?", "sess-1")
    assert out["escalated_to"] == {"kind": "human", "name": "You"}


def test_block_task_refuses_what_it_cannot_do_and_changes_nothing(conn, data):
    once = data["once"]
    before = store.get_task(conn, once)["status"]
    with pytest.raises(store.Invalid, match="reason is empty"):
        mcp_server.block_task(conn, f"LAND-{once}", "   ")
    with pytest.raises(store.Invalid, match="recurring task.*cannot be blocked"):
        mcp_server.block_task(conn, f"LAND-{data['recurring']}", "stuck")
    with pytest.raises(store.Invalid, match="done, so it cannot be blocked"):
        mcp_server.block_task(conn, f"LAND-{data['done']}", "stuck")
    with pytest.raises(store.NotFound):
        mcp_server.block_task(conn, "LAND-999", "stuck")
    conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (?, 'manual', 'running', 1)", (once,))
    with pytest.raises(store.Invalid, match="running this task"):
        mcp_server.block_task(conn, f"LAND-{once}", "stuck")
    assert store.get_task(conn, once)["status"] == before and store.get_task(conn, once)["blocked_reason"] is None


def test_the_instructions_tell_a_stuck_agent_to_block_the_task():
    assert "block_task" in mcp_server.INSTRUCTIONS and "Blocked" in mcp_server.INSTRUCTIONS
    assert "then leave the task in progress" not in mcp_server.INSTRUCTIONS


def test_block_task_over_the_wire_takes_a_reason_and_nothing_else():
    tools = {t.name: t for t in anyio.run(mcp_server.build_server().list_tools)}
    schema = tools["block_task"].input_schema
    assert set(schema["properties"]) == {"id", "reason"} and set(schema["required"]) == {"id", "reason"}
    assert schema["properties"]["reason"]["minLength"] == 1


# ------------------------------------- a new task: its repository and who does it


def test_a_new_task_in_a_project_with_several_repositories_names_its_own(conn, data, home):
    with pytest.raises(store.Invalid, match="LAND has several repositories: frontend, backend. Pass repository"):
        mcp_server.create_task(conn, "LAND", "Titles", "Shorten the titles.")
    with pytest.raises(store.Invalid, match="LAND has no repository 'landing'; it has: frontend, backend"):
        mcp_server.create_task(conn, "LAND", "Titles", "Shorten the titles.", repository="landing")
    api = conn.execute("SELECT id FROM repos WHERE label = 'backend'").fetchone()[0]
    # by label, by folder name and by path
    for name in ("Backend", "api", str(home / "api") + "/"):
        created = mcp_server.create_task(conn, "LAND", "Titles", "Shorten the titles.", repository=name)
        assert created["repository"] == str(home / "api")
        assert store.get_task(conn, store.task_id_by_ref(conn, created["id"]))["repo_id"] == api
    # a subtask works where its parent does, unless it names another
    parent = created["id"]
    sub = mcp_server.create_task(conn, "LAND", "Sub", "p", parent=parent)
    assert store.get_task(conn, store.task_id_by_ref(conn, sub["id"]))["repo_id"] == api
    # the run of such a task isolates that folder: it comes first
    assert mcp_server.get_task(conn, created["id"])["repositories"][1]["main"] is True
    # a project with one repository needs no name
    assert "repository" not in mcp_server.create_task(conn, "MISC", "Plain", "p")


def test_list_projects_says_who_a_task_can_be_given_to(conn, data):
    seo = store.create_agent(conn, "SEO", role="SEO analyst", area="marketing")
    listed = mcp_server.list_projects(conn)
    assert {"name": "SEO", "direction": agents.AREA_LABELS["marketing"], "role": "SEO analyst"} in listed["agents"]
    assert {p["key"]: p["agent"] for p in listed["projects"]} == {"LAND": "Claude", "MISC": "Claude"}
    # a task given to nobody says who takes it and who else there is
    plain = mcp_server.create_task(conn, "MISC", "Titles", "p")
    assert "Nobody was named, so Claude" in plain["note"] and "SEO" in plain["note"]
    named = mcp_server.create_task(conn, "MISC", "Titles", "p", assignee="seo")
    assert "Nobody was named" not in named["note"] and named["assignee"] == {"kind": "agent", "name": "SEO"}
    assert seo


def test_a_run_of_the_task_itself_may_say_it_is_blocked_or_done(conn, data):
    """The agent of a run follows the tracker's instructions and calls
    block_task: it is told how the run ends, not refused as a stranger."""
    task = data["once"]
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task,))
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, session_id) VALUES (?, 'running', 'manual', ?, ?)",
                 (task, db.now(), "run-session"))
    conn.commit()
    ref = f"LAND-{task}"
    with pytest.raises(store.Invalid, match="agent is running this task"):
        mcp_server.block_task(conn, ref, "No access.", "another-session")
    assert mcp_server.start_task(conn, ref, "run-session")["status"] == "in_progress"
    said = mcp_server.block_task(conn, ref, "No access to /admin.", "run-session")
    assert said["status"] == "in_progress" and "RESULT: BLOCKED" in said["note"]
    assert "No access to /admin." in [r[0] for r in conn.execute("SELECT body FROM comments WHERE task_id = ?", (task,))]
    done = mcp_server.complete_task(conn, ref, "All done.", "run-session")
    assert done["status"] == "in_progress" and "RESULT: DONE" in done["note"]
    assert store.get_task(conn, task)["status"] == "in_progress"  # the run's end moves it


def test_a_run_hands_its_findings_on_as_a_task_that_starts_by_itself(conn, data):
    epic = store.create_task(conn, data["land"], "Sharing", "Share reports.", repo_id=None)
    api_repo = conn.execute("SELECT id FROM repos WHERE label = 'backend'").fetchone()["id"]
    review = store.create_task(conn, data["land"], "Security review", "Review, change nothing.", parent_id=epic,
                               repo_id=api_repo)
    store.create_agent(conn, "Backend")
    with db.tx(conn):
        conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at, session_id) VALUES (?, 'manual', 'running', 1, 'run-sess')",
                     (review,))
    ref = store.ref_of(conn, review)
    made = mcp_server.create_task(conn, "land", "Fix the findings", "1. Filter on every open.", "run-sess",
                                  depends_on=[ref], assignee="Backend")
    task = store.get_task(conn, store.task_id_by_ref(conn, made["id"]))
    # queued, in the same epic and repository, waiting for the review, and told what the review found
    assert made["status"] == "todo" and "starts by itself" in made["note"]
    assert (task["status"], task["parent_id"], task["repo_id"]) == ("todo", epic, api_repo)
    assert [row["id"] for row in store.dependencies(conn, task["id"])] == [review]
    assert ref in store.follow_up_note(conn, store.get_task(conn, review)) and "create_task" in store.FOLLOW_UP_NOTE
    # another session, or a task that does not wait for the run's own, stays a draft
    assert mcp_server.create_task(conn, "land", "Later", "x", "other-sess", depends_on=[ref],
                                  repository="backend")["status"] == "backlog"
    assert mcp_server.create_task(conn, "land", "Aside", "x", "run-sess", repository="backend")["status"] == "backlog"
    # and a run cannot flood the queue
    for n in range(store.FOLLOW_UP_MAX - 1):
        assert mcp_server.create_task(conn, "land", f"More {n}", "x", "run-sess", depends_on=[ref])["status"] == "todo"
    assert mcp_server.create_task(conn, "land", "Too many", "x", "run-sess", depends_on=[ref],
                                  repository="backend")["status"] == "backlog"
