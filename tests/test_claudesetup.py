"""Install Claude Code and sign in from the dashboard's banner. The real
installer and the real `claude auth login` are never started here."""

import stat
import time

import pytest
from conftest import logged_in

from vibetrack import claudecheck, claudesetup, db
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    connection = db.connect()
    yield connection
    connection.close()


def fake_claude(tmp_path, monkeypatch) -> None:
    """A `claude` that is signed out until `auth login` ran once."""
    mark = tmp_path / "signed-in"
    script = tmp_path / "claude"
    script.write_text(f'#!/bin/sh\nif [ "$2" = "login" ]; then touch "{mark}"; exit 0; fi\n'
                      f'if [ -e "{mark}" ]; then echo \'{{"loggedIn": true}}\'; else echo \'{{"loggedIn": false}}\'; fi\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(script))


def finished(conn) -> dict:
    for _ in range(200):
        job = claudesetup.load(conn)
        if job.get("state") != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


def test_sign_in_from_the_banner(conn, tmp_path, monkeypatch):
    fake_claude(tmp_path, monkeypatch)
    client = logged_in(create_app(PORT), BASE)
    assert claudecheck.check(conn) == "signed_out"
    page = client.get("/tasks").text
    assert "Sign in to Claude</button>" in page and 'name="what" value="login"' in page
    response = client.post("/claude/setup", data={"_token": client.app.state.token, "what": "login", "next": "/tasks"},
                           follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/tasks"
    assert finished(conn)["state"] == "done" and claudecheck.notice(conn) is None
    assert "Claude Code is not" not in client.get("/tasks").text
    # the polled banner tells the page to load again once there is nothing left to say
    assert "data-reload-page" in client.get("/partials/claude-banner?next=/tasks").text


def test_install_goes_on_to_sign_in(conn, tmp_path, monkeypatch):
    client = logged_in(create_app(PORT), BASE)
    monkeypatch.setattr(claudesetup.runner, "find_claude", lambda: None)
    assert claudecheck.check(conn) == "missing"
    assert "Install Claude Code and sign in</button>" in client.get("/").text
    monkeypatch.undo()
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    steps = []

    def install():
        steps.append("install")
        fake_claude(tmp_path, monkeypatch)
        return True, ""

    real_login = claudesetup.login
    monkeypatch.setattr(claudesetup, "install", install)
    monkeypatch.setattr(claudesetup, "login", lambda: (steps.append("login"), real_login())[1])
    assert claudesetup.start(conn, "install")
    assert finished(conn) == {**claudesetup.load(conn), "what": "login", "state": "done"}
    assert steps == ["install", "login"] and claudecheck.notice(conn) is None


def test_a_failure_is_said_and_the_button_stays(conn, tmp_path, monkeypatch):
    fake_claude(tmp_path, monkeypatch)
    client = logged_in(create_app(PORT), BASE)
    claudecheck.check(conn)
    monkeypatch.setattr(claudesetup, "login", lambda: (False, "Nobody signed in within 10 minutes."))
    assert claudesetup.start(conn, "login")
    assert finished(conn)["state"] == "failed"
    page = client.get("/").text
    assert "Signing in did not work. Nobody signed in within 10 minutes." in page and "Sign in to Claude</button>" in page


def test_one_job_at_a_time_and_a_cut_off_job_reads_as_failed(conn, tmp_path, monkeypatch):
    fake_claude(tmp_path, monkeypatch)
    claudecheck.check(conn)
    assert claudesetup.start(conn, "nonsense") is False
    gate = __import__("threading").Event()
    monkeypatch.setattr(claudesetup, "login", lambda: (gate.wait(5), (True, ""))[1])
    assert claudesetup.start(conn, "login") and claudesetup.start(conn, "login") is False
    client = logged_in(create_app(PORT), BASE)
    banner = client.get("/").text
    assert "Sign in to Claude in the browser window" in banner and 'hx-trigger="every 2s"' in banner
    gate.set()
    assert finished(conn)["state"] == "done"
    # a job the database calls running, with no thread behind it (the daemon restarted)
    claudesetup.save(conn, "login", "running")
    assert claudesetup.load(conn)["state"] == "failed"
