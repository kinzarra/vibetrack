"""Stage 3 around the edges: repository labels, the CLI, the runner's
environment and repository note, subscription usage, the schema upgrade,
Claude Code registration, and the dashboard bits that show them."""

import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from conftest import logged_in, plain_project

from vibetrack import actors, agents, cli, db, launchd, mcp_register, runner, store, usage
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
SAMPLE_EVENT = {
    "type": "rate_limit_event",
    "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.33, "resetsAt": 1796066400, "status": "allowed"},
        "seven_day": {"utilization": 0.41, "resetsAt": 1796227200, "status": "allowed"},
    }},
}

# A fake `claude` that records its arguments and environment, prints a usage
# event and a result.
RECORDING_CLAUDE = """\
import json, os, sys
sys.stdin.read()
with open(os.environ["RECORD"], "w") as f:
    json.dump({"argv": sys.argv[1:], "env": dict(os.environ)}, f)
print(json.dumps(%s), flush=True)
print("not json at all", flush=True)
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": "garbage"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"}), flush=True)
""" % repr(SAMPLE_EVENT)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    monkeypatch.delenv("VIBETRACK_USE_API_KEY", raising=False)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


def mkdirs(base: Path, *names: str) -> list[Path]:
    out = []
    for name in names:
        (base / name).mkdir(parents=True, exist_ok=True)
        out.append(base / name)
    return out


# ----------------------------------------------------------------- labels


def test_labels_are_validated_and_stored(conn, home):
    api, web = mkdirs(home, "api", "web")
    project = plain_project(conn, "P", "PP", [str(api), str(web)], ["  Backend ", ""])
    rows = conn.execute("SELECT path, label FROM repos ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(str(api.resolve()), "Backend"), (str(web.resolve()), None)]
    for bad in ("x" * 31, "two\nlines", "tab\there", "bell\x07"):
        with pytest.raises(store.Invalid) as error:
            store.clean_label(bad)
        assert error.value.field == "label"
    assert store.clean_label("x" * 30) == "x" * 30
    repo_id = conn.execute("SELECT id FROM repos WHERE label IS NULL").fetchone()[0]
    store.set_repo_label(conn, repo_id, "frontend")
    assert conn.execute("SELECT label FROM repos WHERE id = ?", (repo_id,)).fetchone()[0] == "frontend"
    store.set_repo_label(conn, repo_id, "  ")
    assert conn.execute("SELECT label FROM repos WHERE id = ?", (repo_id,)).fetchone()[0] is None
    with pytest.raises(store.NotFound):
        store.set_repo_label(conn, 999, "x")
    with pytest.raises(store.Invalid):
        store.add_repo(conn, project, str(mkdirs(home, "docs")[0]), "a\nb")


def test_cli_repo_label_parsing(home, monkeypatch):
    api, odd = mkdirs(home, "api", "we=ird")
    assert cli.repo_arg(f"backend={api}") == (str(api), "backend")
    assert cli.repo_arg(str(api)) == (str(api), None)
    assert cli.repo_arg(str(odd)) == (str(odd), None)                 # "=" inside a path
    assert cli.repo_arg(f"x={home}/missing") == (f"x={home}/missing", None)
    monkeypatch.chdir(home)
    assert cli.repo_arg("we=ird") == ("we=ird", None)                 # "ird" is not a folder


def test_cli_project_add_and_list_show_labels(home, capsys):
    api, odd = mkdirs(home, "api", "we=ird")
    cli.main(["project", "add", "Shop", "--key", "SHOP", "--repo", f"backend={api}", "--repo", str(odd)])
    capsys.readouterr()
    cli.main(["project", "list"])
    out = capsys.readouterr().out
    assert f"backend={api.resolve()}" in out and str(odd.resolve()) in out


def test_cli_has_no_budget_and_no_dollars(home, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["task", "add", "--project", "X", "--title", "t", "--prompt", "p",
                                       "--budget", "1"])
    capsys.readouterr()
    (api,) = mkdirs(home, "api")
    conn = db.connect()
    project = plain_project(conn, "P", "PP", [str(api)])
    task = store.create_task(conn, project, "t", "p")
    run_id = store.run_now(conn, task)
    conn.execute("UPDATE runs SET status = 'ok', started_at = 1, finished_at = 5, cost_usd = 0.5, "
                 "summary = 'fine' WHERE id = ?", (run_id,))
    conn.close()
    cli.main(["runs"])
    cli.main(["show", str(run_id)])
    out = capsys.readouterr().out
    assert "fine" in out and "$" not in out and "COST" not in out and "cost" not in out


# ----------------------------------------------------------------- runner


def test_single_repo_command_is_unchanged():
    task = {"id": 1, "title": "t", "model": None, "max_budget_usd": 3.0, "allowed_tools": None}
    assert runner.repos_note([("/a", "backend")]) is None
    cmd = runner.build_command("claude", task, "sid", [], None)
    assert cmd[cmd.index("--append-system-prompt") + 1] == runner.SYSTEM_NOTE
    assert "--max-budget-usd" not in cmd


def test_multi_repo_run_lists_labelled_repositories(conn, home, monkeypatch):
    web, api = mkdirs(home, "web", "api")
    record = home / "record.json"
    script = home / "recording_claude.py"
    script.write_text(RECORDING_CLAUDE)
    launcher = home / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("RECORD", str(record))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-value")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "dummy-value")
    project = plain_project(conn, "P", "PP", [str(web), str(api)], ["frontend", "backend"])
    task = store.create_task(conn, project, "t", "do it", max_budget_usd=2.0)
    run_id = store.run_now(conn, task)

    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    seen = json.loads(record.read_text())
    note = seen["argv"][seen["argv"].index("--append-system-prompt") + 1]
    assert note.startswith(runner.SYSTEM_NOTE)
    assert f'- "{web.resolve()}": "frontend" (working directory)' in note
    assert f'- "{api.resolve()}": "backend"' in note
    assert "--max-budget-usd" not in seen["argv"]
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "ANTHROPIC_AUTH_TOKEN" not in seen["env"]
    # The usage event was saved; garbage next to it changed nothing.
    saved = usage.load(conn)
    assert [(p["label"], p["percent"]) for p in saved["parts"]] == [("5h limit", 33), ("week", 41)]
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0] == "ok"


def test_api_key_kept_only_on_opt_in(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-value")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "dummy-value")
    monkeypatch.delenv("VIBETRACK_USE_API_KEY", raising=False)
    env = runner.child_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    monkeypatch.setenv("VIBETRACK_USE_API_KEY", "1")
    env = runner.child_env()
    assert env["ANTHROPIC_API_KEY"] == "dummy-value" and env["ANTHROPIC_AUTH_TOKEN"] == "dummy-value"


# ------------------------------------------------------------------ usage


def test_usage_from_the_sample_event():
    assert usage.from_event(SAMPLE_EVENT) == {"windows": {
        "five_hour": {"utilization": 0.33, "resets_at": 1796066400, "status": "allowed"},
        "seven_day": {"utilization": 0.41, "resets_at": 1796227200, "status": "allowed"},
    }}


@pytest.mark.parametrize("event", [
    None, "text", [], {"type": "result"}, {"type": "rate_limit_event"},
    {"type": "rate_limit_event", "rate_limit_info": None},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": "x"}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": "33%"}}}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": True}}}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": float("nan")}}}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"monthly": {"utilization": 0.1}}}},
])
def test_usage_ignores_garbage(event):
    assert usage.from_event(event) is None


def test_usage_with_missing_fields(conn):
    event = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "seven_day": {"utilization": 0.5}, "five_hour": {"resetsAt": 5}}}}
    assert usage.from_event(event) == {"windows": {"seven_day": {"utilization": 0.5}}}
    usage.save(conn, usage.from_event(event))
    assert usage.load(conn)["parts"] == [{"label": "week", "percent": 50, "resets_at": None}]
    db.set_meta(conn, usage.META_KEY, "{not json")
    assert usage.load(conn) is None


# -------------------------------------------------------------- migration


def test_a_version_1_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    for statement in db.split_statements(db.MIGRATIONS[0]):
        old.execute(statement)
    old.execute("PRAGMA user_version = 1")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.execute("INSERT INTO repos (project_id, path, url) VALUES (1, '/x', NULL)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                "VALUES (1, 'once', 't', 'p', 1, 1)")
    old.execute("INSERT INTO comments (task_id, author, body, created_at) VALUES (1, 'you', 'hi', 1)")
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert tuple(conn.execute("SELECT author, body, session_id FROM comments").fetchone()) == ("you", "hi", None)
    assert tuple(conn.execute("SELECT key, name FROM projects").fetchone()) == ("OLD", "Old")
    assert tuple(conn.execute("SELECT path, label FROM repos").fetchone()) == ("/x", None)
    assert conn.execute("SELECT title FROM tasks").fetchone()[0] == "t"
    conn.close()
    db.connect(path).close()  # opening again is a no-op


# ----------------------------------------------------------- registration


@pytest.fixture
def fake_claude_cli(home, monkeypatch):
    """A `claude` that appends its arguments to a file; exit code from FAIL."""
    log = home / "calls.jsonl"
    script = home / "claude"
    script.write_text(
        f'#!/bin/sh\n"{sys.executable}" -c \'import json, sys; '
        f'open(sys.argv[1], "a").write(json.dumps(sys.argv[2:]) + "\\n")\' "{log}" "$@"\n'
        'exit "${FAIL:-0}"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(script))
    monkeypatch.delenv("FAIL", raising=False)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return calls


def test_mcp_install_registers_at_user_scope(fake_claude_cli, home, capsys):
    cli.main(["mcp-install"])
    remove, add = fake_claude_cli()
    assert remove == ["mcp", "remove", "--scope", "user", "vibetrack"]
    assert add == ["mcp", "add", "--scope", "user", "vibetrack",
                   "-e", f"VIBETRACK_HOME={home / 'vt'}", "--", sys.executable, "-m", "vibetrack", "mcp"]
    assert Path(add[-4]).is_absolute()
    cli.main(["mcp-uninstall"])
    assert fake_claude_cli()[-1] == ["mcp", "remove", "--scope", "user", "vibetrack"]
    assert "removed" in capsys.readouterr().out


def test_mcp_install_without_vibetrack_home_passes_no_env(fake_claude_cli, monkeypatch):
    monkeypatch.delenv("VIBETRACK_HOME")
    assert "-e" not in mcp_register.add_args()


def test_install_survives_a_registration_failure(fake_claude_cli, fake_launchd, home, monkeypatch, capsys):
    monkeypatch.setenv("FAIL", "1")
    cli.main(["install"])
    out = capsys.readouterr().out
    assert "daemon installed" in out and "vibetrack mcp-install" in out
    with pytest.raises(SystemExit, match="claude mcp add failed"):
        cli.main(["mcp-install"])


def test_install_and_uninstall_report_launchd_errors(fake_claude_cli, fake_launchd, monkeypatch, capsys):
    def boom():
        raise launchd.InstallError("the running daemon did not stop within 30s")
    monkeypatch.setattr(launchd, "install", boom)
    monkeypatch.setattr(launchd, "uninstall", boom)
    for command in ("install", "uninstall"):
        with pytest.raises(SystemExit, match="did not stop"):
            cli.main([command])
    monkeypatch.setattr(launchd, "uninstall", lambda: True)
    cli.main(["uninstall"])
    assert fake_claude_cli()[-1] == ["mcp", "remove", "--scope", "user", "vibetrack"]
    assert "MCP server removed" in capsys.readouterr().out


def test_is_registered_reads_the_user_config(home, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "cfg"))
    assert mcp_register.is_registered() is False
    (home / "cfg").mkdir()
    (home / "cfg" / ".claude.json").write_text(json.dumps({"mcpServers": {"vibetrack": {}}}))
    assert mcp_register.is_registered() is True
    (home / "cfg" / ".claude.json").write_text("{broken")
    assert mcp_register.is_registered() is None


# -------------------------------------------------------------- dashboard


@pytest.fixture
def client(home):
    return logged_in(create_app(PORT), BASE)


@pytest.fixture
def token(client):
    return client.app.state.token


def test_dashboard_labels_are_escaped_and_editable(client, conn, home, token):
    api, web = mkdirs(home, "api", "web")
    evil = "<script>x</script>"
    project = plain_project(conn, "P", "PP", [str(api), str(web)], [evil[:30], "frontend"])
    task = store.create_task(conn, project, "t", "p")
    page = client.get(f"/projects/{project}/edit").text
    assert "<script>x</script>" not in page and "&lt;script&gt;x&lt;/script&gt;" in page
    assert '<datalist id="repo-labels">' in page and 'value="backend"' in page
    form = client.get(f"/tasks/{task}/edit").text
    assert "&lt;script&gt;x&lt;/script&gt; · " in form and "frontend · " in form
    assert "&lt;script&gt;" in client.get(f"/tasks/{task}").text

    repo_id = conn.execute("SELECT id FROM repos WHERE label = 'frontend'").fetchone()[0]
    response = client.post(f"/repos/{repo_id}/label", data={"_token": token, "label": "web app"},
                           headers={"HX-Request": "true", "X-VT-Token": token})
    assert response.status_code == 200 and "web app" in response.text
    response = client.post(f"/repos/{repo_id}/label", data={"label": "x"})          # no token
    assert response.status_code == 403
    response = client.post(f"/repos/{repo_id}/label", data={"_token": token, "label": "a\nb"},
                           follow_redirects=False)
    assert response.status_code == 422
    assert conn.execute("SELECT label FROM repos WHERE id = ?", (repo_id,)).fetchone()[0] == "web app"


def test_new_project_form_with_labels(client, conn, home, token):
    api, web = mkdirs(home, "api", "web")
    response = client.post("/projects", data={
        "_token": token, "name": "Shop", "key": "", "repo": [str(api), str(web)], "label": ["backend", ""],
    }, follow_redirects=False)
    assert response.status_code == 303
    rows = conn.execute("SELECT label FROM repos ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["backend", None]
    bad = client.post("/projects", data={
        "_token": token, "name": "Two", "key": "TWO", "repo": [str(api)], "label": ["x" * 31],
    })
    assert bad.status_code == 422 and "label is longer" in bad.text and 'value="' + "x" * 31 + '"' in bad.text
    project_id = conn.execute("SELECT id FROM projects WHERE key = 'SHOP'").fetchone()[0]
    client.post(f"/projects/{project_id}/repos", data={
        "_token": token, "repo": str(mkdirs(home, "docs")[0]), "label": "docs"})
    assert conn.execute("SELECT label FROM repos ORDER BY id DESC").fetchone()[0] == "docs"


def test_task_page_copy_for_claude_and_session_comments(client, conn, home):
    (api,) = mkdirs(home, "my repo")
    project = plain_project(conn, "Land", "LAND", [str(api)])
    task = store.create_task(conn, project, "t", "p")
    store.add_comment(conn, task, "Fixed it.", agents.default(conn)["actor_id"], "0f6c2a1e-7d3b-4c55")
    store.add_comment(conn, task, "thanks", actors.owner_id(conn))
    page = client.get(f"/tasks/{task}").text
    command = f"cd &#39;{api.resolve()}&#39; &amp;&amp; claude -- &#39;Take VibeTrack task LAND-{task} and complete it.&#39;"
    assert command in page and "Copy for Claude" in page and "Copy command" in page
    assert 'class="who-claude"' in page and "claude --resume 0f6c2a1e-7d3b-4c55" in page
    assert page.count('class="cmd-row ev-resume"') == 1  # only the session comment


def test_header_shows_subscription_usage(client, conn):
    assert "5h limit" not in client.get("/projects").text
    usage.save(conn, usage.from_event(SAMPLE_EVENT))
    page = client.get("/projects").text
    assert "5h limit 33% · week 41%" in page and "resets" in page
    assert "$" not in page


def test_access_stickers_round_trip():
    from vibetrack import access

    names = ["ahrefs", "grafana-ops"]
    allowed = access.join(["web", "mcp:ahrefs"], "Bash(git *) Read", names)
    assert allowed == "WebSearch WebFetch mcp__ahrefs__* Bash(git *) Read"
    assert access.split(allowed, names) == ({"web", "mcp:ahrefs"}, "Bash(git *) Read")
    assert access.split("WebSearch", names) == (set(), "WebSearch")  # half a sticker is not a sticker
    assert access.join(["nope", "mcp:unknown"], "", names) == ""
    assert access.tokens("Bash(npm run *), Edit  Read") == ["Bash(npm run *)", "Edit", "Read"]


def test_new_tasks_run_in_auto_mode_and_locked_runs_in_dont_ask(conn, tmp_path):
    (repo,) = mkdirs(tmp_path, "site")
    project = plain_project(conn, "Site", "SITE", [str(repo)])
    task_id = store.create_task(conn, project, "t", "p")
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    cmd = runner.build_command("claude", task, "sid", [], None)
    assert "--permission-mode=auto" in cmd
    assert "--dangerously-skip-permissions" not in cmd

    # Locked always names its mode, so nothing is inherited from defaultMode.
    store.update_task(conn, task_id, permission_mode="default", allowed_tools="mcp__ahrefs__*")
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    cmd = runner.build_command("claude", task, "sid", [], None)
    assert "--permission-mode=dontAsk" in cmd and f"--allowed-tools=mcp__ahrefs__* {agents.TRACKER_TOOLS}" in cmd

    with pytest.raises(store.Invalid):
        store.update_task(conn, task_id, permission_mode="bypassPermissions")


def test_the_note_tells_an_agent_to_leave_a_server_up_when_asked():
    """Asked for a local server to look at the result, an agent answered with
    steps to start it by hand: an unattended session, it reasoned, must leave
    nothing running."""
    note = runner.SYSTEM_NOTE
    assert "leave it up" in note and "nohup" in note and "Processes page" in note
