"""The security review's findings: login cookie, request guards, private
files, run permissions, and inputs that must not hang or turn into flags."""

import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import logged_in, plain_project
from vibetrack import agents, attachments, cli, db, housekeeping, paths, runner, session, store, users
from vibetrack.web import markdown, runlog
from vibetrack.web.app import MAX_BODY, create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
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
def app(home):
    return create_app(PORT)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def anon(app):
    """A browser that never logged in."""
    return TestClient(app, base_url=BASE, headers={"Origin": BASE})


@pytest.fixture
def data(conn, home):
    repo = home / "repo"
    repo.mkdir()
    project = plain_project(conn, "Site", "SITE", [str(repo)])
    task = store.create_task(conn, project, "Fix", "fix it")
    shot = store.add_attachment(conn, task, "a.png", PNG)
    return {"project": project, "task": task, "shot": shot, "repo": repo}


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ------------------------------------------------------------ login (H1)


def test_without_the_cookie_nothing_is_served(anon, app, conn, data):
    token = app.state.token
    for url in ("/", "/tasks", f"/tasks/{data['task']}", "/agents", "/agents/new", "/projects"):
        response = anon.get(url)
        assert response.status_code == 401, url
        assert "vibetrack open" in response.text and token not in response.text, url
        assert "Fix" not in response.text and "SITE" not in response.text, url
    for url in ("/partials/scheduler", "/partials/tasks/board", f"/partials/tasks/{data['task']}/feed",
                f"/attachments/{data['shot']}/a.png", "/partials/picker/browse?path=/"):
        response = anon.get(url, headers={"HX-Request": "true"} if "partials" in url else {})
        assert response.status_code == 401 and PNG not in response.content and token not in response.text, url
    before = conn.execute("SELECT count(*) FROM comments").fetchone()[0]
    response = anon.post(f"/tasks/{data['task']}/comments", data={"_token": token, "body": "hi"},
                         headers={"X-VT-Token": token})
    assert response.status_code == 401
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == before
    # open paths
    assert anon.get("/healthz").json() == {"ok": True}
    assert anon.get("/static/app.css").status_code == 200


def test_login_sets_a_strict_http_only_cookie_and_drops_the_secret(anon, conn):
    response = anon.get(f"/login?t={session.secret()}", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"
    cookie = response.headers["set-cookie"]
    token = response.cookies[session.COOKIE]
    assert cookie.startswith(f"{session.COOKIE}={token};")
    flags = {part.strip().split("=")[0].lower() for part in cookie.split(";")[1:]}
    assert {"httponly", "samesite", "path", "max-age"} <= flags
    assert "samesite=strict" in cookie.lower() and "path=/" in cookie.lower()
    assert f"max-age={session.TTL}" in cookie.lower()
    assert token != session.secret() and session.secret() not in cookie  # a random token, not the secret
    assert anon.get("/").status_code == 200


@pytest.mark.parametrize("value", ["", "wrong", "x" * 43])
def test_a_wrong_login_secret_is_refused(anon, value):
    response = anon.get(f"/login?t={value}", follow_redirects=False)
    assert response.status_code == 401 and "set-cookie" not in response.headers
    assert anon.get("/").status_code == 401


def test_a_forged_cookie_is_refused(app):
    forged = TestClient(app, base_url=BASE, cookies={session.COOKIE: "0" * 64})
    assert forged.get("/").status_code == 401
    raw = TestClient(app, base_url=BASE, cookies={session.COOKIE: session.secret()})
    assert raw.get("/").status_code == 401  # the secret itself is not the cookie
    # nor is the old cookie (an HMAC of the secret) that VibeTrack set before sessions
    import hashlib
    import hmac

    old = hmac.new(session.secret().encode(), b"vibetrack dashboard session v1", hashlib.sha256).hexdigest()
    legacy = TestClient(app, base_url=BASE, cookies={session.COOKIE: old})
    assert legacy.get("/").status_code == 401
    assert legacy.post("/tasks/1/comments", data={"body": "x"}).status_code == 401


def test_post_needs_origin_or_fetch_site_even_with_cookie_and_token(app, conn, data):
    client = logged_in(app, BASE)
    bare = TestClient(app, base_url=BASE, cookies=dict(client.cookies))  # no default Origin
    token = app.state.token
    body = {"_token": token, "body": "hi"}
    url = f"/tasks/{data['task']}/comments"
    assert bare.post(url, data=body, headers={"X-VT-Token": token}, follow_redirects=False).status_code == 403
    assert bare.post(url, data=body, headers={"Origin": "null"}, follow_redirects=False).status_code == 403
    assert bare.post(url, data=body, headers={"Sec-Fetch-Site": "none"}, follow_redirects=False).status_code == 403
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0
    for headers in ({"Origin": BASE}, {"Sec-Fetch-Site": "same-origin"},
                    {"Origin": "null", "Sec-Fetch-Site": "same-origin"}):
        assert bare.post(url, data=body, headers=headers, follow_redirects=False).status_code == 303, headers


def test_the_secret_is_private_and_kept_across_app_instances(home):
    first = create_app(PORT)
    value = session.secret()
    path = paths.secret_path()
    assert mode(path) == 0o600 and len(value) >= 40
    client = logged_in(first, BASE)
    second = create_app(PORT)
    assert session.secret() == value and first.state.token == second.state.token  # open pages keep working
    # the session is in the database, so a restarted dashboard still knows it
    again = TestClient(second, base_url=BASE, cookies=dict(client.cookies))
    assert again.get("/").status_code == 200


def test_rotation_logs_every_browser_out(app, capsys):
    client = logged_in(app, BASE)
    old_secret = session.secret()
    assert client.get("/").status_code == 200
    cli.main(["secret", "--rotate"])
    out = capsys.readouterr().out
    new_secret = session.secret()
    assert new_secret != old_secret and mode(paths.secret_path()) == 0o600
    assert "/login?t=" in out and new_secret not in out  # a one-time link, never the secret
    assert client.get("/").status_code == 401  # the running app re-reads the secret
    assert client.get(f"/login?t={old_secret}", follow_redirects=False).status_code == 401
    assert logged_in(app, BASE).get("/").status_code == 200


def test_rotation_deletes_every_session_of_every_user(app, conn, capsys):
    first, second = logged_in(app, BASE), logged_in(app, BASE)
    viewer, _ = login_as(app, conn, "viewer")
    assert len(sessions(conn)) == 3
    cli.main(["secret", "--rotate"])
    assert sessions(conn) == []
    for browser in (first, second, viewer):
        assert browser.get("/").status_code == 401
    # users stay: only the logins go
    assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 2


# ---------------------------------------------------------- sessions


def sessions(conn):
    return conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()


def test_login_creates_a_session_of_the_owner_and_stores_only_the_hash(anon, conn):
    assert sessions(conn) == []
    response = anon.get(f"/login?t={session.secret()}", headers={"User-Agent": "TestBrowser/1.0"},
                        follow_redirects=False)
    token = response.cookies[session.COOKIE]
    (row,) = sessions(conn)
    owner = users.owner(conn)
    assert row["user_id"] == owner["id"] and row["user_agent"] == "TestBrowser/1.0"
    assert row["token_hash"] == session.hash_token(token) != token
    assert row["expires_at"] == row["created_at"] + session.TTL and row["last_seen_at"] == row["created_at"]
    # the token itself is nowhere in the database file
    dump = "\n".join(conn.iterdump())
    assert token not in dump
    # every login is a session of its own
    anon.get(f"/login?t={session.secret()}", follow_redirects=False)
    assert len(sessions(conn)) == 2


def test_an_unknown_expired_or_revoked_session_is_sent_to_login(app, conn):
    client = logged_in(app, BASE)
    assert client.get("/").status_code == 200
    # unknown token: the page is the login page, a fragment or a POST gets 401
    stranger = TestClient(app, base_url=BASE, cookies={session.COOKIE: "a" * 43}, headers={"Origin": BASE})
    response = stranger.get("/")
    assert response.status_code == 401 and "vibetrack open" in response.text
    assert stranger.get("/partials/scheduler", headers={"HX-Request": "true"}).status_code == 401
    assert stranger.post("/tasks/1/comments", data={"body": "x"}).status_code == 401
    # expired: the same browser, once its session is past `expires_at`
    conn.execute("UPDATE sessions SET expires_at = ?", (db.now() - 1,))
    response = client.get("/")
    assert response.status_code == 401 and "vibetrack open" in response.text
    assert client.get("/healthz").status_code == 200  # open paths stay open
    # a session whose row is gone
    fresh = logged_in(app, BASE)
    assert fresh.get("/").status_code == 200
    conn.execute("DELETE FROM sessions")
    assert fresh.get("/").status_code == 401


def test_using_a_session_moves_last_seen_and_the_expiry(app, conn):
    client = logged_in(app, BASE)
    old = db.now() - 10 * 86400
    conn.execute("UPDATE sessions SET created_at = ?, last_seen_at = ?, expires_at = ?",
                 (old, old, old + session.TTL))
    assert client.get("/").status_code == 200
    (row,) = sessions(conn)
    assert row["last_seen_at"] >= db.now() - 5 and row["expires_at"] >= db.now() + session.TTL - 5
    assert row["created_at"] == old
    # polling does not write on every request: within TOUCH_EVERY nothing moves
    seen = row["last_seen_at"] - 30
    conn.execute("UPDATE sessions SET last_seen_at = ?", (seen,))
    assert client.get("/").status_code == 200
    assert sessions(conn)[0]["last_seen_at"] == seen


def test_lookup_ignores_a_disabled_user_and_junk(conn):
    owner = users.owner(conn)
    token = session.create(conn, owner["id"])
    assert session.lookup(conn, token)["id"] == owner["id"]
    for junk in (None, "", "short", "x" * 500, 12345):
        assert session.lookup(conn, junk) is None
    conn.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (db.now(), owner["id"]))
    assert session.lookup(conn, token) is None


def test_a_user_keeps_a_bounded_number_of_sessions(conn, monkeypatch):
    monkeypatch.setattr(session, "MAX_SESSIONS", 3)
    owner = users.owner(conn)
    tokens = [session.create(conn, owner["id"], now=1000 + i) for i in range(5)]
    assert len(sessions(conn)) == 3
    assert [session.lookup(conn, t, now=1010) is not None for t in tokens] == [False, False, True, True, True]


def test_housekeeping_deletes_expired_sessions_only(conn):
    owner = users.owner(conn)
    now = db.now()
    old = session.create(conn, owner["id"], now=now - session.TTL - 10)
    alive = session.create(conn, owner["id"], now=now)
    assert housekeeping.prune_sessions(conn) == 1
    assert session.lookup(conn, old) is None and session.lookup(conn, alive) is not None
    assert housekeeping.run(conn)["sessions_removed"] == 0
    conn.execute("UPDATE sessions SET expires_at = ?", (now - 1,))
    assert housekeeping.run(conn)["sessions_removed"] == 1
    assert sessions(conn) == []


def test_deleting_a_user_deletes_their_sessions(conn):
    ann = store.create_person(conn, "Ann")
    ann_user = users.create(conn, ann, "Ann", "member")
    session.create(conn, ann_user)
    session.create(conn, users.owner(conn)["id"])
    conn.execute("DELETE FROM users WHERE id = ?", (ann_user,))
    assert [r["user_id"] for r in sessions(conn)] == [users.owner(conn)["id"]]


# ------------------------------------------------------------ roles


def login_as(app, conn, role):
    """A browser logged in as a new user with `role` (no login link exists
    for other people yet: the session is made directly)."""
    actor = store.create_person(conn, f"{role.title()} Person")
    user = users.create(conn, actor, f"{role.title()} Person", role)
    client = TestClient(app, base_url=BASE, headers={"Origin": BASE})
    client.cookies.set(session.COOKIE, session.create(conn, user))
    return client, actor


def test_a_viewer_reads_but_every_post_is_403(app, conn, data):
    viewer, _ = login_as(app, conn, "viewer")
    token = app.state.token
    assert viewer.get(f"/tasks/{data['task']}").status_code == 200
    before = conn.execute("SELECT count(*) FROM comments").fetchone()[0]
    status = store.get_task(conn, data["task"])["status"]
    for url, body in ((f"/tasks/{data['task']}/comments", {"body": "hi"}),
                      (f"/tasks/{data['task']}/status", {"status": "done"}), ("/agents", {"name": "X"})):
        for headers in ({}, {"X-VT-Token": token}):
            response = viewer.post(url, data={"_token": token, **body}, headers=headers, follow_redirects=False)
            assert response.status_code == 403, url
            assert "viewer" in response.text
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == before
    assert store.get_task(conn, data["task"])["status"] == status != "done"


@pytest.mark.parametrize("role", ["owner", "manager", "member"])
def test_the_other_roles_may_write(app, conn, data, role):
    client, actor = login_as(app, conn, role)
    token = app.state.token
    response = client.post(f"/tasks/{data['task']}/comments", data={"_token": token, "body": "hi"},
                           headers={"X-VT-Token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert conn.execute("SELECT actor_id FROM comments WHERE body = 'hi'").fetchone()[0] == actor


def test_can_and_require(conn):
    owner = users.owner(conn)
    assert users.can(owner, "read") and users.can(owner, "write")
    users.require(owner, "write")
    viewer = {"role": "viewer", "disabled_at": None}
    assert users.can(viewer, "read") and not users.can(viewer, "write")
    with pytest.raises(users.Forbidden, match="viewer"):
        users.require(viewer, "write")
    assert not users.can({"role": "owner", "disabled_at": 5}, "read")
    assert not users.can({"role": "wizard", "disabled_at": None}, "read")
    assert not users.can(None, "read")
    with pytest.raises(users.Forbidden):
        users.require(None, "read")


def test_users_are_validated(conn):
    ann = store.create_person(conn, "Ann")
    for kwargs, message in (({"role": "root"}, "role must be"), ({"role": "member", "name": " "}, "name must be"),
                            ({"role": "member", "email": "e" * 300}, "email is longer")):
        with pytest.raises(users.Invalid, match=message):
            users.create(conn, ann, **{"name": "Ann", **kwargs})
    agent_actor = conn.execute("SELECT actor_id FROM agents LIMIT 1").fetchone()[0]
    with pytest.raises(users.Invalid, match="human"):
        users.create(conn, agent_actor, "Bot", "member")
    with pytest.raises(users.Invalid, match="human"):
        users.create(conn, 9999, "Ghost", "member")
    users.create(conn, ann, "Ann", "member", email=" ann@example.com ")
    assert conn.execute("SELECT email FROM users WHERE actor_id = ?", (ann,)).fetchone()[0] == "ann@example.com"
    with pytest.raises(users.Invalid, match="already"):
        users.create(conn, ann, "Ann", "member")


def test_open_and_status_print_the_login_link(home, capsys, monkeypatch):
    from vibetrack import launchd, mcp_register

    # no look at the real launchd or Claude Code config
    monkeypatch.setattr(launchd, "is_loaded", lambda: False)
    monkeypatch.setattr(mcp_register, "is_registered", lambda: None)
    os.environ["VIBETRACK_PORT"] = "7984"
    try:
        cli.main(["open", "--no-browser"])
        out = capsys.readouterr().out
        assert "http://127.0.0.1:7984/login?t=" in out and session.secret() not in out
        cli.main(["status"])
        assert session.secret() not in capsys.readouterr().out
        cli.main(["status", "--link"])
        out = capsys.readouterr().out
        assert "/login?t=" in out and session.secret() not in out
    finally:
        del os.environ["VIBETRACK_PORT"]


# ------------------------------------------------------- cross-site (L3)


def test_cross_site_requests_are_refused_except_page_navigations(client, data):
    image = f"/attachments/{data['shot']}/a.png"
    assert client.get(image).content == PNG
    for site in ("cross-site", "same-site"):
        assert client.get(image, headers={"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "no-cors",
                                          "Sec-Fetch-Dest": "image"}).status_code == 403
        nav = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        assert client.get(image, headers=nav).status_code == 403
        assert client.get("/partials/picker/browse", headers=nav).status_code == 403
        assert client.get("/partials/scheduler", headers={"Sec-Fetch-Site": site}).status_code == 403
        assert client.get("/tasks", headers=nav).status_code == 200  # a link to the dashboard
        assert client.get("/tasks", headers={**nav, "Sec-Fetch-Dest": "iframe"}).status_code == 403


def test_isolation_headers_on_every_response(client, anon, data):
    for response in (client.get("/"), anon.get("/"), client.get("/static/app.css"),
                     client.get(f"/attachments/{data['shot']}/a.png"), anon.get("/login?t=x"),
                     client.get("/", headers={"Host": "evil.example"})):
        assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"


# ------------------------------------------------------ request size (L4)


def test_large_or_unauthenticated_bodies_are_refused_before_reading(client, anon, app, data):
    url = f"/tasks/{data['task']}/attachments"
    headers = {"Content-Type": "multipart/form-data; boundary=x", "Content-Length": str(MAX_BODY + 1),
               "X-VT-Token": app.state.token}

    def body():
        raise AssertionError("the body must not be read")
        yield b""  # pragma: no cover

    for c in (client, anon):
        assert c.post(url, content=body(), headers=headers).status_code == 413
    # without a login, a multipart body that fits is refused before it is parsed
    small = anon.post(url, files=[("files", ("a.png", PNG, "image/png"))], headers={"X-VT-Token": app.state.token})
    assert small.status_code == 401
    chunked = client.post(url, content=iter([b"--x--\r\n"]),
                          headers={"Content-Type": "multipart/form-data; boundary=x", "X-VT-Token": app.state.token})
    assert chunked.status_code == 411
    # the plain (non-htmx) editor forms still post the token as a form field
    ok = client.post(url, data={"_token": app.state.token}, files=[("files", ("b.png", PNG, "image/png"))],
                     follow_redirects=False)
    assert ok.status_code == 303 and len(attachments.rows(db.connect(), data["task"])) == 2


# ------------------------------------------------------- private files (M1)


def test_data_folder_files_are_private(home, monkeypatch):
    old = os.umask(0o022)
    try:
        vt = home / "vt"
        vt.mkdir(mode=0o755)
        (vt / "daemon.log").write_text("x")
        (vt / "logs").mkdir(mode=0o755)
        (vt / "logs" / "old.jsonl").write_text("x")
        os.chmod(vt / "daemon.log", 0o644)
        os.chmod(vt / "logs" / "old.jsonl", 0o644)
        cli.main(["open", "--no-browser"])  # any command: umask and the folder are fixed first
        assert stat.S_IMODE(os.umask(0o022)) == 0o077
        conn = db.connect()
        (home / "repo").mkdir()
        project = plain_project(conn, "Site", "SITE", [str(home / "repo")])
        task = store.create_task(conn, project, "t", "p")
        store.add_attachment(conn, task, "a.png", PNG)
        run_id = store.run_now(conn, task)
        assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
        conn.close()
        assert mode(vt) == 0o700
        for path in (vt / "vibetrack.db", vt / "vibetrack.db-wal", vt / "daemon.log", vt / "logs" / "old.jsonl",
                     vt / "logs" / f"run-{run_id}.jsonl", vt / "secret",
                     attachments.file_path(attachments.rows(db.connect(), task)[0])):
            assert mode(path) == 0o600, path
        for path in (vt / "logs", vt / "attachments"):
            assert mode(path) == 0o700, path
    finally:
        os.umask(old)


# ---------------------------------------------- run permissions (M2, H1, L2)


def build(conn, data, **fields):
    store.update_task(conn, data["task"], **fields)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (data["task"],)).fetchone()
    return runner.build_command("claude", task, "sid", ["/extra"], None, settings=agents.resolve(conn, task))


@pytest.mark.parametrize("mode_key, expected", [("auto", "auto"), ("acceptEdits", "acceptEdits"),
                                                ("default", "dontAsk")])
def test_every_run_names_its_permission_mode(conn, data, mode_key, expected):
    cmd = build(conn, data, permission_mode=mode_key)
    modes = [arg for arg in cmd if arg.startswith("--permission-mode")]
    assert modes == [f"--permission-mode={expected}"]
    assert expected in ("auto", "acceptEdits", "dontAsk")
    plain = runner.build_command("claude", {"id": 1, "title": "t", "permission_mode": None}, "sid", [])
    assert "--permission-mode=auto" in plain


def test_runs_get_deny_rules_for_vibetrack_data_and_the_dashboard(conn, data, home):
    other = store.create_task(conn, data["project"], "Other", "p")
    store.add_attachment(conn, other, "b.png", PNG + b"other")
    cmd = build(conn, data)
    (settings,) = [arg.split("=", 1)[1] for arg in cmd if arg.startswith("--settings=")]
    deny = json.loads(settings)["permissions"]["deny"]
    root = "/" + str((home / "vt").resolve())
    assert f"Read({root}/vibetrack.db*)" in deny and f"Read({root}/secret*)" in deny
    assert f"Read({root}/logs/**)" in deny
    # The data folder is not editable except `worktrees/`, where runs work: a
    # deny rule for the whole folder would lock the agent out of its checkout.
    paths.worktrees_dir()
    deny = json.loads([a.split("=", 1)[1] for a in build(conn, data) if a.startswith("--settings=")][0])["permissions"]["deny"]
    assert f"Edit({root}/**)" not in deny
    assert not any("worktrees" in rule for rule in deny)
    for guarded in ("vibetrack.db*", "secret*", "*.log.*", "logs/**", "attachments/**"):
        assert f"Edit({root}/{guarded})" in deny
    mine = store.add_attachment(conn, data["task"], "mine.txt", b"my notes")
    cmd = build(conn, data)
    (settings,) = [arg.split("=", 1)[1] for arg in cmd if arg.startswith("--settings=")]
    deny = json.loads(settings)["permissions"]["deny"]
    (theirs,) = attachments.rows(conn, other)
    assert f"Read({root}/attachments/{theirs['stored']})" in deny  # another task's file, by name
    own = store.get_attachment(conn, mine)["stored"]
    assert not any(own in rule for rule in deny)  # its own files stay readable
    assert f"Bash(*127.0.0.1:{PORT}*)" in deny and f"Bash(*localhost:{PORT}*)" in deny
    assert "Bash(git push:*)" in deny  # only VibeTrack pushes, after its check of the owner's data
    assert "ScheduleWakeup" in deny and "CronCreate" in deny  # nothing wakes an unattended run up
    # `security` hands out every database password VibeTrack kept: a run gets its own in its environment only
    assert "Bash(*find-generic-password*)" in deny and "Bash(*dev.vibetrack.database*)" in deny
    assert any(rule.startswith("Read(//") and rule.endswith("/Library/Keychains/**)") for rule in deny)


def test_user_values_cannot_become_flags(conn, data):
    for bad in ("-x", "--dangerously-skip-permissions", "", " -p"):
        if bad.strip():
            with pytest.raises(store.Invalid):
                store.update_task(conn, data["task"], model=bad)
            with pytest.raises(store.Invalid):
                store.create_agent(conn, "A" + str(len(bad)), model=bad)
    for good in ("sonnet", "claude-opus-4-1", "opus[1m]", "4o"):
        store.update_task(conn, data["task"], model=good)
    cmd = build(conn, data, model="haiku", allowed_tools="-weird Bash(git *)")
    assert "--model=haiku" in cmd and "--allowed-tools=-weird Bash(git *)" in cmd and "--add-dir=/extra" in cmd
    assert "--model" not in cmd and "--allowed-tools" not in cmd and "--add-dir" not in cmd
    agent = store.create_agent(conn, "Fast", effort="low")
    cmd = build(conn, data, agent_id=agent)
    assert "--effort=low" in cmd


# ------------------------------------------------------------ copy command (L1)


def test_a_prompt_never_becomes_a_claude_flag(client, conn, data):
    conn.execute("UPDATE tasks SET prompt = ? WHERE id = ?", ("--dangerously-skip-permissions", data["task"]))
    page = client.get(f"/tasks/{data['task']}").text
    assert "claude -- --dangerously-skip-permissions" in page.replace("&#39;", "")
    assert "claude --dangerously-skip-permissions" not in page.replace("&#39;", "")
    assert f"claude -- &#39;Take VibeTrack task SITE-{data['task']}" in page


# ------------------------------------------------------------ slow pages (M3)


ADVERSARIAL = ["**x " * 50000, "[a" * 100000, "[a](http://x" * 20000, "http://a" + ")" * 200000,
               "http://a" + ";" * 200000, "*x " * 70000, "`a " * 70000, "- " * 100000 + "x",
               "a|b\n" + "|-" * 19000, "a|b\n---" + " " * 30000 + "x", "|" * 30000 + "\n|---|---|",
               "a|b\n|-|-|\n" + "|x" * 19000]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=range(len(ADVERSARIAL)))
def test_markdown_is_fast_on_adversarial_input(text):
    start = time.perf_counter()
    markdown.render(text)
    assert time.perf_counter() - start < 0.5
    # the formatted path too, just below the plain-text limit
    start = time.perf_counter()
    markdown.render(text[: markdown.PLAIN_LIMIT - 10])
    assert time.perf_counter() - start < 0.5


def test_long_text_is_shown_plain_and_escaped():
    html = str(markdown.render("<b>**x**</b> " * 5000))
    assert html.startswith("<pre><code>") and "<strong>" not in html and "&lt;b&gt;" in html
    assert "<strong>x</strong>" in str(markdown.render("**x**"))


def test_huge_log_events_are_clipped_and_the_run_page_is_fast(client, conn, data):
    text = "**x " * 50000
    (event,) = runlog.parse_line(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))
    assert len(event["text"]) < runlog.TEXT_LIMIT + 100 and "(cut" in event["text"]
    (raw,) = runlog.parse_line("y" * 100000)
    assert len(raw["text"]) < runlog.TEXT_LIMIT + 100
    run_id = store.run_now(conn, data["task"])
    log = paths.logs_dir() / f"run-{run_id}.jsonl"
    log.write_text("\n".join(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": text}]}}) for _ in range(5)) + "\n")
    conn.execute("UPDATE runs SET status = 'ok', started_at = 1, finished_at = 2, log_path = ? WHERE id = ?",
                 (str(log), run_id))
    start = time.perf_counter()
    assert client.get(f"/runs/{run_id}").status_code == 200
    assert time.perf_counter() - start < 3


# --------------------------------------------------- interactive sessions (L5)


SESSION = "0b0e6f0e-1111-4222-8333-444455556666"
TERMINAL = "7a7a7a7a-2222-4333-8444-555566667777"


def test_a_session_taken_through_mcp_is_never_resumed(conn, data, home, monkeypatch):
    from vibetrack import mcp_server

    task = data["task"]
    run_id = store.run_now(conn, task)
    conn.execute("UPDATE runs SET status = 'ok', session_id = ?, started_at = 1, finished_at = 2 WHERE id = ?",
                 (SESSION, run_id))
    conn.execute("UPDATE tasks SET status = 'review', claimed_session = ?, claimed_at = 1 WHERE id = ?",
                 (SESSION, task))
    row = store.get_task(conn, task)
    assert store.last_session(conn, row) == SESSION  # a VibeTrack run: may be continued

    mcp_server.start_task(conn, f"SITE-{task}", TERMINAL)
    mcp_server.complete_task(conn, f"SITE-{task}", "Fixed the footer in the terminal.", TERMINAL)
    row = store.get_task(conn, task)
    assert store.last_session(conn, row) is None and store.resumable_session(conn, row) is None
    assert store.run_now(conn, task) is not None
    queued = conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC", (task,)).fetchone()
    assert queued["resume_session"] is None

    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(home / "argv.json"))
    assert runner.execute(queued["id"], threading.Event(), runner.Registry()) == "ok"
    done = conn.execute("SELECT * FROM runs WHERE id = ?", (queued["id"],)).fetchone()
    assert done["session_id"] not in (TERMINAL, SESSION)
    assert "An interactive Claude Code session worked on this task" in done["summary"]
    assert "Fixed the footer in the terminal." in done["summary"]
    assert "--resume" not in json.loads((home / "argv.json").read_text())
    # an MCP session that never ran: its id is no run's session
    assert store.last_session(conn, store.get_task(conn, task)) == done["session_id"]


def test_a_comment_session_starting_with_a_dash_is_dropped(conn, data):
    comment = store.add_comment(conn, data["task"], "hi", agents.default(conn)["actor_id"], "-rf")
    assert conn.execute("SELECT session_id FROM comments WHERE id = ?", (comment,)).fetchone()[0] is None


# ------------------------------------------------------ repositories (L6)


def test_too_broad_folders_are_not_repositories(conn, home, monkeypatch):
    fake_user = home / "user"
    (fake_user / "code" / "app").mkdir(parents=True)
    monkeypatch.setattr(paths, "user_home", lambda: fake_user)
    for folder in ("/", str(fake_user), str(home), str(home / "vt"), str(home / "vt" / "logs")):
        Path(folder).mkdir(exist_ok=True)
        with pytest.raises(store.Invalid) as refused:
            plain_project(conn, "X", "XX", [folder])
        assert "add the project's own folder" in str(refused.value), folder
    project = plain_project(conn, "App", "APP", [str(fake_user / "code" / "app")])
    with pytest.raises(store.Invalid):
        store.add_repo(conn, project, str(fake_user))


def test_a_folder_without_git_gets_a_warning(client, conn, data):
    page = client.get("/projects").text
    assert "not a git repository" in page
    (data["repo"] / ".git").mkdir()
    assert "not a git repository" not in client.get("/projects").text
    assert "Not a git repository" not in client.get(f"/projects/{data['project']}/edit").text


def test_forms_of_a_page_left_open_work_after_a_restart(home, conn):
    """The daemon restarts (an update, `vibetrack restart`): the token in a
    page that was open stays valid, so its buttons do not fail with 403."""
    first, second = create_app(), create_app()  # two processes of the same installation
    assert first.state.token == second.state.token == session.form_token()
    assert session.secret() not in first.state.token and len(first.state.token) == 64
