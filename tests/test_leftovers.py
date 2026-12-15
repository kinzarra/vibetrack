"""Processes an agent left running are traced back to their task and can be stopped."""

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from conftest import logged_in

from vibetrack import db, leftovers, store
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
SESSION = str(uuid.uuid4())  # per test process: the tests run in parallel and scan every process


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def ended_run(conn, session: str = SESSION) -> int:
    repo = Path(os.environ["VIBETRACK_HOME"]).parent / "repo"
    repo.mkdir(exist_ok=True)
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Stand", "start the server", status="backlog")
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, session_id) VALUES (?, 'ok', 'manual', ?, ?)",
                 (task, db.now(), session))
    conn.commit()
    return task


def server(session: str = SESSION):
    """A stand-in for a server an agent started: it carries the run's environment."""
    env = {**os.environ, "VIBETRACK_AGENT_RUN": "1", "CLAUDE_CODE_SESSION_ID": session}
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], env=env)


def wait_for(check, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return False


def test_a_process_left_by_a_run_is_found_shown_and_stopped(conn):
    task = ended_run(conn)
    assert leftovers.for_task(conn, task, fresh=True) == []
    mine, other = server(), server(str(uuid.uuid4()))  # another task's: never touched
    try:
        assert wait_for(lambda: [p["pid"] for p in leftovers.for_task(conn, task, fresh=True)] == [mine.pid])
        found = leftovers.for_task(conn, task, fresh=True)[0]
        assert "time.sleep(120)" in found["command"] and "CLAUDE_CODE_SESSION_ID" not in found["command"]
        app = create_app()
        client = logged_in(app, BASE)
        page = client.get(f"/tasks/{task}").text
        assert "Still running from this task" in page and f'action="/tasks/{task}/stop-left-running"' in page
        done = client.post(f"/tasks/{task}/stop-left-running", data={"_token": app.state.token}, follow_redirects=False)
        assert done.status_code == 303
        assert mine.wait(timeout=10) is not None and other.poll() is None
        assert leftovers.for_task(conn, task, fresh=True) == []
        assert "Still running from this task" not in client.get(f"/tasks/{task}").text
    finally:
        for process in (mine, other):
            process.kill()
            process.wait()


def test_a_run_that_is_still_going_owns_its_processes(conn, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "SESSION", str(uuid.uuid4()))
    task = ended_run(conn, SESSION)
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, session_id) VALUES (?, 'running', 'manual', ?, ?)",
                 (task, db.now(), SESSION))
    conn.commit()
    mine = server(SESSION)
    try:
        time.sleep(0.5)
        assert leftovers.for_task(conn, task, fresh=True) == [] and leftovers.stop(conn, task) == 0
        assert mine.poll() is None
    finally:
        mine.kill()
        mine.wait()


@pytest.fixture
def no_programs_of_mine(monkeypatch):
    """Stop all also stops programs no agent started: a test never reaches the ones really running on this Mac."""
    monkeypatch.setattr(leftovers, "own", lambda conn=None: [])


def test_the_processes_page_lists_every_task_with_what_it_takes_and_stops_one_or_all(conn, tmp_path, no_programs_of_mine):
    session = str(uuid.uuid4())
    task = ended_run(conn, session)
    first, second, stranger = server(session), server(session), server(str(uuid.uuid4()))
    try:
        assert wait_for(lambda: leftovers.overview(conn, fresh=True)["left"] == 2)
        seen = leftovers.overview(conn, fresh=True)
        assert seen["busy"] == 0 and seen["memory"] > 0 and len(seen["groups"]) == 1
        group = seen["groups"][0]
        assert (group["task_id"], group["ref"], group["project"], group["live"]) == (task, "SITE-1", "Site", False)
        assert {p["pid"] for p in group["processes"]} == {first.pid, second.pid}  # a session no run has is not listed
        one = group["processes"][0]
        assert one["memory"] > 0 and one["seconds"] >= 0 and one["folder"] == os.getcwd() and one["agent"] is False
        app = create_app()
        client = logged_in(app, BASE)
        page = client.get("/processes").text
        assert "SITE-1" in page and f"pid {first.pid}" in page and ">Stop all</button>" in page and f"pid {stranger.pid}" not in page
        assert client.get("/partials/processes").status_code == 200
        done = client.post("/processes/stop", data={"_token": app.state.token, "pid": str(first.pid)}, follow_redirects=False)
        assert done.status_code == 303 and done.headers["location"] == "/processes?stopped=1"
        assert first.wait(timeout=10) is not None and second.poll() is None
        # a pid that no agent started is refused, whoever asks
        assert leftovers.stop_process(conn, stranger.pid) == 0 and leftovers.stop_process(conn, os.getpid()) == 0
        done = client.post("/processes/stop", data={"_token": app.state.token}, follow_redirects=False)
        assert done.headers["location"] == "/processes?stopped=1"
        assert second.wait(timeout=10) is not None and stranger.poll() is None
        assert "Agents have nothing running" in client.get("/processes").text
        assert client.post("/processes/stop", data={"pid": "1"}, follow_redirects=False).status_code in (400, 403)
    finally:
        for process in (first, second, stranger):
            process.kill()
            process.wait()


def test_stop_all_leaves_a_run_in_progress_alone_and_the_page_says_whose_it_is(conn, no_programs_of_mine):
    session = str(uuid.uuid4())
    task = ended_run(conn, session)
    mine = server(session)
    conn.execute("INSERT INTO runs (task_id, status, trigger, queued_at, started_at, session_id, pid) "
                 "VALUES (?, 'running', 'manual', ?, ?, ?, ?)", (task, db.now(), db.now(), session, os.getpid()))
    conn.commit()
    try:
        assert wait_for(lambda: leftovers.overview(conn, fresh=True)["busy"] == 2)
        seen = leftovers.overview(conn, fresh=True)
        group = seen["groups"][0]
        assert seen["left"] == 0 and group["live"] is True
        assert [p["agent"] for p in group["processes"]] == [True, False]  # the agent itself first, then what it started
        assert leftovers.stop_all(conn) == 0 and leftovers.stop_process(conn, os.getpid()) == 0
        assert mine.poll() is None
        page = logged_in(create_app(), BASE).get("/processes").text
        assert "Task running" in page and ">Stop all</button>" not in page and "stop the run" in page
        assert leftovers.stop_process(conn, mine.pid) == 1  # one of its processes can still be stopped by hand
        assert mine.wait(timeout=10) is not None
    finally:
        mine.kill()
        mine.wait()


def test_a_command_with_a_name_value_argument_is_shown_whole(conn):
    session = str(uuid.uuid4())
    ended_run(conn, session)
    env = {**os.environ, "VIBETRACK_AGENT_RUN": "1", "CLAUDE_CODE_SESSION_ID": session}
    mine = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "tracker_fd=5", "tail"], env=env)
    try:
        assert wait_for(lambda: leftovers.overview(conn, fresh=True)["left"] == 1)
        command = leftovers.overview(conn, fresh=True)["groups"][0]["processes"][0]["command"]
        assert command.endswith("tracker_fd=5 tail") and "CLAUDE_CODE_SESSION_ID" not in command
    finally:
        mine.kill()
        mine.wait()


def test_elapsed_time_of_ps_is_read_in_every_shape():
    assert [leftovers._seconds(text) for text in ("00:07", "12:05", "01:02:03", "2-00:00:01", "?")] == [7, 725, 3723, 172801, 0]


def test_programs_no_agent_started_are_listed_by_folder_and_stopped_only_when_listed(conn, tmp_path):
    env = {key: value for key, value in os.environ.items() if key != "VIBETRACK_AGENT_RUN"}
    folder = tmp_path / "parser"
    folder.mkdir()
    store.create_project(conn, "Parser", "PARSER", [str(folder)])
    # started by a program of its own, as from a terminal: what the test process starts itself is VibeTrack's
    starter = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, sys; child = subprocess.Popen([sys.executable, '-c', "
         "'import time; time.sleep(120)']); print(child.pid, flush=True); child.wait()"],
        env=env, cwd=folder, stdout=subprocess.PIPE, text=True)
    plain = int(starter.stdout.readline())
    agents = server(str(uuid.uuid4()))  # carries the agent mark: never in this list
    try:
        real = os.path.realpath(folder)

        def group():
            return next((g for g in leftovers.own(conn) if g["folder"] == real), None)
        assert wait_for(lambda: group() is not None)
        seen = group()
        assert [p["pid"] for p in seen["processes"]] == [plain] and seen["memory"] > 0
        assert seen["project"] == "Parser"  # a folder inside a project's repository is named by the project
        assert seen["processes"][0]["command"].lower().startswith("python")
        everyone = {p["pid"] for g in leftovers.own(conn) for p in g["processes"]}
        assert agents.pid not in everyone and os.getpid() not in everyone
        app = create_app()
        client = logged_in(app, BASE)
        page = client.get("/processes").text
        assert "Other programs" in page and f"pid {plain}" in page
        assert leftovers.stop_own(pid=os.getpid()) == 0 and leftovers.stop_own(pid=agents.pid) == 0
        done = client.post("/processes/stop", data={"_token": app.state.token, "own_pid": str(plain)},
                           follow_redirects=False)
        assert done.headers["location"] == "/processes?stopped=1"
        assert starter.wait(timeout=10) is not None and agents.poll() is None  # it ends when its child does
    finally:
        try:
            os.kill(plain, 9)
        except ProcessLookupError:
            pass
        for process in (starter, agents):
            process.kill()
            process.wait()


def test_only_development_programs_count_as_started_by_you():
    yes = ("/usr/bin/python3 -m uvicorn main:app", "/Library/Frameworks/Python.framework/Versions/3.10/Resources/"
           "Python.app/Contents/MacOS/Python -m http.server", "node server.mjs", "npm exec next start -p 3300",
           "next-server (v14.2.35)", "/opt/homebrew/bin/python3.11 manage.py runserver", "uv run python x.py")
    no = ("/Applications/PyCharm CE.app/Contents/MacOS/pycharm", "/bin/zsh -l", "/usr/libexec/colorsyncd",
          "/Users/me/app/.venv/bin/python3 -m vibetrack daemon", "/Users/me/.local/bin/claude --print", "ssh host")
    assert all(leftovers._is_runtime(command) for command in yes)
    assert not any(leftovers._is_runtime(command) for command in no)


def test_process_cards_keep_actions_and_hide_credentials_even_in_details(conn, monkeypatch):
    command = 'node server.mjs --header x-api-key: example-private-key --client-secret example-private-secret'
    process = {"pid": 987654, "command": command, "cpu": 0.0, "memory": 32 * 1024 * 1024,
               "seconds": 125, "ports": [4400], "folder": "/projects/demo", "agent": False}
    group = {"task_id": 7, "ref": "DEMO-7", "title": "Preview app", "project": "Demo", "run_id": 3,
             "live": False, "processes": [process], "cpu": 0.0, "memory": process["memory"]}
    monkeypatch.setattr(leftovers, "overview", lambda conn, fresh=False: {
        "groups": [group], "left": 1, "busy": 0, "cpu": 0.0, "memory": process["memory"]})
    monkeypatch.setattr(leftovers, "own", lambda conn: [])
    client = logged_in(create_app(), BASE)
    for url in ("/processes", "/partials/processes"):
        page = client.get(url).text
        assert "Node.js server" in page and 'href="http://localhost:4400/"' in page
        assert 'name="pid" value="987654"' in page and 'data-fold="process-987654"' in page
        assert "example-private-key" not in page and "example-private-secret" not in page
        assert "x-api-key: ***" in page and "--client-secret ***" in page
        assert 'class="proc-table"' not in page


def test_stop_all_also_stops_programs_no_agent_started(conn, tmp_path, monkeypatch):
    env = {key: value for key, value in os.environ.items() if key != "VIBETRACK_AGENT_RUN"}
    starter = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, sys; child = subprocess.Popen([sys.executable, '-c', "
         "'import time; time.sleep(120)']); print(child.pid, flush=True); child.wait()"],
        env=env, cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    plain = int(starter.stdout.readline())
    real, everything = os.path.realpath(tmp_path), leftovers.own
    # only this test's folder: the programs really running on this Mac are out of reach
    monkeypatch.setattr(leftovers, "own", lambda conn=None: [g for g in everything(conn) if g["folder"] == real])
    try:
        assert wait_for(lambda: [p["pid"] for g in leftovers.own() for p in g["processes"]] == [plain])
        app = create_app()
        client = logged_in(app, BASE)
        page = client.get("/processes").text
        assert ">Stop all</button>" in page and "Stop this program: 0 left by agents and 1 started outside" in page
        done = client.post("/processes/stop", data={"_token": app.state.token}, follow_redirects=False)
        assert done.headers["location"] == "/processes?stopped=1"
        assert starter.wait(timeout=10) is not None
    finally:
        try:
            os.kill(plain, 9)
        except ProcessLookupError:
            pass
        starter.kill()
        starter.wait()


def test_a_program_in_a_runs_working_folder_is_named_by_its_task(conn, tmp_path):
    """A server someone starts by hand in a run's working folder carries no
    mark of the run, so it is listed with the other programs; it is still
    shown under its task, not as a folder named after the run's number."""
    task = ended_run(conn)
    place = tmp_path / "worktrees" / "7"
    (place / "frontend").mkdir(parents=True)
    conn.execute("UPDATE runs SET worktree = ? WHERE task_id = ?", (str(place), task))
    conn.commit()
    tasks = leftovers._worktree_tasks(conn)
    inside = leftovers._inside(os.path.realpath(place / "frontend"), tasks)
    assert inside == {"task_id": task, "ref": "SITE-1", "title": "Stand"}
    assert leftovers._inside(os.path.realpath(tmp_path / "worktrees" / "70"), tasks) is None
    assert leftovers._worktree_tasks(None) == []
