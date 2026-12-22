"""Updates from GitHub: the check, the checkout checks, the update itself on a
real git repository, the banner and its routes, and the CLI."""

import io
import json
import os
import subprocess
import threading
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from conftest import logged_in

from vibetrack import about, cli, db, restart, updates
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
# conftest turns the daemon's check off for every test; the test of the
# check itself uses the real function.
REAL_MAYBE_CHECK = updates.maybe_check_async


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    monkeypatch.delenv("VIBETRACK_UPDATE_REPO", raising=False)
    monkeypatch.delenv("VIBETRACK_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(about, "current_version", lambda: "0.4.0")
    updates._preflight_cache.update(at=0.0, value=None)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


def release_json(version="0.5.0", **extra) -> dict:
    return {"tag_name": f"v{version}", "name": f"VibeTrack {version}", "body": "### Added\n- **Update now**",
            "html_url": f"https://github.com/kinzarra/vibetrack/releases/tag/v{version}",
            "published_at": "2027-01-15T10:00:00Z", "draft": False, "prerelease": False, **extra}


class FakeGitHub:
    """Stands in for `urlopen`: answers with a release, a status, or an error."""

    def __init__(self) -> None:
        self.answer: object = release_json()
        self.requests: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, int):
            raise HTTPError(request.full_url, self.answer, "status", {}, io.BytesIO(b""))
        return _Response(json.dumps(self.answer).encode())


class _Response(io.BytesIO):
    headers = {"ETag": '"e1"'}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(updates, "urlopen", fake)
    return fake


def store_release(conn, version="0.5.0") -> None:
    release = updates.parse_release(release_json(version), "kinzarra/vibetrack")
    db.set_meta(conn, updates.LATEST_KEY, json.dumps(
        {"repo": "kinzarra/vibetrack", "release": release, "checked_at": db.now(), "error": None}))


# ----------------------------------------------------------------- check


def test_parse_release_keeps_checked_fields_only():
    release = updates.parse_release(release_json(body="x" * 30000), "kinzarra/vibetrack")
    assert release["version"] == "0.5.0" and release["tag"] == "v0.5.0"
    assert len(release["notes"]) == updates.NOTES_LIMIT
    assert updates.parse_release(release_json(draft=True), "kinzarra/vibetrack") is None
    assert updates.parse_release(release_json(prerelease=True), "kinzarra/vibetrack") is None
    assert updates.parse_release({**release_json(), "tag_name": "v1.0.0; rm -rf /"}, "kinzarra/vibetrack") is None
    assert updates.parse_release("not a dict", "kinzarra/vibetrack") is None
    foreign = updates.parse_release({**release_json(), "html_url": "https://evil.example/x"}, "kinzarra/vibetrack")
    assert foreign["url"] == "https://github.com/kinzarra/vibetrack/releases/tag/v0.5.0"


def test_repo_comes_from_about_toml_and_env(monkeypatch, home):
    assert updates.repo() == "kinzarra/vibetrack"
    monkeypatch.setenv("VIBETRACK_UPDATE_REPO", "someone/fork")
    assert updates.repo() == "someone/fork"
    monkeypatch.setenv("VIBETRACK_UPDATE_REPO", "../../etc")
    assert updates.repo() == updates.DEFAULT_REPO


def test_check_stores_the_latest_release(conn, github):
    state = updates.check(conn)
    assert state["release"]["version"] == "0.5.0" and state["error"] is None
    assert updates.available(conn)["version"] == "0.5.0"
    request = github.requests[0]
    assert request.full_url == "https://api.github.com/repos/kinzarra/vibetrack/releases/latest"
    assert request.get_header("User-agent") == f"vibetrack/{__import__('vibetrack').__version__}"
    # not due again for six hours, unless forced
    updates.check(conn)
    assert len(github.requests) == 1
    github.answer = 304
    updates.check(conn, force=True)
    assert github.requests[1].get_header("If-none-match") == '"e1"'
    assert updates.available(conn)["version"] == "0.5.0"


def test_failed_check_keeps_the_release_and_retries_sooner(conn, github):
    updates.check(conn)
    github.answer = URLError("offline")
    state = updates.check(conn, force=True)
    assert "offline" in state["error"] and state["release"]["version"] == "0.5.0"
    assert not updates.due(conn) and updates.due(conn, now=db.now() + updates.RETRY_SEC)
    github.answer = 403
    assert "rate limit" in updates.check(conn, force=True)["error"]


def test_no_release_yet_and_older_release(conn, github):
    github.answer = 404
    assert updates.check(conn)["release"] is None and updates.available(conn) is None
    github.answer = release_json("0.4.0")
    updates.check(conn, force=True)
    assert updates.available(conn) is None  # the same version is not an update


def test_daemon_check_runs_in_a_thread_when_due(conn, github, monkeypatch):
    started = []
    real_thread = threading.Thread

    def thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        started.append(t)
        return t

    monkeypatch.setattr(updates.threading, "Thread", thread)
    assert REAL_MAYBE_CHECK() is True
    started[0].join(5)
    assert updates.available(conn)["version"] == "0.5.0"
    assert REAL_MAYBE_CHECK() is False  # checked just now
    monkeypatch.setenv("VIBETRACK_UPDATE_CHECK", "0")
    db.set_meta(conn, updates.LATEST_KEY, "{}")
    assert REAL_MAYBE_CHECK() is False


# ------------------------------------------------------- a real checkout


def run(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit_version(repo: Path, version: str, message: str) -> None:
    init = repo / "src" / "vibetrack" / "__init__.py"
    init.parent.mkdir(parents=True, exist_ok=True)
    init.write_text(f'__version__ = "{version}"\n')
    (repo / "pyproject.toml").write_text("[project]\nname = 'vibetrack'\n")
    run(repo, "git", "add", "-A")
    run(repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message)


@pytest.fixture
def checkout(tmp_path, monkeypatch, home):
    """An "upstream" with releases v0.4.0 and v0.5.0, and the user's clone at v0.4.0."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    run(upstream, "git", "init", "-q", "-b", "main")
    commit_version(upstream, "0.4.0", "0.4.0")
    run(upstream, "git", "tag", "v0.4.0")
    commit_version(upstream, "0.5.0", "0.5.0")
    run(upstream, "git", "tag", "v0.5.0")
    local = tmp_path / "vibetrack"
    run(tmp_path, "git", "clone", "-q", str(upstream), str(local))
    run(local, "git", "reset", "-q", "--hard", "v0.4.0")
    run(local, "git", "tag", "-d", "v0.5.0")
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho synced >> \"$(dirname \"$0\")/uv.calls\"\nexit ${FAKE_UV_EXIT:-0}\n")
    uv.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_UV_BIN", str(uv))
    monkeypatch.setattr(updates, "install_root", lambda: local)
    monkeypatch.setattr(updates, "CLONE_URL", str(upstream))
    return local


def head_version(repo: Path) -> str:
    return (repo / "src" / "vibetrack" / "__init__.py").read_text().split('"')[1]


def test_preflight_reasons(checkout, tmp_path):
    assert updates.preflight() is None
    (checkout / "src" / "vibetrack" / "__init__.py").write_text("changed\n")
    assert "uncommitted changes in 1 file" in updates.preflight()
    run(checkout, "git", "checkout", "-q", "--", ".")
    (checkout / "new-untracked.txt").write_text("fine")
    assert updates.preflight() is None
    run(checkout, "git", "checkout", "-q", "--detach")
    assert "detached HEAD" in updates.preflight()
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").write_text("")
    assert "not running from a git checkout" in updates.preflight(plain)


def test_apply_installs_the_release_and_asks_for_a_soft_restart(conn, checkout, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(restart, "daemon_alive", lambda c: True)
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "done", final
    assert head_version(checkout) == "0.5.0"
    assert (checkout.parent / "uv.calls").read_text() == "synced\n"
    assert restart.pending(conn)["command"] == "update 0.5.0"
    assert updates.banner(conn)["state"] == "restarting"
    # the new daemon runs 0.5.0
    monkeypatch.setattr(about, "current_version", lambda: "0.5.0")
    assert updates.banner(conn) == {"state": "updated", "to": "0.5.0"}
    updates.dismiss(conn)
    assert updates.progress(conn) is None and updates.banner(conn) is None


def test_apply_without_a_daemon_says_how_to_start_it(conn, checkout, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(restart, "daemon_alive", lambda c: False)
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "done" and "vibetrack install" in final["note"]
    assert restart.pending(conn) is None
    assert updates.banner(conn)["state"] == "installed"


def test_apply_refuses_local_commits_and_changes_nothing(conn, checkout):
    store_release(conn)
    (checkout / "mine.txt").write_text("local work")
    run(checkout, "git", "add", "mine.txt")
    run(checkout, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "mine")
    before = run(checkout, "git", "rev-parse", "HEAD")
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "failed" and "commits that are not in the release" in final["error"]
    assert run(checkout, "git", "rev-parse", "HEAD") == before


def test_apply_rolls_back_when_uv_sync_fails(conn, checkout, monkeypatch):
    store_release(conn)
    monkeypatch.setenv("FAKE_UV_EXIT", "1")
    before = run(checkout, "git", "rev-parse", "HEAD")
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "failed" and "uv sync failed" in final["error"]
    assert run(checkout, "git", "rev-parse", "HEAD") == before and head_version(checkout) == "0.4.0"
    assert restart.pending(conn) is None


def test_apply_rolls_back_when_uv_sync_hangs(conn, checkout, monkeypatch, tmp_path):
    """A timeout left the new code in place with the old dependencies, and no way back."""
    store_release(conn)
    slow = tmp_path / "slow-uv"
    slow.write_text("#!/bin/sh\nexec sleep 5\n")
    slow.chmod(0o755)
    monkeypatch.setattr(updates, "find_uv", lambda: str(slow))
    monkeypatch.setattr(updates, "SYNC_TIMEOUT_SEC", 0.3)
    before = run(checkout, "git", "rev-parse", "HEAD")
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "failed" and "did not finish" in final["error"] and "put back" in final["error"]
    assert run(checkout, "git", "rev-parse", "HEAD") == before and head_version(checkout) == "0.4.0"


def test_an_update_left_behind_by_a_newer_version_shows_no_restart(conn, monkeypatch):
    updates.claim(conn, "0.5.0")
    updates.write(conn, status="done", finished_at=1)
    monkeypatch.setattr(updates.about, "current_version", lambda: "0.4.0")
    assert updates.banner(conn)["state"] == "restarting"
    monkeypatch.setattr(updates.about, "current_version", lambda: "0.6.0")
    assert updates.banner(conn) is None


def test_apply_refuses_a_tag_with_another_version(conn, checkout, tmp_path):
    upstream = tmp_path / "upstream"
    commit_version(upstream, "0.5.1-wrong", "bad")
    run(upstream, "git", "tag", "-f", "v0.5.0")
    store_release(conn)
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "failed" and "does not carry version 0.5.0" in final["error"]
    assert head_version(checkout) == "0.4.0"


def test_apply_refuses_a_dirty_checkout(conn, checkout):
    store_release(conn)
    (checkout / "pyproject.toml").write_text("edited")
    updates.claim(conn, "0.5.0")
    final = updates.apply(conn, "0.5.0", log=lambda text: None)
    assert final["status"] == "failed" and "uncommitted changes" in final["error"]


# ------------------------------------------------------- claim and banner


def test_claim_is_once_and_a_dead_update_fails(conn):
    updates.claim(conn, "0.5.0")
    with pytest.raises(updates.UpdateError, match="already running"):
        updates.claim(conn, "0.5.0")
    updates.write(conn, pid=2 ** 22 + 12345)  # no such process
    state = updates.banner(conn)
    assert state["state"] == "failed" and "ended unexpectedly" in state["error"]
    updates.claim(conn, "0.5.0")  # a failed one does not block the next


def test_banner_available_blocked_and_later(conn, monkeypatch):
    assert updates.banner(conn) is None
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    state = updates.banner(conn)
    assert state["state"] == "available" and state["release"]["version"] == "0.5.0" and state["blocked"] is None
    monkeypatch.setattr(updates, "preflight", lambda root=None: "the folder is dirty")
    updates._preflight_cache.update(at=0.0, value=None)
    assert updates.banner(conn)["blocked"] == "the folder is dirty"
    updates.dismiss(conn)
    assert updates.banner(conn) is None
    store_release(conn, "0.6.0")  # a newer release shows again
    assert updates.banner(conn)["release"]["version"] == "0.6.0"


def test_dismissing_a_failure_offers_the_release_again(conn, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    updates.claim(conn, "0.5.0")
    updates.write(conn, status="failed", error="boom")
    assert updates.banner(conn)["state"] == "failed"
    updates.dismiss(conn)
    assert updates.banner(conn)["state"] == "available"


def test_start_checks_the_version_and_the_checkout(conn, monkeypatch):
    spawned = []
    monkeypatch.setattr(updates, "spawn", lambda version: spawned.append(version) or os.getpid())
    with pytest.raises(updates.UpdateError, match="not the release"):
        updates.start(conn, "0.5.0")  # nothing found yet
    store_release(conn)
    with pytest.raises(updates.UpdateError, match="no version"):
        updates.start(conn, "../../x")
    monkeypatch.setattr(updates, "preflight", lambda root=None: "the folder is dirty")
    with pytest.raises(updates.UpdateError, match="cannot update automatically: the folder is dirty"):
        updates.start(conn, "0.5.0")
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    state = updates.start(conn, "0.5.0")
    assert spawned == ["0.5.0"] and state["pid"] == os.getpid() and state["status"] == "running"


# ----------------------------------------------------------------- web


@pytest.fixture
def client(home):
    return logged_in(create_app(PORT), BASE)


def token_of(client) -> str:
    return client.app.state.token


def test_pages_show_the_banner_with_update_now(client, conn, monkeypatch):
    assert 'id="update-banner"' in client.get("/").text
    assert "is out" not in client.get("/").text
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    html = client.get("/tasks").text
    assert "VibeTrack 0.5.0 is out" in html and "You have 0.4.0" in html
    assert 'action="/update"' in html and 'name="version" value="0.5.0"' in html
    assert "<strong>Update now</strong>" in html  # the release notes, as safe Markdown


def test_blocked_banner_offers_the_command(client, conn, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: "the folder has uncommitted changes")
    html = client.get("/").text
    assert "Can't update from here: the folder has uncommitted changes" in html
    assert 'action="/update"' not in html and "Copy update command" in html


def test_update_now_needs_the_token_and_the_right_version(client, conn, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    spawned = []
    monkeypatch.setattr(updates, "spawn", lambda version: spawned.append(version) or os.getpid())
    assert client.post("/update", data={"version": "0.5.0"}).status_code == 403
    wrong = client.post("/update", data={"_token": token_of(client), "version": "0.4.9"},
                        headers={"HX-Request": "true"})
    assert wrong.status_code == 422 and "not the release to install" in wrong.text and not spawned
    ok = client.post("/update", data={"_token": token_of(client), "version": "0.5.0"},
                     headers={"HX-Request": "true"})
    assert ok.status_code == 200 and "Updating VibeTrack to 0.5.0" in ok.text and 'hx-trigger="every 2s"' in ok.text
    assert spawned == ["0.5.0"]
    again = client.post("/update", data={"_token": token_of(client), "version": "0.5.0"},
                        headers={"HX-Request": "true"})
    assert again.status_code == 422 and "already running" in again.text


def test_poll_reloads_the_page_on_the_new_version(client, conn, monkeypatch):
    store_release(conn)
    updates.claim(conn, "0.5.0")
    updates.write(conn, pid=None)
    assert "Updating VibeTrack" in client.get("/partials/update", headers={"HX-Request": "true"}).text
    updates.write(conn, status="done", step="Installed", note=None)
    monkeypatch.setattr(about, "current_version", lambda: "0.5.0")
    response = client.get("/partials/update", headers={"HX-Request": "true"})
    assert response.headers.get("HX-Refresh") == "true"
    assert "VibeTrack is updated to 0.5.0" in client.get("/").text


def test_later_hides_the_banner(client, conn, monkeypatch):
    store_release(conn)
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    response = client.post("/update/dismiss", data={"_token": token_of(client)}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and "is out" not in response.text
    assert "is out" not in client.get("/").text


def test_about_check_now(client, conn, github, monkeypatch):
    monkeypatch.setattr(updates, "preflight", lambda root=None: None)
    assert "Not checked for updates yet" in client.get("/about").text
    response = client.post("/update/check", data={"_token": token_of(client), "next": "/about"},
                           follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/about"
    html = client.get("/about").text
    assert "Version 0.5.0 is available" in html and "VibeTrack 0.5.0 is out" in html


# ----------------------------------------------------------------- CLI


def test_cli_update_check(conn, github, capsys):
    assert cli.main(["update", "--check"]) == 0
    assert "VibeTrack 0.5.0 is available (you have 0.4.0)" in capsys.readouterr().out
    github.answer = release_json("0.4.0")
    assert cli.main(["update", "--check"]) == 0
    assert "is the latest release" in capsys.readouterr().out


def test_cli_update_refuses_a_bad_version(home):
    with pytest.raises(SystemExit, match="takes a version"):
        cli.main(["update", "--apply", "main; rm"])


def test_cli_update_installs(conn, github, checkout, monkeypatch, capsys):
    monkeypatch.setattr(restart, "daemon_alive", lambda c: True)
    assert cli.main(["update"]) == 0
    assert head_version(checkout) == "0.5.0"
    out = capsys.readouterr().out
    assert "Downloading VibeTrack 0.5.0" in out and "restarts with the new code" in out
