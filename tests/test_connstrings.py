"""Pasted ssh commands and connection strings, env files, and the Check of the Connections page."""

import socket

import pytest
from conftest import logged_in

from vibetrack import conncheck, connstrings, db, servers, store
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def shop(conn, tmp_path):
    folder = tmp_path / "shop"
    folder.mkdir()
    return store.create_project(conn, "Shop", "SHOP", [str(folder)]), folder


def test_an_ssh_command_is_taken_apart():
    found = connstrings.parse_ssh("ssh -p 63010 -L 8200:127.0.0.1:8200 scooby@81.4.165.98")
    assert (found["address"], found["port"], found["tunnels"]) == ("scooby@81.4.165.98", 63010, ["8200:127.0.0.1:8200"])
    found = connstrings.parse_ssh("ssh -N -i ~/.ssh/id_deploy -o Port=2222 -l deploy -J jump db.example.com uptime")
    assert (found["address"], found["port"], found["key"]) == ("deploy@db.example.com", 2222, "id_deploy")
    assert found["ignored"] == ["-J jump"]
    found = connstrings.parse_ssh("ssh -p2200 -L127.0.0.1:5433:db:5432 ssh://me@host.example:2022")
    assert (found["address"], found["port"], found["tunnels"]) == ("me@host.example", 2022, ["127.0.0.1:5433:db:5432"])
    assert connstrings.parse_ssh("-i /tmp/key host")["key"] == ""  # only keys in ~/.ssh are named
    for bad, message in (("ssh -p", "needs a value"), ("ssh -p 99999 h", "port"), ("ssh -N", "no host"),
                         ("ssh 'a b", "quote"), ("ssh -L nope h", "tunnel"), ("ssh a;b@host", "user")):
        with pytest.raises(store.Invalid, match=message):
            connstrings.parse_ssh(bad)


def test_a_connection_string_is_taken_apart_and_its_password_kept_apart():
    found = connstrings.parse_dsn("postgresql+asyncpg://shop_ro:s%40cret@127.0.0.1:8200/shop?ssl=disable")
    assert found == {"kind": "postgres", "driver": "asyncpg", "host": "127.0.0.1", "port": 8200, "database": "shop",
                     "user": "shop_ro", "password": "s@cret"}
    assert connstrings.parse_dsn("mysql+pymysql://root@db/app")["kind"] == "mysql"
    assert connstrings.parse_dsn("redis://cache:6379/2")["database"] == "2"
    assert connstrings.parse_dsn("mongodb+srv://u@cluster0.example.net/app")["kind"] == "mongo"
    for bad in ("just text", "oracle://x@y/z", "postgres://a b@host/db"):
        with pytest.raises(store.Invalid):
            connstrings.parse_dsn(bad)


def test_env_files_give_only_the_variables_asked_for(tmp_path):
    (tmp_path / ".env").write_text("export DATABASE_URL='postgres://u:p@h:1/d'\nOTHER=x\nSSH_HOST=h1 # a note\n")
    nested = tmp_path / ".envs" / ".production"
    nested.mkdir(parents=True)
    (nested / ".postgres").write_text("POSTGRES_PASSWORD=\"pw\"\nSSH_HOST=h2\n")
    files = connstrings.env_files([tmp_path])
    assert connstrings.read_env(files, ["DATABASE_URL", "SSH_HOST", "POSTGRES_PASSWORD"]) == {
        "DATABASE_URL": "postgres://u:p@h:1/d", "SSH_HOST": "h1", "POSTGRES_PASSWORD": "pw"}
    assert connstrings.secret_hint(".envs/.production/.postgres, variable POSTGRES_PASSWORD") == (
        ".envs/.production/.postgres", "POSTGRES_PASSWORD")


def test_a_server_from_a_pasted_command_or_from_env(conn, shop, monkeypatch):
    project, folder = shop
    servers.save(conn, "", "Production", ["read", "db"], "", [project], address="scooby@81.4.165.98", port="63010",
                 tunnels="8200:127.0.0.1:8200")
    saved = servers.listing(conn)[0]
    assert saved["name"] == "81.4.165.98" and saved["tunnels"] == ["8200:127.0.0.1:8200"]
    text = servers.trust_text(project)
    assert "ssh -p 63010 scooby@81.4.165.98 -N -L 8200:127.0.0.1:8200" in text and "127.0.0.1:8200" in text
    servers.save(conn, "shop-env", "Staging", ["read"], "", [project], source="env", address="ignored@host")
    item = servers.load()["servers"]["shop-env"]
    assert (item["address"], item["env"]) == ("", servers.SSH_ENV_DEFAULT)
    assert "variables `SSH_HOST`, `SSH_USER`" in servers.trust_text(project)
    with pytest.raises(store.Invalid, match="variables"):
        servers.save(conn, "x", "S", ["read"], "", [project], source="env", env="SSH HOST; rm")
    # its check reads the project's .env, and refuses what is not a plain host
    seen = []

    class Done:
        returncode, stderr = 0, ""
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    assert servers.check("shop-env", conn) == {"name": "shop-env", "ok": False,
                                               "error": "no .env in the folders of the chosen projects"}
    (folder / ".env").write_text("SSH_HOST=10.0.0.5\nSSH_USER=deploy\nSSH_PORT=2201\n")
    assert servers.check("shop-env", conn)["ok"]
    assert seen[-1][-5:] == ["-p", "2201", "--", "deploy@10.0.0.5", "true"]
    (folder / ".env").write_text("SSH_HOST=-oProxyCommand=evil\n")
    assert not servers.check("shop-env", conn)["ok"]


def test_a_database_from_env_by_default_and_its_check(conn, shop, monkeypatch):
    project, folder = shop
    servers.save_database(conn, "shop-db", kind="postgres", projects=[project],
                          dsn="postgresql+asyncpg://ro:topsecret@127.0.0.1:5432/shop")
    item = servers.load()["databases"]["shop-db"]
    assert item["source"] == "env" and item["env"] == "DATABASE_URL" and (item["host"], item["port"]) == ("127.0.0.1", 5432)
    assert "topsecret" not in servers.path().read_text()
    text = servers.trust_text(project)
    assert "variable `DATABASE_URL`" in text and "at `127.0.0.1:5432`" in text
    # the check takes the password from the project's .env, gives it to psql by the environment, never shows it
    (folder / ".env").write_text("DATABASE_URL=postgresql+asyncpg://ro:topsecret@127.0.0.1:5432/shop\n")
    seen = []

    class Done:
        returncode, stderr = 2, "psql: error: password authentication failed for topsecret"
    monkeypatch.setattr(conncheck, "client", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw["env"])) or Done())
    found = servers.check_database(conn, "shop-db")
    assert not found["ok"] and "topsecret" not in found["error"] and "***" in found["error"]
    cmd, env = seen[0]
    assert "topsecret" not in " ".join(cmd) and env["PGPASSWORD"] == "topsecret" and env["PGPORT"] == "5432"
    assert servers.databases(conn)[0]["check"]["ok"] is False


def test_a_database_without_a_client_is_checked_by_its_port(conn, shop, monkeypatch):
    project, _ = shop
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        servers.save_database(conn, "cache", kind="redis", source="here", host="127.0.0.1", port=str(port),
                              projects=[project])
        found = servers.check_database(conn, "cache")
    assert found["ok"] and found["note"] == "the port answers"


def test_the_page_parses_checks_without_saving_and_never_echoes_a_password(conn, shop, monkeypatch):
    project, _ = shop
    app = create_app(7878)
    client = logged_in(app, BASE)
    token = app.state.token
    parsed = client.post("/connections/parse", data={"_token": token, "what": "dsn",
                                                     "text": "postgresql://ro:topsecret@db:5432/shop"}).json()
    assert parsed["ok"] and parsed["has_password"] and "topsecret" not in str(parsed)
    parsed = client.post("/connections/parse", data={"_token": token, "what": "ssh", "text": "ssh -p 1 nope@"}).json()
    assert not parsed["ok"]
    page = client.get("/connections/new").text
    assert page.count('data-probe-state="idle"') == 2
    assert page.count('aria-label="Connection check"') == 2
    tried = []
    monkeypatch.setattr(conncheck, "database", lambda item, f, s, password=None: tried.append(password) or
                        {"ok": True, "error": None, "note": None})
    answer = client.post("/databases/try", headers={"HX-Request": "true"}, data={
        "_token": token, "kind": "postgres", "source": "here", "dsn": "postgresql://ro:topsecret@db:5432/shop"})
    assert "Reached" in answer.text and tried == ["topsecret"] and servers.databases(conn) == []
    assert 'data-probe-state="ok"' in answer.text and "Connection available" in answer.text
    assert "topsecret" not in answer.text
    # a save that fails shows the fields of the pasted string again, not the string
    bad = client.post("/databases", data={"_token": token, "kind": "postgres", "source": "here",
                                          "dsn": "postgresql://ro:topsecret@db:5432/shop", "user": "a b"})
    assert bad.status_code == 422 and "topsecret" not in bad.text and 'value="db"' in bad.text
    monkeypatch.setattr(conncheck, "server", lambda name, item, f=(): {"ok": False, "error": "Permission denied"})
    answer = client.post("/servers/try", headers={"HX-Request": "true"}, data={
        "_token": token, "command": "ssh -p 63010 scooby@81.4.165.98"})
    assert "Not reached: Permission denied" in answer.text and servers.listing(conn) == []
    assert 'data-probe-state="bad"' in answer.text and "Connection failed" in answer.text
    sent = client.post("/servers", follow_redirects=False, data={
        "_token": token, "command": "ssh -p 63010 -L 8200:127.0.0.1:8200 scooby@81.4.165.98", "note": "Prod",
        "may": ["read"], "projects": [str(project)]})
    assert sent.status_code == 303
    saved = servers.listing(conn)[0]
    assert (saved["name"], saved["reach"], saved["tunnels"]) == ("81.4.165.98", "ssh -p 63010 scooby@81.4.165.98",
                                                                 ["8200:127.0.0.1:8200"])
    page = client.get("/connections?show=servers").text
    assert 'value="servers" checked' in page and "-L 8200:127.0.0.1:8200" in page and 'class="conn-sticker">Shop' in page
