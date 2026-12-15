"""A task limited to its own folder (`tasks.repo_only`), and the folders of a
monorepo: a run takes them from its worktree, not from the user's checkout."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import logged_in, plain_project

from vibetrack import db, mcp_server, repolock, runner, store, taskqueue
from vibetrack.web.app import create_app

RECORDING_CLAUDE = """\
import json, os, sys
sys.stdin.read()
with open(os.environ["RECORD"], "w") as f:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd()}, f)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"}), flush=True)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    script = tmp_path / "recording_claude.py"
    script.write_text(RECORDING_CLAUDE)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("RECORD", str(tmp_path / "record.json"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


@pytest.fixture
def conn(env):
    connection = db.connect()
    yield connection
    connection.close()


def git(path, *args) -> None:
    subprocess.run(["git", "-C", str(path), "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def monorepo(env) -> Path:
    """A repository `mono` with `backend`, `web/admin` and `web/shop`, and a plain folder `docs` beside it."""
    mono = env / "mono"
    for name in ("backend", "web/admin", "web/shop"):
        (mono / name).mkdir(parents=True)
        (mono / name / "file.txt").write_text(name)
    (mono / "README.md").write_text("mono")
    git(mono, "init", "--quiet", "-b", "main")
    git(mono, "add", "-A")
    git(mono, "commit", "--quiet", "-m", "first")
    (env / "docs").mkdir()
    return mono.resolve()


def mono_project(conn, env) -> tuple[int, dict]:
    mono = monorepo(env)
    docs = (env / "docs").resolve()
    paths = [mono, mono / "backend", mono / "web/admin", mono / "web/shop", docs]
    project = store.create_project(conn, "Mono", "MONO", [str(p) for p in paths],
                                   ["shared", "backend", "frontend", "frontend", "docs"])
    rows = conn.execute("SELECT id, path FROM repos WHERE project_id = ? ORDER BY id", (project,)).fetchall()
    return project, {Path(r["path"]).name: r["id"] for r in rows}


def run(conn, env, task) -> dict:
    run_id = store.run_now(conn, task)
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    seen = json.loads((env / "record.json").read_text())
    seen["run"] = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    # the project's reports folder comes with every run (reports.py); these tests look at the repositories
    seen["dirs"] = [a.split("=", 1)[1] for a in seen["argv"] if a.startswith("--add-dir=") and "/reports/" not in a]
    seen["note"] = seen["argv"][seen["argv"].index("--append-system-prompt") + 1]
    settings = next(a.split("=", 1)[1] for a in seen["argv"] if a.startswith("--settings="))
    seen["deny"] = json.loads(settings)["permissions"]["deny"]
    return seen


def test_a_run_takes_the_folders_of_its_repository_from_the_worktree(conn, env):
    project, ids = mono_project(conn, env)
    mono, docs = (env / "mono").resolve(), (env / "docs").resolve()
    task = store.create_task(conn, project, "t", "do it", repo_id=ids["shop"])
    seen = run(conn, env, task)
    root = Path(seen["run"]["worktree"])
    assert Path(seen["cwd"]).resolve() == (root / "web/shop").resolve()
    # the repository's other folders come from the run's own checkout, the folder outside it as it is
    assert seen["dirs"] == [str(root), str(root / "backend"), str(root / "web/admin"), str(docs)]
    assert not any(d == str(mono) or d.startswith(str(mono) + os.sep) for d in seen["dirs"])
    assert f'- "{root / "backend"}": "backend"' in seen["note"] and runner.SCOPE_NOTE not in seen["note"]
    # only the folder outside the repository is changed in place
    assert json.loads(seen["run"]["repo_keys"]) == {
        "isolated": [str(mono / "web/shop"), str(mono)], "exclusive": [str(docs)]}
    assert not any(rule.startswith(f"Edit(/{root}") for rule in seen["deny"])


@pytest.mark.parametrize("kind", ["submodule", "clone"])
def test_a_repository_of_its_own_inside_the_first_one_is_used_where_it_is(conn, env, kind):
    mono = monorepo(env)
    lib = env / "lib"
    lib.mkdir()
    (lib / "lib.txt").write_text("lib")
    git(lib, "init", "--quiet", "-b", "main")
    git(lib, "add", "-A")
    git(lib, "commit", "--quiet", "-m", "lib")
    if kind == "submodule":
        git(mono, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(lib), "vendor/lib")
        git(mono, "commit", "--quiet", "-m", "add the submodule")
    else:
        subprocess.run(["git", "clone", "--quiet", str(lib), str(mono / "vendor/lib")], check=True)
    nested = (mono / "vendor/lib").resolve()
    project = store.create_project(conn, "Mono", "MONO", [str(mono), str(mono / "backend"), str(nested)])
    seen = run(conn, env, store.create_task(conn, project, "t", "do it"))
    root = Path(seen["run"]["worktree"])
    # the worktree has no checkout of it (a submodule is not initialised there): it gets a worktree of its own
    side = Path(f"{root}-lib")
    assert seen["dirs"] == [str(root / "backend"), str(side)]
    assert not side.exists()  # the run changed nothing there: it went, with its branch
    assert f"Edit(/{nested}/**)" in seen["deny"]  # the user's own folder is not changed
    assert json.loads(seen["run"]["repo_keys"]) == {"isolated": [str(mono), str(nested)], "exclusive": []}
    assert repolock.same_repository(mono / "backend", mono) and not repolock.same_repository(nested, mono)


def test_a_task_limited_to_its_folder_may_edit_nothing_else(conn, env):
    project, ids = mono_project(conn, env)
    mono, docs = (env / "mono").resolve(), (env / "docs").resolve()
    task = store.create_task(conn, project, "t", "do it", repo_id=ids["shop"], repo_only=True)
    seen = run(conn, env, task)
    root = Path(seen["run"]["worktree"])
    assert runner.SCOPE_NOTE in seen["note"]
    assert str(root / "backend") in seen["dirs"] and str(docs) in seen["dirs"]  # still there to read
    deny = seen["deny"]
    for elsewhere in (root / "backend", root / "web/admin"):
        assert f"Edit(/{elsewhere}/**)" in deny
    assert f"Edit(/{root / 'README.md'})" in deny and f"Edit(/{docs}/**)" in deny
    # the way down to the working directory stays open
    assert not any(rule in deny for rule in (f"Edit(/{root / 'web'}/**)", f"Edit(/{root / 'web/shop'}/**)"))
    # nothing is held in place: such tasks of one project go side by side
    assert json.loads(seen["run"]["repo_keys"]) == {"isolated": [str(mono / "web/shop"), str(mono)], "exclusive": []}


def test_a_limited_task_of_plain_folders_holds_its_folder_alone(conn, env):
    api, web = env / "api", env / "web"
    api.mkdir()
    web.mkdir()
    project = plain_project(conn, "P", "PP", [str(api), str(web)])
    task = store.create_task(conn, project, "t", "do it", repo_only=True)
    seen = run(conn, env, task)
    assert f"Edit(/{web.resolve()}/**)" in seen["deny"] and seen["dirs"] == [str(web.resolve())]
    assert json.loads(seen["run"]["repo_keys"]) == {"isolated": [], "exclusive": [str(api.resolve())]}
    # in a project with one folder the option changes nothing
    (env / "docs").mkdir()
    single = plain_project(conn, "S", "SS", [str(env / "docs")])
    alone = run(conn, env, store.create_task(conn, single, "t", "do it", repo_only=True))
    assert runner.SCOPE_NOTE not in alone["note"]


def test_limited_tasks_do_not_wait_for_each_other(conn, env):
    project, ids = mono_project(conn, env)
    wide = [store.create_task(conn, project, "t", "p", repo_id=ids[name]) for name in ("shop", "admin")]
    narrow = [store.create_task(conn, project, "t", "p", repo_id=ids[name], repo_only=True) for name in ("shop", "admin")]
    cache: dict = {}
    lay = [taskqueue.layout(conn, store.get_task(conn, t), cache) for t in wide + narrow]
    assert lay[0].collides(lay[1])  # both would change `docs` in place
    assert not lay[2].collides(lay[3]) and lay[2].exclusive == ()
    assert repolock.arrange(["/a", "/b"], None, only=True) == repolock.Layout((), (repolock.key("/a"),))


def test_the_task_form_saves_and_shows_only_this_folder(conn, env):
    project, ids = mono_project(conn, env)
    store.set_repo_note(conn, ids["shop"], "The shop front")
    client = logged_in(create_app(), "http://127.0.0.1:7878")
    page = client.get("/tasks/new?project=MONO").text
    assert 'name="repo_only"' in page and "Only this folder" in page and 'data-note="The shop front"' in page
    token = page.split('name="_token" value="')[1].split('"')[0]
    form = {"_token": token, "kind": "once", "column": "backlog", "project_id": str(project), "repo_id": str(ids["shop"]), "repo_scope": "1",
            "repo_only": "1", "title": "GA tags", "prompt": "add them", "timeout_sec": "1800"}
    assert client.post("/tasks", data=form, follow_redirects=False).status_code == 303
    task = conn.execute("SELECT * FROM tasks WHERE title = 'GA tags'").fetchone()
    assert task["repo_only"] == 1 and task["repo_id"] == ids["shop"]
    assert "only this folder" in client.get(f"/tasks/{task['id']}").text
    edit = client.get(f"/tasks/{task['id']}/edit").text
    assert 'name="repo_only" value="1" checked' in edit
    # the form without the box ticked clears it; a form that does not show the field leaves it alone
    del form["repo_only"]
    assert client.post(f"/tasks/{task['id']}", data=form, follow_redirects=False).status_code == 303
    assert conn.execute("SELECT repo_only FROM tasks WHERE id = ?", (task["id"],)).fetchone()[0] == 0
    store.update_task(conn, task["id"], repo_only=True)
    assert mcp_server.get_task(conn, f"MONO-{task['number']}")["only_main_repository"] is True
