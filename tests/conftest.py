"""Shared test helpers."""

import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vibetrack import db, launchd, paths, session, store, updates

class RealLaunchdTouched(AssertionError):
    pass


@pytest.fixture(autouse=True)
def never_touch_real_launchd(monkeypatch, tmp_path):
    """A test must never run the real `launchctl` or read or write the user's
    ~/Library/LaunchAgents: a restart of the real daemon cuts off the agents
    that are working. Every test fails loudly if it tries; the tests of the
    install and restart commands use `fake_launchd`, which replaces both."""
    def launchctl(*args):
        raise RealLaunchdTouched(f"a test ran launchctl {' '.join(args)}; use the fake_launchd fixture")

    def plist_path():
        raise RealLaunchdTouched("a test reached ~/Library/LaunchAgents; use the fake_launchd fixture")

    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "launchctl":
            raise RealLaunchdTouched(f"a test ran {' '.join(map(str, cmd))} through subprocess")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(launchd, "launchctl", launchctl)
    monkeypatch.setattr(launchd, "plist_path", plist_path)
    # nor GitHub: the daemon's update check is off, and a request fails the test
    def urlopen(*args, **kwargs):
        raise RealLaunchdTouched("a test reached the network (update check); fake updates.urlopen")

    monkeypatch.setattr(updates, "urlopen", urlopen)
    monkeypatch.setattr(updates, "maybe_check_async", lambda: False)
    monkeypatch.setattr(subprocess, "run", run)
    # no look at the user's Claude Code config either (`install` checks the MCP registration)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    # nor at the Keychain: database passwords live in a file of the test (keychain.py)
    monkeypatch.setenv("VIBETRACK_KEYCHAIN_FILE", str(tmp_path / "keychain.json"))
    yield


# Where the user's real VibeTrack lives, worked out before any test changes HOME.
LIVE_HOME = (Path.home() / ".vibetrack").resolve()


class LiveHomeTouched(AssertionError):
    pass


@pytest.fixture(autouse=True)
def never_touch_live_home(monkeypatch, tmp_path):
    """Every test works in a temporary VIBETRACK_HOME. A test that forgets to set
    one gets `tmp_path/vibetrack-home`; one that still opens `~/.vibetrack` (the
    live database, logs and secret) fails loudly instead of changing them. The
    variables of an agent's run are dropped too, so the tests behave the same
    when they run inside one (the tests of those variables set them)."""
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vibetrack-home"))
    for name in (db.AGENT_RUN_ENV, db.LIVE_HOME_ENV):
        monkeypatch.delenv(name, raising=False)
    real_home, real_connect = paths.home, db.connect

    def check(folder: Path) -> None:
        if Path(folder).expanduser().resolve() == LIVE_HOME:
            raise LiveHomeTouched(f"a test opened the live VibeTrack folder {LIVE_HOME}; "
                                  "set VIBETRACK_HOME to a temporary folder (monkeypatch.setenv, tmp_path)")

    def home():
        check(Path(os.environ.get("VIBETRACK_HOME") or LIVE_HOME))
        return real_home()

    def connect(path=None, *args, **kwargs):
        if path is not None:
            check(Path(path).parent)
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(paths, "home", home)
    monkeypatch.setattr(db, "connect", connect)
    yield


class FakeLaunchd:
    """Stands in for `launchctl`: a job that is loaded or not, and the calls made."""

    def __init__(self, plist_dir: Path) -> None:
        self.plist_dir = plist_dir
        self.loaded = False
        self.calls: list[tuple] = []

    def launchctl(self, *args):
        self.calls.append(args)
        verb = args[0]
        if verb == "bootstrap":
            self.loaded = True
        elif verb == "bootout":
            self.loaded = False
        elif verb == "print":
            return subprocess.CompletedProcess(args, 0 if self.loaded else 113, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def verbs(self) -> list[str]:
        return [call[0] for call in self.calls if call[0] != "print"]


@pytest.fixture
def fake_launchd(monkeypatch, tmp_path):
    """The install and restart commands against a pretend launchd and a plist in tmp_path."""
    fake = FakeLaunchd(tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd, "launchctl", fake.launchctl)
    monkeypatch.setattr(launchd, "plist_path", lambda: fake.plist_dir / f"{launchd.label()}.plist")
    monkeypatch.setattr(launchd, "wait_unloaded", lambda timeout_sec=30: True)
    return fake


def logged_in(app, base_url: str) -> TestClient:
    """A dashboard client that went through `/login?t=<secret>` like a browser
    after `vibetrack open`, and sends the Origin a browser sends on a POST."""
    client = TestClient(app, base_url=base_url, headers={"Origin": base_url})
    response = client.get(f"/login?t={session.secret()}", follow_redirects=False)
    assert response.status_code == 303 and session.COOKIE in response.cookies
    return client


def plain_project(conn, name, key, repo_paths, labels=None) -> int:
    """A project whose folders need not be git repositories: for the tests of
    everything but the isolation of runs (tests/test_worktree.py), which use
    plain folders and a fake `claude`."""
    project = store.create_project(conn, name, key, repo_paths, labels)
    store.set_project_allow_no_git(conn, project, True)
    return project


@pytest.fixture(autouse=True)
def local_by_default(request, monkeypatch):
    """Tests build projects on repositories with made-up GitHub or GitLab
    origins and choose the delivery themselves; a new project of the real
    app opens pull requests when its repository has a host
    (store.default_delivery, tested on its own: mark `real_default_delivery`)."""
    if "real_default_delivery" not in request.keywords:
        from vibetrack import store
        monkeypatch.setattr(store, "default_delivery", lambda repo_paths: "local")
