"""Pasted ssh commands and connection strings, env files, and the Check of the Connections page."""

import socket

import pytest
from conftest import logged_in

from vibetrack import conncheck, connstrings, db, keychain, runner, servers, store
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
    found = connstrings.parse_ssh("ssh -p 2201 -L 8200:127.0.0.1:8200 deploy@203.0.113.10")
    assert (found["address"], found["port"], found["tunnels"]) == ("deploy@203.0.113.10", 2201, ["8200:127.0.0.1:8200"])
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
                     "user": "shop_ro", "password": "s@cret", "scheme": "", "options": {"sslmode": "disable"}}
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
    servers.save(conn, "", "Production", ["read", "db"], "", [project], address="deploy@203.0.113.10", port="2201",
                 tunnels="8200:127.0.0.1:8200")
    saved = servers.listing(conn)[0]
    assert saved["name"] == "203.0.113.10" and saved["tunnels"] == ["8200:127.0.0.1:8200"]
    text = servers.trust_text(project)
    assert "ssh -p 2201 deploy@203.0.113.10 -N -L 8200:127.0.0.1:8200" in text and "127.0.0.1:8200" in text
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


def fake_psql(monkeypatch, returncode=2, stderr="psql: error: password authentication failed for topsecret"):
    """psql that answers as told; the commands and environments it got are returned."""
    seen = []

    class Done:
        pass
    Done.returncode, Done.stderr = returncode, stderr
    monkeypatch.setattr(conncheck, "client", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw["env"])) or Done())
    return seen


def test_a_database_from_env_by_default_and_its_check(conn, shop, monkeypatch):
    project, folder = shop
    servers.save_database(conn, "shop-db", kind="postgres", projects=[project],
                          dsn="postgresql+asyncpg://ro@127.0.0.1:5432/shop")
    item = servers.load()["databases"]["shop-db"]
    assert item["source"] == "env" and item["env"] == "DATABASE_URL" and (item["host"], item["port"]) == ("127.0.0.1", 5432)
    assert not item["keychain"]
    text = servers.trust_text(project)
    assert "variable `DATABASE_URL`" in text and "at `127.0.0.1:5432`" in text
    # the check takes the password from the project's .env, gives it to psql by the environment, never shows it
    (folder / ".env").write_text("DATABASE_URL=postgresql+asyncpg://ro:topsecret@127.0.0.1:5432/shop\n")
    seen = fake_psql(monkeypatch)
    found = servers.check_database(conn, "shop-db")
    assert not found["ok"] and "topsecret" not in found["error"] and "***" in found["error"]
    assert found["target"] == "ro@127.0.0.1:5432/shop"
    cmd, env = seen[0]
    assert "topsecret" not in " ".join(cmd) and env["PGPASSWORD"] == "topsecret" and env["PGPORT"] == "5432"
    assert servers.databases(conn)[0]["check"]["ok"] is False


def test_a_typed_password_is_kept_in_the_keychain_and_given_to_runs(conn, shop, monkeypatch):
    project, folder = shop
    servers.save_database(conn, "prod", kind="postgres", projects=[project],
                          dsn="postgresql://reader:to%40psecret@203.0.113.10:5432/shop")
    item = servers.load()["databases"]["prod"]
    assert item["keychain"] and keychain.get("prod") == "to@psecret"
    assert "psecret" not in servers.path().read_text()
    text = servers.trust_text(project)
    assert "`VIBETRACK_DB_PROD_PASSWORD`" in text and "`VIBETRACK_DB_PROD_URL`" in text and "psecret" not in text
    assert 'PGPASSWORD="$VIBETRACK_DB_PROD_PASSWORD" psql' in text  # by the environment, not in the process list
    assert 'psql "$VIBETRACK_DB_PROD_URL"' not in text
    env = runner.agent_env(project)
    assert env["VIBETRACK_DB_PROD_PASSWORD"] == "to@psecret"
    assert env["VIBETRACK_DB_PROD_URL"] == "postgresql://reader:to%40psecret@203.0.113.10:5432/shop"
    assert "VIBETRACK_DB_PROD_URL" not in runner.agent_env(None)
    # the project's .env points to a local copy: the check goes where the database was saved, with the kept password
    (folder / ".env").write_text("DATABASE_URL=postgresql://postgres:local@localhost:5432/shop\n")
    seen = fake_psql(monkeypatch, 0, "")
    found = servers.check_database(conn, "prod")
    assert found["ok"] and found["target"] == "reader@203.0.113.10:5432/shop"
    assert seen[0][1]["PGHOST"] == "203.0.113.10" and seen[0][1]["PGPASSWORD"] == "to@psecret"
    # saved again without a password, it keeps the one it has; a new one replaces it
    servers.save_database(conn, "prod", kind="postgres", projects=[project], host="203.0.113.10", port="5432",
                          database="shop", user="reader")
    assert servers.load()["databases"]["prod"]["keychain"] and keychain.get("prod") == "to@psecret"
    servers.save_database(conn, "prod", kind="postgres", projects=[project], host="203.0.113.10", port="5432",
                          database="shop", user="reader", password="new")
    assert keychain.get("prod") == "new"
    # a password the Keychain lost is said so, not checked against something else
    keychain.forget("prod")
    assert "not in the Keychain" in servers.check_database(conn, "prod")["error"]
    assert "VIBETRACK_DB_PROD_URL" not in runner.agent_env(project)
    servers.save_database(conn, "prod", kind="postgres", projects=[project], host="203.0.113.10", password="x")
    servers.remove_database("prod")
    assert keychain.get("prod") is None


def test_env_names_only_its_own_variable_and_never_another_host(conn, shop, monkeypatch):
    """A real case: the saved database was a production one, the check
    read `POSTGRES_DSN` of another project's .env (localhost) and said OK."""
    project, folder = shop
    servers.save_database(conn, "shop", kind="postgres", projects=[project], source="env",
                          host="203.0.113.10", port="5432", database="shop_backend", user="shop")
    (folder / ".env").write_text("POSTGRES_DSN=postgresql://postgres:local@localhost:5432/sponsorship\n")
    seen = fake_psql(monkeypatch, 0, "")
    found = servers.check_database(conn, "shop")
    assert not found["ok"] and "no DATABASE_URL" in found["error"] and "Keychain" in found["error"] and seen == []
    (folder / ".env").write_text("DATABASE_URL=postgresql://postgres:local@localhost:5432/shop_backend\n")
    found = servers.check_database(conn, "shop")
    assert not found["ok"] and "for host localhost, not 203.0.113.10" in found["error"] and seen == []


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
        "_token": token, "command": "ssh -p 2201 deploy@203.0.113.10"})
    assert "Not reached: Permission denied" in answer.text and servers.listing(conn) == []
    assert 'data-probe-state="bad"' in answer.text and "Connection failed" in answer.text
    sent = client.post("/servers", follow_redirects=False, data={
        "_token": token, "command": "ssh -p 2201 -L 8200:127.0.0.1:8200 deploy@203.0.113.10", "note": "Prod",
        "may": ["read"], "projects": [str(project)]})
    assert sent.status_code == 303
    saved = servers.listing(conn)[0]
    assert (saved["name"], saved["reach"], saved["tunnels"]) == ("203.0.113.10", "ssh -p 2201 deploy@203.0.113.10",
                                                                 ["8200:127.0.0.1:8200"])
    page = client.get("/connections?show=servers").text
    assert 'value="servers" checked' in page and "-L 8200:127.0.0.1:8200" in page and 'class="conn-sticker">Shop' in page


def test_the_form_keeps_a_typed_password_and_never_shows_it(conn, shop, monkeypatch):
    project, _ = shop
    app = create_app(7878)
    client = logged_in(app, BASE)
    token = app.state.token
    tried = []
    monkeypatch.setattr(conncheck, "database", lambda item, f, s, password=None: tried.append(password) or
                        {"ok": True, "error": None, "note": None, "target": "ro@db:5432/shop"})
    answer = client.post("/databases/try", headers={"HX-Request": "true"}, data={
        "_token": token, "kind": "postgres", "source": "env", "host": "db", "port": "5432", "database": "shop",
        "user": "ro", "password": "typed-secret", "projects": [str(project)]})
    assert tried == ["typed-secret"] and "<code>ro@db:5432/shop</code>" in answer.text and "typed-secret" not in answer.text
    saved = client.post("/databases", follow_redirects=False, data={
        "_token": token, "name": "shop-prod", "kind": "postgres", "source": "env", "host": "db", "port": "5432",
        "database": "shop", "user": "ro", "password": "typed-secret", "projects": [str(project)]})
    assert saved.status_code == 303 and keychain.get("shop-prod") == "typed-secret"
    assert tried[-1] == "typed-secret"  # the check after saving used the kept password
    page = client.get("/connections?show=databases").text
    assert "typed-secret" not in page and "in the Keychain of this Mac" in page and "VIBETRACK_DB_SHOP_PROD_URL" in page
    form = client.get("/connections/new?database=shop-prod").text
    assert "A password is kept already" in form and "typed-secret" not in form
    base = {"_token": token, "name": "shop-prod", "kind": "postgres", "source": "env", "port": "5432",
            "database": "shop", "user": "ro", "projects": [str(project)]}
    client.post("/databases/try", headers={"HX-Request": "true"}, data={**base, "host": "db"})
    assert tried[-1] == "typed-secret"  # the form of the saved database checks with the kept password
    client.post("/databases/try", headers={"HX-Request": "true"}, data={**base, "host": "elsewhere.example"})
    assert tried[-1] is None  # never sent to a host typed in since


def test_a_check_saved_before_targets_were_kept_still_shows(conn, shop, monkeypatch):
    project, _ = shop
    app = create_app(7878)
    client = logged_in(app, BASE)
    monkeypatch.setattr(conncheck, "database", lambda item, f, s, password=None:
                        {"ok": True, "error": None, "note": None})  # as the checks of older versions were kept
    saved = client.post("/databases", follow_redirects=False, data={
        "_token": app.state.token, "name": "shop-old", "kind": "postgres", "source": "env", "host": "db",
        "port": "5432", "database": "shop", "user": "ro", "projects": [str(project)]})
    assert saved.status_code == 303
    page = client.get("/connections?show=databases")
    assert page.status_code == 200 and "Logs in" in page.text


# ------------------------------------------------- what the review found


def test_ssh_options_after_the_host_count():
    found = connstrings.parse_ssh("ssh root@203.0.113.7 -p 2222 -i ~/.ssh/k -L 8200:[::1]:8200")
    assert (found["address"], found["port"], found["key"]) == ("root@203.0.113.7", 2222, "k")
    assert found["tunnels"] == ["8200:[::1]:8200"]
    assert connstrings.parse_ssh("ssh box ls -p 9")["port"] is None  # the remote command's own option


@pytest.mark.parametrize("tunnel, parts", [
    ("8200:127.0.0.1:8200", (8200, "127.0.0.1", 8200)),
    ("8200:[::1]:8201", (8200, "[::1]", 8201)),
    ("127.0.0.1:8200:db:5432", (8200, "db", 5432)),
    ("[::1]:8200:[fe80::1]:5432", (8200, "[fe80::1]", 5432)),
])
def test_a_tunnel_with_an_ipv6_end_is_taken_apart(tunnel, parts):
    assert connstrings.FORWARD_RE.fullmatch(tunnel)
    assert servers.tunnel_parts(tunnel) == parts


def test_names_keep_their_case_in_what_agents_are_told(conn, shop):
    servers.save_database(conn, "prod", dsn="postgresql://AppUser:pw@db.example/ShopProd", projects=[shop[0]])
    text = servers.trust_text(shop[0])
    assert "`ShopProd`" in text and "`AppUser`" in text


def test_two_databases_may_not_share_a_variable(conn, shop):
    servers.save_database(conn, "shop-prod", dsn="postgresql://a:one@one.example/x", projects=[shop[0]])
    with pytest.raises(store.Invalid, match="too close to the database shop-prod"):
        servers.save_database(conn, "shop.prod", dsn="postgresql://b:two@two.example/x", projects=[shop[0]])
    assert servers.run_env(shop[0])["VIBETRACK_DB_SHOP_PROD_PASSWORD"] == "one"


@pytest.mark.parametrize("dsn, url", [
    ("mongodb+srv://u:p@c.example/shop?authSource=admin&appName=x", "mongodb+srv://u:p@c.example/shop?authSource=admin"),
    ("mongodb://u:p@h.example:27017/shop", "mongodb://u:p@h.example:27017/shop"),
    ("rediss://u:p@h.example:6380/0", "rediss://u:p@h.example:6380/0"),
    ("postgresql+asyncpg://u:p@h.example/shop?sslmode=require&password=zzz",
     "postgresql://u:p@h.example/shop?sslmode=require"),
])
def test_a_run_gets_a_connection_string_that_still_connects(conn, shop, dsn, url):
    servers.save_database(conn, "prod", dsn=dsn, projects=[shop[0]])
    assert servers.run_env(shop[0])["VIBETRACK_DB_PROD_URL"] == url
    # saved again from the form, which shows neither the scheme nor the options
    kept = servers.load()["databases"]["prod"]
    servers.save_database(conn, "prod", projects=[shop[0]], note="again", source="here",
                          **{k: kept[k] for k in ("kind", "host", "port", "database", "user")})
    assert servers.run_env(shop[0])["VIBETRACK_DB_PROD_URL"] == url
    assert "zzz" not in servers.path().read_text()


def test_another_kind_of_database_gets_its_password_and_no_made_up_address(conn, shop):
    servers.save_database(conn, "odd", kind="other", host="h.example", user="u", password="pw", projects=[shop[0]])
    assert servers.run_env(shop[0]) == {"VIBETRACK_DB_ODD_PASSWORD": "pw"}
    assert "VIBETRACK_DB_ODD_URL" not in servers.trust_text(shop[0])


def test_a_port_said_twice_and_an_unescaped_password_are_refused(conn, shop):
    with pytest.raises(store.Invalid, match="keep one"):
        servers.save_database(conn, "a", kind="postgres", host="db:6000", port="5433", projects=[shop[0]], source="here")
    for text in ("postgresql://u:12#x@db/shop", "postgresql://u:1/x@db/shop", "postgresql://u:1?x@db/shop"):
        with pytest.raises(store.Invalid, match="%23"):
            connstrings.parse_dsn(text)


def test_an_env_value_in_quotes_with_a_comment_after_it(tmp_path):
    env = tmp_path / ".env"
    env.write_text('DATABASE_URL="postgresql://u:p#1@h/d"  # main\nOTHER=\'x\'\nPLAIN=abc # no\n')
    found = connstrings.read_env([env], ["DATABASE_URL", "OTHER", "PLAIN"])
    assert found == {"DATABASE_URL": "postgresql://u:p#1@h/d", "OTHER": "x", "PLAIN": "abc"}


def fake_security(tmp_path, monkeypatch, body, timeout=20):
    tool = tmp_path / "bin" / "security"
    tool.parent.mkdir(exist_ok=True)
    tool.write_text("#!/bin/sh\n" + body)
    tool.chmod(0o755)
    monkeypatch.delenv("VIBETRACK_KEYCHAIN_FILE")
    monkeypatch.setattr(keychain, "_security", lambda: str(tool))
    monkeypatch.setattr(keychain, "TIMEOUT", timeout)


def test_a_keychain_that_does_not_answer_is_a_message_and_keeps_the_link(conn, shop, tmp_path, monkeypatch):
    servers.save_database(conn, "prod", dsn="postgresql://u:p@h.example/d", projects=[shop[0]])
    fake_security(tmp_path, monkeypatch, "exec sleep 5\n", timeout=0.5)
    with pytest.raises(store.Invalid, match="did not answer"):
        keychain.save("prod", "new")
    servers.save_database(conn, "prod", kind="postgres", host="h.example", projects=[shop[0]], source="here")
    assert servers.load()["databases"]["prod"]["keychain"] is True


def test_a_password_the_keychain_no_longer_has_is_unlinked(tmp_path, monkeypatch):
    fake_security(tmp_path, monkeypatch, "exit 44\n")
    assert keychain.missing("prod")
    fake_security_locked = tmp_path / "bin" / "security"
    fake_security_locked.write_text("#!/bin/sh\nexit 36\n")
    assert not keychain.missing("prod")


def test_a_copy_with_its_own_folder_has_its_own_passwords(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / ".vibetrack"))
    live = keychain.service()
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "dev"))
    assert live == keychain.SERVICE and keychain.service() != live
    assert keychain.service().startswith(keychain.SERVICE)  # the rule that denies it to agents still matches
