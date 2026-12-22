"""What the owner pastes on the Connections page, taken apart into fields.

An `ssh` command (`ssh -p 2201 -L 8200:127.0.0.1:8200 deploy@203.0.113.10`)
becomes an address, a port, a key of `~/.ssh` and the tunnels; a
connection string (`postgresql+asyncpg://user:secret@db:5432/shop`) becomes
the kind of database, its host, port, name and user. A password found in
a string is handed back apart: a check uses it, and a saved database keeps it
in the Keychain (keychain.py), never in a file.

The project's env files are read here too, to check a connection whose
settings are there (the usual case): only the variables asked for, and
nothing read is kept or shown.
"""

import re
import shlex
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from vibetrack import store

HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
FORWARD_RE = re.compile(r"(?:(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\]):)?[0-9]{1,5}:(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\]):[0-9]{1,5}")
# ssh options that take a value, and those of them that are kept
SSH_VALUE_OPTS = set("BbcDEeFIiJLlmOoPpQRSWw")
SSH_KEPT = {"p", "i", "L", "l", "o"}
SCHEMES = {
    "postgres": "postgres", "postgresql": "postgres", "pgsql": "postgres", "psql": "postgres",
    "mysql": "mysql", "mariadb": "mysql",
    "clickhouse": "clickhouse", "ch": "clickhouse",
    "mongodb": "mongo", "mongo": "mongo",
    "redis": "redis", "rediss": "redis",
}
# Schemes that change how a client connects, and the options worth keeping for the same reason.
KEPT_SCHEMES = ("mongodb+srv", "rediss")
URL_OPTIONS = {
    "postgres": ("sslmode", "target_session_attrs"),
    "mysql": ("ssl-mode",),
    "mongo": ("tls", "ssl", "authSource", "authMechanism", "replicaSet", "directConnection"),
    "clickhouse": ("secure",),
}
OPTION_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306, "clickhouse": 9000, "mongo": 27017, "redis": 6379}
ENV_FILES = (".env", ".env.local", ".env.production", ".env.prod")
ENV_FOLDER = ".envs"
ENV_MAX_BYTES = 64 * 1024
ENV_LINE_RE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
QUOTED_RE = re.compile(r"""(['"])(.*?)\1\s*(?:#.*)?""")  # a quoted value, and a comment after it
VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
# what a project's env files usually call a database's connection string
DSN_VARS = ("DATABASE_URL", "DB_URL", "POSTGRES_URL", "POSTGRES_DSN", "DATABASE_DSN", "SQLALCHEMY_DATABASE_URI",
            "MYSQL_URL", "MONGO_URL", "MONGODB_URI", "REDIS_URL", "CLICKHOUSE_URL")


def port_number(value, field: str = "port") -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.isdecimal() or not 1 <= int(text) <= 65535:
        raise store.Invalid("the port is a number from 1 to 65535", field)
    return int(text)


def parse_ssh(text: str) -> dict:
    """An `ssh` command line, as the owner types it, into fields:
    {"address": "user@host", "host", "user", "port", "key", "key_path",
    "tunnels": ["8200:127.0.0.1:8200"], "ignored": ["-J jump"]}. Nothing
    is run. Raises Invalid when there is no host to reach."""
    try:
        words = shlex.split((text or "").strip())
    except ValueError:
        raise store.Invalid("the command has an unclosed quote", "command") from None
    if words and words[0].rsplit("/", 1)[-1] == "ssh":
        words = words[1:]
    found = {"user": "", "host": "", "port": None, "key": "", "key_path": "", "tunnels": [], "ignored": []}
    target = None
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            if target is None:
                target = words[index] if index < len(words) else None
            break
        if not word.startswith("-") or word == "-":
            if target is not None:
                break  # a command to run there: not part of the connection
            target = word
            continue  # ssh reads the options after the host too: `ssh root@host -p 2222`
        flags = word[1:]
        for at, flag in enumerate(flags):
            if flag not in SSH_VALUE_OPTS:
                continue  # a switch like -N, -T, -v, -C
            value = flags[at + 1:]
            if not value:
                if index >= len(words):
                    raise store.Invalid(f"-{flag} needs a value", "command")
                value = words[index]
                index += 1
            if flag in SSH_KEPT:
                _ssh_option(found, flag, value)
            else:
                found["ignored"].append(f"-{flag} {value}")
            break
    if not target:
        raise store.Invalid("no host in the command: write it like ssh -p 2222 user@203.0.113.7", "command")
    if target.startswith("ssh://"):
        try:
            parts = urlsplit(target)
            port = parts.port
        except ValueError:
            raise store.Invalid("the host and port are not readable in this address", "command") from None
        user, host = parts.username or found["user"], parts.hostname or ""
        found["port"] = port or found["port"]
    else:
        user, _, host = target.rpartition("@")
        user = user or found["user"]
    if not HOST_RE.fullmatch(host):
        raise store.Invalid("the host is a name or an address, like 203.0.113.7", "command")
    if user:
        if not USER_RE.fullmatch(user):
            raise store.Invalid("the user is letters, digits, dots, dashes and underscores", "command")
        found["user"] = user
    found["host"] = host
    found["address"] = f"{found['user']}@{host}" if found["user"] else host
    return found


def _ssh_option(found: dict, flag: str, value: str) -> None:
    if flag == "p":
        found["port"] = port_number(value, "command")
    elif flag == "l":
        if not USER_RE.fullmatch(value):
            raise store.Invalid("the user is letters, digits, dots, dashes and underscores", "command")
        found["user"] = value
    elif flag == "i":
        found["key_path"] = value
        path = Path(value).expanduser()
        found["key"] = path.name if path.parent == Path.home() / ".ssh" else ""
        if not found["key"]:
            found["ignored"].append(f"-i {value} (only keys in ~/.ssh are named here)")
    elif flag == "L":
        if not FORWARD_RE.fullmatch(value):
            raise store.Invalid("a tunnel is written like 8200:127.0.0.1:8200", "command")
        if value not in found["tunnels"]:
            found["tunnels"].append(value)
    elif flag == "o":
        key, _, setting = value.replace("=", " ", 1).partition(" ")
        if key.lower() == "port":
            found["port"] = port_number(setting.strip(), "command")
        elif key.lower() == "user" and USER_RE.fullmatch(setting.strip()):
            found["user"] = setting.strip()
        elif key.lower() == "identityfile":
            _ssh_option(found, "i", setting.strip())
        else:
            found["ignored"].append(f"-o {value}")


def parse_dsn(text: str) -> dict:
    """A connection string into fields: {"kind", "driver", "host", "port",
    "database", "user", "password", "scheme", "options"}. Whoever keeps the
    rest must drop the password. `scheme` is set where it says more than the
    kind (TLS, a DNS seed list), `options` are the known ones of the query:
    the others are dropped, as they may hold a secret. Raises Invalid."""
    text = (text or "").strip()
    if "://" not in text:
        raise store.Invalid("a connection string looks like postgresql://user@host:5432/name", "dsn")
    scheme, _, rest = text.partition("://")
    base, _, driver = scheme.lower().partition("+")
    kind = SCHEMES.get(base)
    if kind is None:
        raise store.Invalid(f"{scheme}:// is not a database VibeTrack knows", "dsn")
    try:
        parts = urlsplit("db://" + rest)
        port = parts.port
    except ValueError:
        raise store.Invalid("the host and port are not readable in this string", "dsn") from None
    if "@" in rest and "@" not in parts.netloc:  # cut short by a `#`, `/` or `?` in the password
        raise store.Invalid("a #, / or ? in the password has to be written as %23, %2F or %3F", "dsn")
    host = parts.hostname or ""
    if host and not HOST_RE.fullmatch(host):
        raise store.Invalid("the host is a name or an address, like db.internal", "dsn")
    user = unquote(parts.username or "")
    if user and not USER_RE.fullmatch(user):
        raise store.Invalid("the user is letters, digits, dots, dashes and underscores", "dsn")
    database = unquote(parts.path.lstrip("/").split("/", 1)[0])
    if kind == "redis":
        database = database if database.isdecimal() else ""
    if database and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", database):
        raise store.Invalid("the database's name is letters, digits, dots, dashes and underscores", "dsn")
    given = dict(parse_qsl(parts.query))
    if kind == "postgres" and "ssl" in given:  # asyncpg's name for it, which psql refuses
        given.setdefault("sslmode", given["ssl"])
    options = {key: given[key] for key in URL_OPTIONS.get(kind, ()) if OPTION_RE.fullmatch(given.get(key, ""))}
    return {"kind": kind, "driver": driver, "host": host, "port": port, "database": database, "user": user,
            "scheme": scheme.lower() if scheme.lower() in KEPT_SCHEMES else "", "options": options,
            "password": unquote(parts.password) if parts.password is not None else None}


def _unquote_env(value: str) -> str:
    value = value.strip()
    quoted = QUOTED_RE.fullmatch(value)
    if quoted:
        return quoted.group(2)
    return value.split(" #", 1)[0].strip()


def env_files(folders) -> list[Path]:
    """The env files of a project's folders: `.env` and its kin, and the
    files under `.envs/` (as cookiecutter-django lays them out)."""
    out: list[Path] = []
    for folder in folders:
        root = Path(folder)
        out += [root / name for name in ENV_FILES if (root / name).is_file()]
        nested = root / ENV_FOLDER
        if nested.is_dir():
            out += sorted(path for path in nested.rglob("*") if path.is_file() and not path.is_symlink())[:40]
    return out


def read_env(files, names) -> dict[str, str]:
    """The values of the variables `names` in env files, the first file that
    has one winning. Only the names asked for are returned."""
    wanted = set(names)
    found: dict[str, str] = {}
    for path in files:
        try:
            if path.stat().st_size > ENV_MAX_BYTES:
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            match = ENV_LINE_RE.match(line)
            if match and match.group(1) in wanted and match.group(1) not in found:
                found[match.group(1)] = _unquote_env(match.group(2))
    return found


def secret_hint(text: str) -> tuple[str, str]:
    """Where the owner said a password is, ("file", "VARIABLE"), as far as
    it can be read from words like `.envs/.production/.postgres, variable
    POSTGRES_PASSWORD`. Either may be empty."""
    words = re.split(r"[\s,;]+", text or "")
    file = next((w for w in words if "/" in w or w.startswith(".env")), "")
    var = next((w for w in reversed(words) if VAR_RE.fullmatch(w) and w.upper() == w and "_" in w), "")
    return file, var
