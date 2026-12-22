"""The Check button of the Connections page: does this Mac reach it?

A server is asked to run `true` over `ssh` (a key, never a password); a
cluster for its version; a database to answer `SELECT 1` with its own
client (`psql`, `mysql`) when this Mac has one, else whether its port
answers at all. A database that runs on a saved server is reached through
a short `ssh -L` tunnel, the way the owner reaches it.

Settings kept in a project's env files are read from the folders of the
projects the connection is for, at the moment of the check only: nothing
read is kept, and a password never shows in what the check says.
"""

import contextlib
import os
import shutil
import socket
import subprocess
import time
from glob import glob
from pathlib import Path

from vibetrack import connstrings, servers, store

TIMEOUT = 12
CONNECT = 6
CLIENT_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/homebrew/opt/*/bin", "/usr/local/opt/*/bin",
               "/Applications/Postgres.app/Contents/Versions/latest/bin")


def folders(conn, project_ids) -> list[str]:
    """The repository folders of the projects, where their env files are."""
    ids = [int(i) for i in project_ids or () if str(i).isdecimal()]
    if conn is None or not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [row["path"] for row in conn.execute(f"SELECT path FROM repos WHERE project_id IN ({marks}) ORDER BY id", ids)]


def client(name: str) -> str | None:
    """A database client on this Mac, also where Homebrew puts it off the PATH."""
    found = shutil.which(name)
    if found:
        return found
    for folder in CLIENT_DIRS:
        for candidate in sorted(glob(os.path.join(folder, name)), reverse=True):
            if os.access(candidate, os.X_OK):
                return candidate
    return None


def _run(cmd: list[str], env: dict | None = None, secret: str | None = None, first: bool = False) -> dict:
    """`first`: a database client says what failed on its first line (ssh, on its last)."""
    tool = os.path.basename(cmd[0])
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL, check=False, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "it did not answer in time"}
    except OSError as exc:
        return {"ok": False, "error": f"cannot run {tool}: {exc}"[:200]}
    if done.returncode == 0:
        return {"ok": True, "error": None}
    lines = [line.strip() for line in done.stderr.splitlines() if line.strip()] or [f"{tool} failed"]
    error = lines[0 if first else -1].removeprefix(f"{tool}: ").removeprefix("error: ").removeprefix("ERROR ")[:200]
    return {"ok": False, "error": error.replace(secret, "***") if secret else error}


# ---------------------------------------------------------------- servers


def ssh_words(name: str, item: dict, found_folders) -> list[str]:
    """The `ssh` options and target that reach a server, with `~` expanded
    and the env settings read. Raises Invalid when they cannot be found."""
    if item.get("source") == "env":
        return env_target(item, found_folders)
    words = servers.reach(name, item)[1:]
    return [os.path.expanduser(word) if word.startswith("~/") else word for word in words]


def env_target(item: dict, found_folders) -> list[str]:
    """The server's settings from the project's env files: a variable that
    holds a whole `ssh` command or `user@host`, or one per part (its name
    says which: ..._HOST, ..._USER, ..._PORT, ..._KEY)."""
    names = (item.get("env") or servers.SSH_ENV_DEFAULT).split(", ")
    files = connstrings.env_files(found_folders)
    if not files:
        raise store.Invalid("no .env in the folders of the chosen projects", "env")
    values = connstrings.read_env(files, names)
    parts = {"host": "", "user": "", "port": None, "key": ""}
    for var in names:
        value = values.get(var, "").strip()
        if not value:
            continue
        upper = var.upper()
        if " " in value:  # a whole `ssh ...` command, not a plain value that happens to start with "ssh"
            parsed = connstrings.parse_ssh(value)
            parts.update(host=parsed["host"], user=parsed["user"] or parts["user"],
                         port=parsed["port"] or parts["port"], key=parsed["key_path"] or parts["key"])
        elif upper.endswith("PORT"):
            parts["port"] = connstrings.port_number(value, "env")
        elif upper.endswith(("KEY", "KEY_PATH", "IDENTITY", "IDENTITY_FILE")):
            parts["key"] = value
        elif upper.endswith(("USER", "USERNAME", "LOGIN")):
            parts["user"] = value
        else:
            user, _, host = value.rpartition("@")
            parts["host"], parts["user"] = host, user or parts["user"]
    if not parts["host"]:
        raise store.Invalid(f"no host in {', '.join(names)} of the projects' env files", "env")
    if not connstrings.HOST_RE.fullmatch(parts["host"]) or (
            parts["user"] and not connstrings.USER_RE.fullmatch(parts["user"])):
        raise store.Invalid("the host or the user in the env file is not a plain name", "env")
    words = []
    if parts["key"]:
        if parts["key"].startswith("-"):
            raise store.Invalid("the key in the env file is not a file", "env")
        words += ["-i", os.path.expanduser(parts["key"])]
    if parts["port"]:
        words += ["-p", str(parts["port"])]
    return words + [f"{parts['user']}@{parts['host']}" if parts["user"] else parts["host"]]


def server(name: str, item: dict, found_folders=()) -> dict:
    """{"ok", "error"}: whether this Mac reaches the server or the cluster."""
    if item.get("kind") == "kube":
        words = [os.path.expanduser(w) if w.startswith("~/") else w for w in servers.reach(name, item)]
        return _run([*words, f"--request-timeout={CONNECT}s", "version", "-o", "json"])
    try:
        words = ssh_words(name, item, found_folders)
    except store.Invalid as exc:
        return {"ok": False, "error": str(exc)}
    return _run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT}", *words[:-1], "--", words[-1], "true"])


@contextlib.contextmanager
def tunnel(name: str, item: dict, found_folders, host: str, port: int):
    """A short `ssh -L` from a free port of this Mac to host:port as the
    server sees it; yields the local port. Raises Invalid."""
    if item.get("kind") == "kube":
        raise store.Invalid("a database in a cluster is checked with kubectl port-forward: give its local port", "server")
    words = ssh_words(name, item, found_folders)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        local = probe.getsockname()[1]
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT}", "-o", "ExitOnForwardFailure=yes",
           "-N", "-L", f"127.0.0.1:{local}:{host}:{port}", *words[:-1], "--", words[-1]]
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               text=True, errors="replace")
    try:
        deadline = time.monotonic() + CONNECT + 2
        while time.monotonic() < deadline:
            if process.poll() is not None:
                error = (process.stderr.read().strip().splitlines() or ["ssh failed"])[-1][:200]
                raise store.Invalid(f"the tunnel through {name} did not open: {error}", "server")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", local), timeout=0.5):
                break
            time.sleep(0.2)
        else:
            raise store.Invalid(f"the tunnel through {name} did not open in time", "server")
        yield local
    finally:
        process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=3)
        if process.poll() is None:
            process.kill()


# -------------------------------------------------------------- databases


def settings(item: dict, found_folders, password: str | None = None) -> dict:
    """Host, port, name, user and password of a database: what the form or
    the saved item says, completed from the projects' env files.

    A given password (typed, pasted or kept in the Keychain) goes with the
    saved host, name and user: the env files are not read then, since a
    project's `.env` usually points to a local copy of the database. Without
    one, only the variables the database names are read (no other variable
    that happens to hold some connection string), and one that names another
    host or database than the saved one is refused instead of followed."""
    host, port = servers.split_host(item.get("host") or "", item.get("port"))
    out = {"kind": item.get("kind"), "host": host, "port": port, "database": item.get("database") or "",
           "user": item.get("user") or "", "password": password}
    files = connstrings.env_files(found_folders)
    if item.get("source") == "env" and password is None:
        names = (item.get("env") or servers.DB_ENV_DEFAULT).split(", ")
        values = connstrings.read_env(files, names)
        dsn = next((values[n] for n in names if values.get(n, "").count("://")), "")
        if not dsn:
            where = "no .env in the folders of the chosen projects" if not files else \
                f"no {names[0]} in the projects' env files"
            raise store.Invalid(f"{where}: type the password in the form to keep it in the Keychain", "env")
        parsed = connstrings.parse_dsn(dsn)
        for field in ("host", "database"):
            if out[field] and parsed[field] and parsed[field] != out[field]:
                raise store.Invalid(f"{names[0]} in the projects' env files is for {field} {parsed[field]}, not "
                                    f"{out[field]}: type the password in the form to keep it in the Keychain",
                                    "env")
        out.update({k: parsed[k] or out[k] for k in ("host", "port", "database", "user")})
        out["password"] = parsed["password"]
        out["kind"] = out["kind"] or parsed["kind"]
    elif out["password"] is None and item.get("secret"):
        file, var = connstrings.secret_hint(item["secret"])
        if var:
            chosen = [Path(f) / file for f in found_folders if file and (Path(f) / file).is_file()] or files
            out["password"] = connstrings.read_env(chosen, [var]).get(var)
    out["port"] = out["port"] or connstrings.DEFAULT_PORTS.get(out["kind"] or "")
    out["host"] = out["host"] or "127.0.0.1"
    return out


def target(found: dict) -> str:
    """Where a check went, for the page: `user@host:port/database`."""
    user = f"{found['user']}@" if found.get("user") else ""
    name = f"/{found['database']}" if found.get("database") else ""
    return f"{user}{found['host']}:{found['port']}{name}"


def database(item: dict, found_folders=(), servers_by_name=None, password: str | None = None) -> dict:
    """{"ok", "error", "note"}: whether the database lets its user in, or at
    least whether its port answers when this Mac has no client for it."""
    try:
        found = settings(item, found_folders, password)
        if not found["port"]:
            return {"ok": False, "error": "give the port to check it", "note": None}
        host_server = (servers_by_name or {}).get(item.get("server") or "")
        where = target(found)
        if item.get("server") and host_server is not None:
            with tunnel(item["server"], host_server, found_folders, found["host"], found["port"]) as local:
                result = login({**found, "host": "127.0.0.1", "port": local})
            return {**result, "target": f"{where} through {item['server']}", "note": result.get("note")}
        return {**login(found), "target": where}
    except store.Invalid as exc:
        return {"ok": False, "error": str(exc), "note": None}


def login(found: dict) -> dict:
    kind = found["kind"]
    if kind == "postgres" and (psql := client("psql")):
        env = {**os.environ, "PGHOST": found["host"], "PGPORT": str(found["port"]), "PGCONNECT_TIMEOUT": str(CONNECT),
               "PGDATABASE": found["database"] or "postgres", "PGUSER": found["user"] or os.environ.get("USER", "")}
        if found["password"]:
            env["PGPASSWORD"] = found["password"]
        else:
            env.pop("PGPASSWORD", None)
        return {**_run([psql, "-X", "-w", "-A", "-t", "-c", "SELECT 1"], env, found["password"], first=True), "note": None}
    if kind == "mysql" and (mysql := client("mysql")):
        env = {**os.environ, "MYSQL_PWD": found["password"] or ""}
        cmd = [mysql, "--protocol=TCP", f"--connect-timeout={CONNECT}", "-h", found["host"], "-P", str(found["port"])]
        if found["user"]:
            cmd += ["-u", found["user"]]
        if found["database"]:
            cmd += ["-D", found["database"]]
        return {**_run([*cmd, "-e", "SELECT 1"], env, found["password"], first=True), "note": None}
    try:
        with socket.create_connection((found["host"], found["port"]), timeout=CONNECT):
            pass
    except (OSError, UnicodeError) as exc:  # UnicodeError: a host name no resolver takes (`a..b`)
        return {"ok": False, "error": f"{found['host']}:{found['port']} does not answer "
                                      f"({getattr(exc, 'strerror', None) or exc})",
                "note": None}
    tool = {"postgres": "psql", "mysql": "mysql"}.get(kind or "")
    return {"ok": True, "error": None,
            "note": f"the port answers; install {tool} to test the login too" if tool else "the port answers"}
