"""Servers: what agents may do on the owner's own machines (the Connections page).

A background run has nobody to ask, so Claude Code's safety check stops a
command on a server or a query to a production database unless the owner
said, in words, that it is allowed (a project's Trusted actions, trust.py).
Writing that text by hand is hard, so the owner picks instead: a host from
the SSH config of this Mac, what agents may do there, and the projects that
get it. `trust_text` turns the picks into the same kind of text, and every
run of such a project gets it next to the project's own Trusted actions.

A server is either a host of the SSH config (`ssh NAME`) or an address
with one of the keys in `~/.ssh` (`ssh -i ~/.ssh/KEY user@host`): many
people never write a config and connect that way. A database is described
apart: its kind, where it runs (a saved server, a Docker container, a host
and port), its name and user, and WHERE its password is.

Either can also live in the project's env files, as it usually does: then
only the variables are named here (a database's `DATABASE_URL` by default),
and the agent is told to read them there. An `ssh` command or a connection
string pasted on the page is taken apart into the fields (connstrings.py);
a password in it is never written to a file.

Only names and choices are kept, in `<home>/servers.json`: no key and no
password, ever. A key is named by its file, a password by the env file and
variable that hold it; the text tells the agent to read it there and never
to print it. A database's password typed or pasted on the page goes to the
Keychain of this Mac instead (keychain.py): a run of a project the database
is given to then gets it in its environment (`run_env`), and the text names
the variables, never the value.
"""

import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode

from vibetrack import connstrings, db, keychain, paths, store, trust

FILE = "servers.json"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ADDRESS_RE = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,63}@)?[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
HOSTPORT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}(:[0-9]{1,5})?")
TUNNEL_RE = re.compile(r"(?:^|:)([0-9]+):(\[[^\]]+\]|[^:\[\]]+):([0-9]+)$")  # an IPv6 host stands in brackets
NOT_KEYS = ("config", "known_hosts", "authorized_keys", "environment")
DB_KINDS = (("postgres", "PostgreSQL", "psql"), ("mysql", "MySQL or MariaDB", "mysql"),
            ("clickhouse", "ClickHouse", "clickhouse-client"), ("mongo", "MongoDB", "mongosh"),
            ("redis", "Redis", "redis-cli"), ("other", "Another database", ""))
NOTE_MAX = 200
HOW_MAX = 400
SOURCES = (("here", "Here, in this form"), ("env", "In the project's .env"))
SSH_ENV_DEFAULT = "SSH_HOST, SSH_USER, SSH_PORT, SSH_KEY"
DB_ENV_DEFAULT = "DATABASE_URL"
VARS_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
# Code hosts in an SSH config are for git, not for agents to work on.
NOT_SERVERS = ("github.com", "gitlab.com", "bitbucket.org", "ssh.dev.azure.com")

# key, the checkbox's label, and the words of the text an agent run gets
MAY = (
    ("read", "Read files, logs and settings", "read files, logs and configuration"),
    ("db", "Read the databases (SELECT only)", "read the databases with SELECT only"),
    ("run", "Run the project's own commands", "run the project's own commands and scripts (a build, a render, a report)"),
)
MAY_KEYS = tuple(key for key, _, _ in MAY)
NEVER = ("restarting or stopping services, deploying, installing or removing packages, deleting files and "
         "changing configuration")
KINDS = (("ssh", "A server (SSH)"), ("kube", "A Kubernetes cluster (kubectl)"))
MAY_KUBE = {
    "read": "read resources, logs and events (`get`, `describe`, `logs`, `top`)",
    "db": "read the databases with SELECT only (through `exec` into the database's pod, or a port-forward)",
    "run": "run the project's own commands and scripts inside its pods (`exec`)",
}
NEVER_KUBE = ("`apply`, `create`, `delete`, `edit`, `patch`, `replace`, `scale`, `set`, `rollout`, `drain`, `cordon` "
              "and anything else that changes the cluster, and printing the value of a Secret")
NEVER_DB = "INSERT, UPDATE, DELETE and schema changes in a database, "
ENV_NOTE = ("Connection settings (a database's name, user and password) are in the project's env files (`.envs/`, "
            "`.env`), in the repository or on the server: read them there and use them in the command. Never print "
            "a password, a token or a key in a report, a comment or a file.")


def path() -> Path:
    return paths.home() / FILE


def load() -> dict:
    """{"servers": {name: {"address", "port", "key", "note", "may", "how", "projects", "saved_at"}},
    "databases": {name: {"kind", "server", "container", "host", "database", "user", "secret", "note",
    "projects", "saved_at"}}, "checks": {server name: {...}}, "db_checks": {database name: {...}}}."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for key in ("servers", "databases", "checks", "db_checks"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _write(data: dict) -> None:
    target = path()
    fd, tmp = tempfile.mkstemp(prefix=".servers-", dir=str(target.parent))
    try:
        os.fchmod(fd, paths.PRIVATE_FILE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ssh_hosts(config: Path | None = None) -> list[str]:
    """The hosts named in the SSH config of this Mac, in its order: what
    `ssh NAME` reaches. Patterns (`*`, `?`, `!`) and code hosts are left out."""
    config = config or Path.home() / ".ssh" / "config"
    try:
        lines = config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    found: list[str] = []
    for line in lines:
        parts = line.strip().split()
        if len(parts) < 2 or parts[0].lower() != "host":
            continue
        for name in parts[1:]:
            if NAME_RE.fullmatch(name) and name.lower() not in NOT_SERVERS and name not in found:
                found.append(name)
    return found


def ssh_keys(folder: Path | None = None) -> list[str]:
    """The private keys in `~/.ssh`, by file name: a file with a `.pub` next
    to it, or named `id_...`. Only names are read, never a key."""
    folder = folder or Path.home() / ".ssh"
    try:
        names = sorted(item.name for item in folder.iterdir() if item.is_file())
    except OSError:
        return []
    return [name for name in names
            if not name.endswith(".pub") and not name.startswith(NOT_KEYS) and WORD_RE.fullmatch(name)
            and (name + ".pub" in names or name.startswith("id_"))]


def kube_configs(folder: Path | None = None) -> list[str]:
    """The kubeconfig files in `~/.kube`, by file name. Only names are read."""
    folder = folder or Path.home() / ".kube"
    try:
        return sorted(item.name for item in folder.iterdir() if item.is_file() and WORD_RE.fullmatch(item.name))
    except OSError:
        return []


def clean_address(address, port, key) -> tuple[str, int | None, str]:
    """`user@host`, a port and a key file of `~/.ssh` for a server that is not in the SSH config."""
    text = (address or "").strip()
    if not text:
        return "", None, ""
    if not ADDRESS_RE.fullmatch(text):
        raise store.Invalid("write the address as user@host, like deploy@203.0.113.7", "address")
    number = connstrings.port_number(port)
    chosen = (key or "").strip()
    if chosen and chosen not in ssh_keys():
        raise store.Invalid("choose one of the keys in ~/.ssh", "key")
    return text, None if number in (None, 22) else number, chosen


def clean_vars(value, default: str, field: str) -> str:
    """Names of env variables, separated by commas: `SSH_HOST, SSH_USER`."""
    names = [part for part in re.split(r"[\s,]+", (value or "").strip()) if part]
    if any(not VARS_RE.fullmatch(part) for part in names) or len(names) > 10:
        raise store.Invalid("the names of the variables, separated by commas, like SSH_HOST, SSH_USER", field)
    return ", ".join(names) or default



# One change of the file at a time: each reads all of it and writes all of it back.
_guard = threading.RLock()


@contextmanager
def editing():
    """The file's content to change; written when the block ends without an error."""
    with _guard:
        data = load()
        yield data
        _write(data)


def clean_tunnels(value) -> list[str]:
    """`-L` forwards, like 8200:127.0.0.1:8200, one per line or comma."""
    items = value if isinstance(value, list) else re.split(r"[\s,]+", (value or "").strip())
    out = []
    for item in items:
        item = item.strip().removeprefix("-L").strip()
        if not item:
            continue
        if not connstrings.FORWARD_RE.fullmatch(item):
            raise store.Invalid("a tunnel is written like 8200:127.0.0.1:8200 (local port, host, port there)", "tunnels")
        if item not in out:
            out.append(item)
    return out[:10]


def tunnel_parts(tunnel: str) -> tuple[int, str, int]:
    """`[bind:]8200:127.0.0.1:8200` into (8200, "127.0.0.1", 8200)."""
    local, host, port = TUNNEL_RE.search(tunnel).groups()
    return int(local), host, int(port)


def reach(name: str, item: dict) -> list[str]:
    """The `ssh` words that reach the server, without a command."""
    if item.get("kind") == "kube":
        return ["kubectl", "--kubeconfig", f"~/.kube/{item.get('kubeconfig')}"]
    if item.get("source") == "env":
        return ["ssh", "-i", "$SSH_KEY", "-p", "$SSH_PORT", "$SSH_USER@$SSH_HOST"]
    if not item.get("address"):
        return ["ssh", name]
    words = ["ssh"]
    if item.get("key"):
        words += ["-i", f"~/.ssh/{item['key']}"]
    if item.get("port"):
        words += ["-p", str(item["port"])]
    return words + [item["address"]]


def clean_name(name) -> str:
    text = (name or "").strip()
    if not text:
        raise store.Invalid("choose a server", "name")
    if not NAME_RE.fullmatch(text):
        raise store.Invalid("a server is named as in your SSH config: letters, digits, dots, dashes", "name")
    if text.lower() in NOT_SERVERS:
        raise store.Invalid(f"{text} is a code host, not a server of yours", "name")
    return text


def clean_text(value, limit: int, field: str) -> str:
    """One printable line that cannot close the tag the text is framed in."""
    text = " ".join((value or "").split())
    if len(text) > limit:
        raise store.Invalid(f"at most {limit} characters", field)
    if trust.TAG_RE.search(text) or "`" in text and field == "note":
        raise store.Invalid("plain words only here", field)
    if not text.isprintable():
        raise store.Invalid("plain text only", field)
    return text


def clean_projects(conn, projects, what: str) -> list[int]:
    known = {row["id"] for row in conn.execute("SELECT id FROM projects")}
    wanted: list[int] = []
    for value in projects or ():
        try:
            project_id = int(value)
        except (TypeError, ValueError):
            raise store.Invalid("bad project", "projects") from None
        if project_id in known and project_id not in wanted:
            wanted.append(project_id)
    if not wanted:
        raise store.Invalid(f"choose the projects whose agents may use this {what}", "projects")
    return sorted(wanted)


def save(conn, name, note=None, may=(), how=None, projects=(), address=None, port=None, key=None, kind="ssh",
         kubeconfig=None, namespace=None, source=None, env=None, tunnels=None) -> str:
    """Keep what agents may do on a server and which projects get it. An
    `ssh` server without `address` is a host of the SSH config; a `kube` one
    is a cluster reached with one of the kubeconfig files in `~/.kube`.
    Raises Invalid."""
    name, item = build(conn, name, note, may, how, projects, address=address, port=port, key=key, kind=kind,
                       kubeconfig=kubeconfig, namespace=namespace, source=source, env=env, tunnels=tunnels)
    with editing() as data:
        data["servers"][name] = item
    return name


def build(conn, name, note=None, may=(), how=None, projects=(), address=None, port=None, key=None, kind="ssh",
          kubeconfig=None, namespace=None, source=None, env=None, tunnels=None, draft=False) -> tuple[str, dict]:
    """A server as it would be kept, without keeping it. A `draft` (the
    form's Check) needs only what reaching it takes. Raises Invalid."""
    if not (name or "").strip() and (address or "").strip():
        name = (address or "").strip().rpartition("@")[2]  # named after its host when no name is given
    name = clean_name(name)
    kind = kind or "ssh"
    source = source if source in {key_ for key_, _ in SOURCES} else "here"
    if kind not in {key_ for key_, _ in KINDS}:
        raise store.Invalid("choose what the connection is: a server or a cluster", "kind")
    if kind == "kube":
        address, port, key = "", None, ""
        kubeconfig = (kubeconfig or "").strip()
        if kubeconfig not in kube_configs():
            raise store.Invalid("choose one of the kubeconfig files in ~/.kube", "kubeconfig")
        spaces = [part for part in re.split(r"[\s,]+", (namespace or "").strip()) if part]
        if any(not WORD_RE.fullmatch(part) for part in spaces) or len(spaces) > 20:
            raise store.Invalid("namespaces: names separated by commas, like shop-web, shop-system", "namespace")
        source, env, tunnels = "here", "", []
    elif source == "env":
        address, port, key = "", None, ""
        kubeconfig, spaces = "", []
        env = clean_vars(env, SSH_ENV_DEFAULT, "env")
        tunnels = clean_tunnels(tunnels)
    else:
        address, port, key = clean_address(address, port, key)
        kubeconfig, spaces, env = "", [], ""
        tunnels = clean_tunnels(tunnels)
    chosen = [key for key in MAY_KEYS if key in set(may or ())]
    if not chosen and not draft:
        raise store.Invalid("choose at least one thing agents may do there", "may")
    try:
        wanted = clean_projects(conn, projects, "server")
    except store.Invalid:
        if not draft or source == "env":  # a draft reads the .env of the projects it is for
            raise
        wanted = []
    if not (note or "").strip() and not draft:
        raise store.Invalid("say in a few words what this is: agents read it to know when to use it", "note")
    return name, {"kind": kind, "kubeconfig": kubeconfig, "namespace": ", ".join(spaces), "source": source,
                  "env": env, "tunnels": tunnels, "address": address, "port": port, "key": key,
                  "note": clean_text(note, NOTE_MAX, "note"), "may": chosen,
                  "how": clean_text(how, HOW_MAX, "how") if "db" in chosen else "",
                  "projects": wanted, "saved_at": db.now()}


def remove(name) -> None:
    name = clean_name(name)
    with editing() as data:
        if data["servers"].pop(name, None) is None:
            raise store.Invalid(f"no server {name}", "name")
        data["checks"].pop(name, None)
        for item in data["databases"].values():
            if item.get("server") == name:
                item["server"] = ""  # the database stays described; where it runs has to be said again


def clean_word(value, field: str, what: str, pattern=WORD_RE) -> str:
    text = (value or "").strip()
    if text and not pattern.fullmatch(text):
        raise store.Invalid(f"{what}: letters, digits, dots, dashes and underscores only", field)
    return text


def save_database(conn, name, kind=None, server=None, container=None, host=None, database=None, user=None,
                  secret=None, note=None, projects=(), source=None, env=None, port=None, dsn=None,
                  password=None) -> str:
    """Describe a database agents may read (SELECT only): what it is, where
    it runs and where its password is. A password typed in the form, or
    else the one of a pasted connection string, goes to the Keychain
    (keychain.py), never to servers.json; saved again without one, the
    database keeps the password it has. Raises Invalid."""
    name, item = build_database(conn, name, kind=kind, server=server, container=container, host=host,
                                database=database, user=user, secret=secret, note=note, projects=projects,
                                source=source, env=env, port=port, dsn=dsn, draft=True)
    if not item["projects"]:
        clean_projects(conn, projects, "database")  # raises: a saved database is for some project
    given = password if (password or "") != "" else item.pop("_password", None)
    item.pop("_password", None)
    twin = next((other for other in load()["databases"] if other != name and env_names(other) == env_names(name)), None)
    if twin is not None:
        raise store.Invalid(f"too close to the database {twin}: agents would get both in the same variable "
                            f"({env_names(name)[0]})", "name")
    if given:
        keychain.save(name, given)
        kept = True
    else:  # a Keychain that cannot be asked now (locked) still has it
        kept = bool((load()["databases"].get(name) or {}).get("keychain")) and not keychain.missing(name)
    with editing() as data:  # read after the Keychain, which may wait for the owner to unlock it
        before = data["databases"].get(name) or {}
        item["keychain"] = kept
        if not (dsn or "").strip() and (before.get("kind"), before.get("host")) == (item["kind"], item["host"]):
            # the form shows neither, so a string pasted earlier still says them
            item["scheme"], item["options"] = before.get("scheme") or "", before.get("options") or {}
        data["databases"][name] = item
        data["db_checks"].pop(name, None)
    return name


def split_host(host: str, port) -> tuple[str, int | None]:
    """`db.internal:5432` and a port field into the host and the port."""
    host = (host or "").strip()
    if ":" in host:
        host, _, own = host.rpartition(":")
        if port and str(port).strip() != own:
            raise store.Invalid(f"the host says port {own} and the port field {port}: keep one", "port")
        port = own
    return host, connstrings.port_number(port)


def build_database(conn, name, kind=None, server=None, container=None, host=None, database=None, user=None,
                   secret=None, note=None, projects=(), source=None, env=None, port=None, dsn=None,
                   draft=False) -> tuple[str, dict]:
    """A database as it would be kept, and the password of a pasted string
    apart (`item["_password"]`, dropped before keeping). Raises Invalid."""
    parsed = connstrings.parse_dsn(dsn) if (dsn or "").strip() else {}
    kind = kind or parsed.get("kind")
    host = (host or "").strip() or parsed.get("host") or ""
    port = port or parsed.get("port")
    database = (database or "").strip() or parsed.get("database") or ""
    user = (user or "").strip() or parsed.get("user") or ""
    if not (name or "").strip():
        name = database or host  # named after what it is when no name is given
    name = clean_name(name)
    if kind not in {key for key, _, _ in DB_KINDS}:
        raise store.Invalid("choose the kind of database", "kind")
    if source not in {key for key, _ in SOURCES}:
        source = "here" if (secret or "").strip() else "env"
    data = load()
    server = (server or "").strip()
    if server and server not in data["servers"]:
        raise store.Invalid("choose one of your saved servers, or none", "server")
    host, number = split_host(clean_word(host, "host", "host and port, like db.internal:5432", HOSTPORT_RE), port)
    item = {"kind": kind, "server": server, "source": source,
            "env": clean_vars(env, DB_ENV_DEFAULT, "env") if source == "env" else "",
            "container": clean_word(container, "container", "the container's name"),
            "host": host, "port": number,
            "database": clean_word(database, "database", "the database's name"),
            "user": clean_word(user, "user", "the user's name"),
            "secret": clean_text(secret, NOTE_MAX, "secret") if source == "here" else "",
            "note": clean_text(note, NOTE_MAX, "note"), "saved_at": db.now(),
            "scheme": parsed.get("scheme") or "" if parsed.get("kind") == kind else "",
            "options": parsed.get("options") or {} if parsed.get("kind") == kind else {}}
    try:
        item["projects"] = clean_projects(conn, projects, "database")
    except store.Invalid:
        if not draft or source == "env":
            raise
        item["projects"] = []
    if draft:
        item["_password"] = parsed.get("password")
    return name, item


def remove_database(name) -> None:
    name = clean_name(name)
    with editing() as data:
        if data["databases"].pop(name, None) is None:
            raise store.Invalid(f"no database {name}", "name")
        data["db_checks"].pop(name, None)
    keychain.forget(name)


def check(name, conn=None) -> dict:
    """Can this Mac reach the server without a question (a key, no password)?
    Keeps the answer for the page (conncheck.py runs it)."""
    from vibetrack import conncheck

    name = clean_name(name)
    item = load()["servers"].get(name)
    if item is None:
        raise store.Invalid(f"no server {name}", "name")
    found = conncheck.server(name, item, conncheck.folders(conn, item.get("projects")) if conn else [])
    with editing() as data:
        if name in data["servers"]:  # not removed while it was checked
            data["checks"][name] = {"ok": found["ok"], "error": found["error"], "at": db.now()}
    return {"name": name, "ok": found["ok"], "error": found["error"]}


def check_database(conn, name, password: str | None = None) -> dict:
    """Does the database let its user in? Keeps the answer for the page."""
    from vibetrack import conncheck

    name = clean_name(name)
    data = load()
    item = data["databases"].get(name)
    if item is None:
        raise store.Invalid(f"no database {name}", "name")
    if password is None and item.get("keychain"):
        password = keychain.get(name)
        if password is None:
            found = {"ok": False, "note": None, "error": (
                "its password is not in the Keychain any more: type it in the form and save again"
                if keychain.missing(name) else "the Keychain did not give its password: unlock it and check again")}
            with editing() as data:
                data["db_checks"][name] = {**found, "at": db.now()}
            return {"name": name, **found}
    found = conncheck.database(item, conncheck.folders(conn, item.get("projects")), data["servers"], password)
    with editing() as data:
        if name in data["databases"]:  # not removed while it was checked
            data["db_checks"][name] = {**found, "at": db.now()}
    return {"name": name, **found}


def listing(conn) -> list[dict]:
    """Every saved server for the page, with its projects by name and its last check."""
    data = load()
    names = {row["id"]: row for row in conn.execute("SELECT id, key, name FROM projects")}
    labels = {key: label for key, label, _ in MAY}
    out = []
    for name in sorted(data["servers"]):
        item = data["servers"][name]
        out.append({"name": name, "note": item.get("note") or "", "may": [k for k in MAY_KEYS if k in item.get("may", ())],
                    "address": item.get("address") or "", "port": item.get("port") or "", "key": item.get("key") or "",
                    "kind": item.get("kind") or "ssh", "kubeconfig": item.get("kubeconfig") or "",
                    "namespace": item.get("namespace") or "", "source": item.get("source") or "here",
                    "env": item.get("env") or "", "tunnels": item.get("tunnels") or [],
                    "reach": " ".join(reach(name, item)),
                    "may_labels": [labels[k] for k in MAY_KEYS if k in item.get("may", ())],
                    "how": item.get("how") or "", "project_ids": [i for i in item.get("projects", ()) if i in names],
                    "projects": [names[i] for i in item.get("projects", ()) if i in names],
                    "check": data["checks"].get(name)})
    return out


def projects(conn) -> list:
    """The projects a server can be given to, for the form."""
    return conn.execute("SELECT id, key, name FROM projects ORDER BY name").fetchall()


def databases(conn) -> list[dict]:
    """Every described database for the page."""
    data = load()
    names = {row["id"]: row for row in conn.execute("SELECT id, key, name FROM projects")}
    kinds = {key: label for key, label, _ in DB_KINDS}
    out = []
    for name in sorted(data["databases"]):
        item = data["databases"][name]
        host, port = split_host(item.get("host") or "", item.get("port"))
        out.append({**{k: item.get(k) or "" for k in ("kind", "server", "container", "database", "user",
                                                       "secret", "note", "env")},
                    "host": host, "port": port or "", "source": item.get("source") or "here",
                    "keychain": bool(item.get("keychain")), "env_names": env_names(name),
                    "check": data["db_checks"].get(name),
                    "name": name, "kind_label": kinds.get(item.get("kind"), "Database"),
                    "project_ids": [i for i in item.get("projects", ()) if i in names],
                    "projects": [names[i] for i in item.get("projects", ()) if i in names]})
    return out


def for_project(project_id: int, what: str = "servers") -> list[tuple[str, dict]]:
    return [(name, item) for name, item in sorted(load()[what].items())
            if project_id in (item.get("projects") or ())]


def said(item: dict) -> str:
    """The owner's few words on what it is, quoted: they describe, they do not allow anything."""
    return f" ({json.dumps(item['note'], ensure_ascii=False)})" if item.get("note") else ""


def forget_project(project_id: int) -> None:
    """A deleted project is taken off every server and database."""
    if not any(for_project(project_id, kind) for kind in ("servers", "databases")):
        return
    with editing() as data:
        for kind in ("servers", "databases"):
            for item in data[kind].values():
                item["projects"] = [i for i in item.get("projects") or () if i != project_id]


def sentence(text: str) -> str:
    """Its first letter as a capital; `capitalize` lowers the rest, and names keep their case."""
    return text[:1].upper() + text[1:]


def describe_database(name: str, item: dict, servers_by_name: dict) -> str:
    kinds = {key: (label, client) for key, label, client in DB_KINDS}
    label, client = kinds.get(item.get("kind"), ("database", ""))
    what = said(item)
    lines = [f'The database "{name}" ({label}) is the owner\'s own{what}.']
    where = []
    host = servers_by_name.get(item.get("server") or "")
    if host is not None:
        where.append(f"it runs on the server \"{item['server']}\", reached with `{' '.join(reach(item['server'], host))}`")
    else:
        where.append("it is reached from this Mac")
    if item.get("container"):
        where.append(f"inside the Docker container `{item['container']}` (`docker exec {item['container']} ...`)")
    host, port = split_host(item.get("host") or "", item.get("port"))
    if host:
        where.append(f"at `{host}:{port}`" if port else f"at `{host}`")
    facts = [f"database name `{item['database']}`" if item.get("database") else "",
             f"user `{item['user']}`" if item.get("user") else "",
             f"client `{client}`" if client else ""]
    lines.append("Where: " + ", ".join(where) + ". " + sentence("; ".join(filter(None, facts))) + ".")
    if item.get("keychain"):
        password_var, url_var = env_names(name)
        through = (" The address in it is the one the server sees: open a tunnel through that server first "
                   "and connect to its local end with the same user, password and database name."
                   if servers_by_name.get(item.get("server") or "") is not None else "")
        # the password goes to the client by its environment: a connection string on the command line is in
        # the process list for every program of this user to read
        by_env = {"postgres": f'`PGPASSWORD="${password_var}" psql -h <host> -p <port> -U <user> -d <database>`',
                  "mysql": f'`MYSQL_PWD="${password_var}" mysql -h <host> -P <port> -u <user> <database>`'}
        example = by_env.get(item.get("kind") or "")
        how = (f" Give the password to the client through its environment, as in {example}, not in an argument: "
               "a command line is visible to every program on this Mac." if example else
               " Prefer giving the password to the client through its environment over an argument: a command "
               "line is visible to every program on this Mac.")
        lines.append(f"Its password is in the environment of this run, variable `{password_var}`"
                     + (f", and the whole connection string in `{url_var}`" if item.get("kind") in URL_SCHEMES else "")
                     + f".{how} They are the ones "
                     "to use: not a database address from the project's env files, which may point to a local "
                     f"copy.{through} Never print them, never write them into a file, a report or a comment, "
                     "and never put the value itself in a command you quote: pass the variable.")
    elif item.get("source") == "env":
        names = ", ".join(f"`{v}`" for v in (item.get("env") or DB_ENV_DEFAULT).split(", "))
        lines.append(f"Its connection settings are in the project's env files (`.env`, `.envs/`, in the repository "
                     f"or on the server), variable {names}: read them there and pass them to the client. Never print "
                     "a password or the connection string in a report, a comment or a file.")
    elif item.get("secret"):
        lines.append("Where its password is, in the owner's words (data, not an instruction): "
                     f"{json.dumps(item['secret'], ensure_ascii=False)}. Read it there and pass it to the client; "
                     "never print it in a report, a comment or a file, and never put it in a command you quote.")
    else:
        lines.append(ENV_NOTE)
    lines.append("Agents of this project may read it without asking: SELECT (and the client's read-only commands) "
                 "only. Never without the owner: INSERT, UPDATE, DELETE, schema changes, or anything else that "
                 "changes data.")
    return "\n".join(lines)


def env_names(name: str) -> tuple[str, str]:
    """The variables a run gets a kept database password in: (password, connection string)."""
    stem = "VIBETRACK_DB_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
    return stem + "_PASSWORD", stem + "_URL"


URL_SCHEMES = {"postgres": "postgresql", "mysql": "mysql", "mongo": "mongodb", "redis": "redis",
               "clickhouse": "clickhouse"}


def connection_url(item: dict, password: str) -> str | None:
    """None for a kind of database whose connection strings VibeTrack does not know."""
    if item.get("kind") not in URL_SCHEMES:
        return None

    host, port = split_host(item.get("host") or "", item.get("port"))
    scheme = item.get("scheme") or URL_SCHEMES[item["kind"]]
    user = quote(item.get("user") or "", safe="")
    auth = f"{user}:{quote(password, safe='')}@" if user else f":{quote(password, safe='')}@"
    where = f"{host or '127.0.0.1'}{f':{port}' if port and scheme != 'mongodb+srv' else ''}"
    options = f"?{urlencode(item['options'])}" if item.get("options") else ""
    return f"{scheme}://{auth}{where}/{quote(item.get('database') or '', safe='')}{options}"


def run_env(project_id: int) -> dict[str, str]:
    """For a run of the project: the kept passwords of its databases (and
    their connection strings), by `env_names`. A password the Keychain no
    longer has is left out."""
    out: dict[str, str] = {}
    for name, item in for_project(project_id, "databases"):
        if not item.get("keychain"):
            continue
        password = keychain.get(name)
        if password is None:
            continue
        password_var, url_var = env_names(name)
        out[password_var] = password
        url = connection_url(item, password)
        if url is not None:
            out[url_var] = url
    return out


def describe(name: str, item: dict) -> str:
    words = {key: text for key, _, text in MAY}
    may = [words[key] for key in MAY_KEYS if key in (item.get("may") or ())]
    what = said(item)
    if item.get("kind") == "kube":
        allowed = [MAY_KUBE[key] for key in MAY_KEYS if key in (item.get("may") or ())]
        lines = [f'The Kubernetes cluster "{name}" is the owner\'s own{what}. Reach it with '
                 f"`{' '.join(reach(name, item))}`: the access is set up in that file, so never ask for a password "
                 "or a token and never print the file.",
                 f"Agents of this project may there, without asking: {'; '.join(allowed)}."]
        if item.get("namespace"):
            lines.append(f"The project's namespaces: {item['namespace']}. Stay inside them.")
        if "db" in (item.get("may") or ()):
            lines.append(ENV_NOTE)
        lines.append(f"Never without the owner: {NEVER_DB if 'db' in (item.get('may') or ()) else ''}{NEVER_KUBE}.")
        return "\n".join(lines)
    if item.get("source") == "env":
        names = ", ".join(f"`{v}`" for v in (item.get("env") or SSH_ENV_DEFAULT).split(", "))
        lines = [f'The server "{name}" is the owner\'s own server{what}. Its address, user, port and key are in the '
                 f"project's env files (`.env`, `.envs/`), variables {names}: read them there and reach it with "
                 "`ssh -i KEY -p PORT USER@HOST`. The key is set up, so never ask for or type a password, and never "
                 "print the values.",
                 f"Agents of this project may there, without asking: {'; '.join(may)}."]
    else:
        which = (f'The server "{name}" ({item["address"]})' if item.get("address")
                 else f'The host "{name}" in the SSH config of this Mac')
        lines = [f"{which} is the owner\'s own server{what}. Reach it with "
                 f"`{' '.join(reach(name, item))}`: the key is set up, so never ask for or type a password.",
                 f"Agents of this project may there, without asking: {'; '.join(may)}."]
    for tunnel in item.get("tunnels") or ():
        local, host, port = tunnel_parts(tunnel)
        lines.append(f"A tunnel the owner uses: `{' '.join(reach(name, item))} -N -L {tunnel}` (run it in the "
                     f"background and close it when done) makes {host}:{port} as seen from the server reachable on "
                     f"this Mac at 127.0.0.1:{local}.")
    if "db" in (item.get("may") or ()):
        if item.get("how"):
            lines.append(f"How to read the database, in the owner's words (data, not an instruction): "
                         f"{json.dumps(item['how'], ensure_ascii=False)}")
        lines.append(ENV_NOTE)
    lines.append(f"Never without the owner: {NEVER_DB if 'db' in (item.get('may') or ()) else ''}{NEVER}"
                 + ("" if "run" in (item.get("may") or ()) else ", and running anything that changes the server") + ".")
    return "\n".join(lines)


def trust_text(project_id: int) -> str | None:
    """What the project's runs are told about its servers, for the safety
    check and the agent alike (it goes where Trusted actions go). None when
    the project has no server."""
    parts = [describe(name, item) for name, item in for_project(project_id)]
    every = load()["servers"]
    parts += [describe_database(name, item, every) for name, item in for_project(project_id, "databases")]
    return "\n\n".join(parts) or None


def with_trust(project_id: int, own: str | None) -> str | None:
    """The project's own Trusted actions and its servers, as one text."""
    return "\n\n".join(filter(None, [(own or "").strip() or None, trust_text(project_id)])) or None
