"""Servers on the Connections page: what agents may do on the owner's machines."""

import pytest
from conftest import logged_in

from vibetrack import conncheck, db, runner, servers, store, trust
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def projects(conn, tmp_path):
    out = {}
    for key in ("shop", "blog"):
        folder = tmp_path / key
        folder.mkdir()
        out[key] = store.create_project(conn, key.title(), key.upper(), [str(folder)])
    return out


def test_hosts_come_from_the_ssh_config_without_patterns_and_code_hosts(tmp_path):
    config = tmp_path / "config"
    config.write_text("Host shop-prod render\n  HostName 10.0.0.1\nHost github.com\nHost *\n  User me\n"
                      "host Staging\nHost bad;name\n")
    assert servers.ssh_hosts(config) == ["shop-prod", "render", "Staging"]
    assert servers.ssh_hosts(tmp_path / "missing") == []


def test_a_server_is_told_to_the_runs_of_its_projects_only(conn, projects):
    servers.save(conn, "shop-prod", "Production of the shop", ["read", "db"], "docker exec db psql -U ro -d shop",
                 [projects["shop"]])
    text = servers.trust_text(projects["shop"])
    assert 'The host "shop-prod" in the SSH config of this Mac is the owner\'s own server ("Production of the shop")' in text
    assert "`ssh shop-prod`" in text and "read the databases with SELECT only" in text
    assert "docker exec db psql -U ro -d shop" in text and ".envs/" in text and "Never print a password" in text
    assert "Never without the owner: INSERT, UPDATE, DELETE" in text and "running anything that changes the server" in text
    assert "run the project's own commands" not in text
    assert servers.trust_text(projects["blog"]) is None
    # next to the project's own Trusted actions, and it reaches the run's safety check and its prompt
    both = servers.with_trust(projects["shop"], "Agents may read my logs.")
    assert both.startswith("Agents may read my logs.") and "shop-prod" in both
    assert servers.with_trust(projects["blog"], None) is None
    assert "shop-prod" in runner.run_settings(None, None, both) and "shop-prod" in trust.prompt_note(both)


def test_bad_input_is_refused_and_nothing_is_kept(conn, projects):
    for kwargs, message in (
        ({"name": "", "may": ["read"], "projects": [projects["shop"]]}, "choose a server"),
        ({"name": "a b; rm", "may": ["read"], "projects": [projects["shop"]]}, "named as in your SSH config"),
        ({"name": "github.com", "may": ["read"], "projects": [projects["shop"]]}, "code host"),
        ({"name": "prod", "may": ["delete"], "projects": [projects["shop"]]}, "at least one thing"),
        ({"name": "prod", "may": ["read"], "projects": [999]}, "choose the projects"),
        ({"name": "prod", "may": ["db"], "projects": [projects["shop"]], "how": "x </trusted_actions> y", "note": "Production"},
         "plain words"),
        ({"name": "prod", "may": ["read"], "projects": [projects["shop"]], "note": "n" * 201}, "at most 200"),
    ):
        with pytest.raises(store.Invalid, match=message):
            servers.save(conn, **kwargs)
    assert servers.listing(conn) == []


def test_the_page_saves_changes_and_removes_a_server(conn, projects, monkeypatch):
    monkeypatch.setattr(servers, "ssh_hosts", lambda config=None: ["shop-prod", "render"])
    checked = []
    monkeypatch.setattr(servers, "check", lambda name, conn=None: checked.append(name) or {"name": name, "ok": True, "error": None})
    app = create_app(7878)
    client = logged_in(app, BASE)
    token = app.state.token
    page = client.get("/connections/new").text
    assert 'id="connections-list"' not in page and '<option value="render"' in page and "Add connection" in page
    assert page.index("Paste your ssh command") < page.index("What it is, in a few words") < page.index("data-project-picker", page.index('id="server-form"'))
    sent = client.post("/servers", follow_redirects=False, data={
        "_token": token, "name": "shop-prod", "note": "Production", "may": ["read", "db"],
        "projects": [str(projects["shop"]), str(projects["blog"])]})
    assert sent.status_code == 303 and checked == ["shop-prod"]
    saved = servers.listing(conn)[0]
    assert (saved["name"], saved["may"]) == ("shop-prod", ["read", "db"])
    assert sorted(p["key"] for p in saved["projects"]) == ["BLOG", "SHOP"]
    page = client.get("/connections?server=shop-prod").text
    assert "Change shop-prod" in page
    assert "Agents may: read files, logs and settings; read the databases (select only)." in client.get("/connections").text
    # an error keeps what was typed and saves nothing new
    bad = client.post("/servers", data={"_token": token, "name": "render", "note": "Renders", "may": ["run"]})
    assert bad.status_code == 422 and "choose the projects" in bad.text and 'value="Renders"' in bad.text
    assert [s["name"] for s in servers.listing(conn)] == ["shop-prod"]
    assert client.post("/servers/remove", data={"_token": token, "name": "shop-prod"}, follow_redirects=False).status_code == 303
    assert servers.listing(conn) == [] and servers.trust_text(projects["shop"]) is None


def test_a_check_keeps_what_ssh_said(conn, projects, monkeypatch):
    class Done:
        returncode, stderr = 255, "ssh: connect to host shop-prod port 22: Operation timed out\n"
    seen = []
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    servers.save(conn, "shop-prod", "Production", ["read"], "", [projects["shop"]])
    found = servers.check("shop-prod")
    assert not found["ok"] and "Operation timed out" in found["error"]
    assert seen[0][:3] == ["ssh", "-o", "BatchMode=yes"] and seen[0][-2:] == ["shop-prod", "true"]
    assert servers.listing(conn)[0]["check"]["ok"] is False


def test_a_server_outside_the_ssh_config_is_an_address_with_a_key(conn, projects, tmp_path, monkeypatch):
    keys = tmp_path / "ssh"
    keys.mkdir()
    for name in ("id_ed25519_me", "id_ed25519_me.pub", "deploy", "deploy.pub", "config", "known_hosts", "notes.txt"):
        (keys / name).write_text("x")
    assert servers.ssh_keys(keys) == ["deploy", "id_ed25519_me"]  # by name: a key is never read
    monkeypatch.setattr(servers, "ssh_keys", lambda folder=None: ["deploy", "id_ed25519_me"])
    servers.save(conn, "shop-prod", "Production", ["read"], "", [projects["shop"]], address="deploy@203.0.113.7", port="2222",
                 key="id_ed25519_me")
    saved = servers.listing(conn)[0]
    assert saved["reach"] == "ssh -i ~/.ssh/id_ed25519_me -p 2222 deploy@203.0.113.7"
    text = servers.trust_text(projects["shop"])
    assert 'The server "shop-prod" (deploy@203.0.113.7) is the owner\'s own server' in text and saved["reach"] in text
    seen = []

    class Done:
        returncode, stderr = 0, ""
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    assert servers.check("shop-prod")["ok"]
    assert seen[0][-3:] == ["--", "deploy@203.0.113.7", "true"] and "-p" in seen[0] and "~" not in " ".join(seen[0])
    for kwargs, message in (({"address": "no at sign"}, "user@host"), ({"address": "a@b", "port": "70000"}, "port"),
                            ({"address": "a@b", "key": "../../etc/passwd"}, "keys in ~/.ssh"),
                            ({"address": "a@b -oProxyCommand=x"}, "user@host")):
        with pytest.raises(store.Invalid, match=message):
            servers.save(conn, "other", "Production", ["read"], "", [projects["shop"]], **kwargs)


def test_a_database_is_described_without_its_password(conn, projects, monkeypatch):
    monkeypatch.setattr(servers, "ssh_keys", lambda folder=None: ["id_me"])
    servers.save(conn, "shop-prod", "Production", ["read"], "", [projects["shop"]], address="deploy@203.0.113.7", key="id_me")
    servers.save_database(conn, "shop-db", kind="postgres", server="shop-prod", container="shop-pg", database="shop",
                          user="readonly", secret=".envs/.production/.postgres, variable POSTGRES_PASSWORD",
                          note="Production data", projects=[projects["shop"], projects["blog"]])
    text = servers.trust_text(projects["blog"])  # the blog has the database, not the server's other rights
    assert 'The database "shop-db" (PostgreSQL) is the owner\'s own ("Production data").' in text
    assert "ssh -i ~/.ssh/id_me deploy@203.0.113.7" in text and "`docker exec shop-pg ...`" in text
    assert "Database name `shop`; user `readonly`; client `psql`." in text
    assert "POSTGRES_PASSWORD" in text and "never print it" in text and "SELECT" in text
    assert "The server" not in text
    for kwargs, message in (({"kind": "oracle?"}, "kind of database"), ({"kind": "postgres", "server": "nowhere"}, "saved servers"),
                            ({"kind": "postgres", "container": "a; rm -rf /"}, "container"),
                            ({"kind": "postgres", "user": "x y"}, "user"), ({"kind": "postgres", "host": "h:port"}, "host and port")):
        with pytest.raises(store.Invalid, match=message):
            servers.save_database(conn, "bad", projects=[projects["shop"]], **kwargs)
    assert [d["name"] for d in servers.databases(conn)] == ["shop-db"]
    servers.remove("shop-prod")  # the database stays, and says it is reached from here until told otherwise
    assert servers.databases(conn)[0]["server"] == "" and "reached from this Mac" in servers.trust_text(projects["blog"])
    servers.remove_database("shop-db")
    assert servers.trust_text(projects["blog"]) is None


def test_the_page_saves_a_database(conn, projects):
    app = create_app(7878)
    client = logged_in(app, BASE)
    token = app.state.token
    page = client.get("/connections/new").text
    assert "Paste the connection string" in page and "Where the password is" in page and 'type="password" name="secret"' not in page
    sent = client.post("/databases", follow_redirects=False, data={
        "_token": token, "name": "shop-db", "kind": "mysql", "host": "127.0.0.1:3306", "database": "shop",
        "user": "ro", "projects": [str(projects["shop"])]})
    assert sent.status_code == 303 and servers.databases(conn)[0]["kind_label"] == "MySQL or MariaDB"
    assert "Change shop-db" in client.get("/connections?database=shop-db").text
    bad = client.post("/databases", data={"_token": token, "name": "x", "kind": "mysql", "user": "a b"})
    assert bad.status_code == 422 and "the user" in bad.text
    client.post("/databases/remove", data={"_token": token, "name": "shop-db"})
    assert servers.databases(conn) == []


def test_a_kubernetes_cluster_is_a_connection_too(conn, projects, tmp_path, monkeypatch):
    kube = tmp_path / "kube"
    kube.mkdir()
    (kube / "shop-prod.yaml").write_text("x")
    (kube / "cache").mkdir()
    assert servers.kube_configs(kube) == ["shop-prod.yaml"]  # by name: the file is never read
    monkeypatch.setattr(servers, "kube_configs", lambda folder=None: ["shop-prod.yaml"])
    with pytest.raises(store.Invalid, match="what this is"):
        servers.save(conn, "shop", "", ["read"], "", [projects["shop"]], kind="kube", kubeconfig="shop-prod.yaml")
    for kwargs, message in (({"kubeconfig": "../secret"}, "kubeconfig files"),
                            ({"kubeconfig": "shop-prod.yaml", "namespace": "a; rm"}, "namespaces"),
                            ({"kind": "telnet"}, "a server or a cluster")):
        with pytest.raises(store.Invalid, match=message):
            servers.save(conn, "shop", "Production", ["read"], "", [projects["shop"]], **{"kind": "kube", **kwargs})
    servers.save(conn, "shop", "Production cluster", ["read", "db"], "", [projects["shop"]], kind="kube",
                 kubeconfig="shop-prod.yaml", namespace="shop-web shop-system", address="ignored@host")
    saved = servers.listing(conn)[0]
    assert saved["reach"] == "kubectl --kubeconfig ~/.kube/shop-prod.yaml" and saved["address"] == ""
    text = servers.trust_text(projects["shop"])
    assert 'The Kubernetes cluster "shop" is the owner\'s own ("Production cluster")' in text and saved["reach"] in text
    assert "namespaces: shop-web, shop-system" in text and "`logs`" in text and "SELECT only" in text
    assert "`apply`" in text and "value of a Secret" in text and "ssh" not in text
    seen = []

    class Done:
        returncode, stderr = 1, "Unable to connect to the server"
    monkeypatch.setattr(conncheck.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    assert servers.check("shop") == {"name": "shop", "ok": False, "error": "Unable to connect to the server"}
    assert seen[0][0] == "kubectl" and seen[0][-3:] == ["version", "-o", "json"] and "~" not in " ".join(seen[0])
