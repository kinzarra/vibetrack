"""Claude Code missing or signed out: the daemon's check and the banner."""

import stat

import pytest

from conftest import logged_in

from vibetrack import claudecheck, db, runner
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    connection = db.connect()
    yield connection
    connection.close()


def fake(tmp_path, monkeypatch, body: str) -> None:
    script = tmp_path / "claude"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(script))


@pytest.mark.parametrize("body, state", [
    ("echo '{\"loggedIn\": true, \"email\": \"a@b.example\"}'", "ready"),
    ("echo '{\"loggedIn\": false}'; exit 1", "signed_out"),
    ("echo 'unknown command auth'; exit 2", "unknown"),  # an older Claude Code: say nothing
    ("echo '[1, 2]'", "unknown"),
])
def test_the_probe_reads_what_claude_code_says(tmp_path, monkeypatch, body, state):
    fake(tmp_path, monkeypatch, body)
    assert claudecheck.probe() == state


def test_no_claude_at_all_is_missing(monkeypatch):
    monkeypatch.setattr(runner, "find_claude", lambda: None)
    assert claudecheck.probe() == "missing"


def test_the_banner_shows_until_it_is_fixed(conn, tmp_path, monkeypatch):
    client = logged_in(create_app(PORT), BASE)
    assert "Claude Code is not" not in client.get("/").text  # nothing known yet: nothing said
    fake(tmp_path, monkeypatch, "echo '{\"loggedIn\": false}'")
    assert claudecheck.check(conn) == "signed_out" and claudecheck.due(conn) is False
    page = client.get("/tasks").text
    assert "Claude Code is not signed in" in page and "Check again" in page and "claude auth login" in page
    monkeypatch.setattr(runner, "find_claude", lambda: None)
    response = client.post("/claude/check", data={"_token": client.app.state.token, "next": "/tasks"},
                           follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/tasks"
    assert "Claude Code is not installed yet" in client.get("/").text
    monkeypatch.undo()
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    fake(tmp_path, monkeypatch, "echo '{\"loggedIn\": true}'")
    client.post("/claude/check", data={"_token": client.app.state.token})
    assert "Claude Code is not" not in client.get("/").text
    assert claudecheck.due(conn) is False  # asked just now


def test_a_test_daemon_never_asks(conn, monkeypatch):
    monkeypatch.setenv("VIBETRACK_PARENT_PID", "1")
    assert claudecheck.maybe_check_async() is False
