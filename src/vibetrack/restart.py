"""Restarting the daemon without cutting off the agents that are working.

A restart interrupts every running run (they continue in new runs, but the
time and the subscription's usage they used are lost), so it is never done
by surprise:

  * `vibetrack install` / `restart` with nothing to change do nothing;
  * with agents working they refuse, unless `--wait` or `--now` is given;
  * `--wait` only writes a flag (`restart_pending`) into the meta table. The
    daemon sees it on its next tick, stops taking new work (the queue and the
    schedule) and exits once the runs that are working have ended; launchd
    (KeepAlive) starts it again, now with the new code;
  * `--now` interrupts the runs, as a restart always did.

Every restart also leaves a note (`restart_request`: which command, which
process, who started it) so that `daemon.log` can say why the daemon stopped,
and the flag and the note are read by `vibetrack status` and Home.
"""

import json
import os
import subprocess
import time
from pathlib import Path

from vibetrack import __version__, db, store

PENDING_KEY = "restart_pending"
REQUEST_KEY = "restart_request"
CODE_KEY = "daemon_code"
HEARTBEAT_STALE_SEC = 90
# A restart note older than this did not cause the stop that is being logged.
REQUEST_FRESH_SEC = 300
CODE_CACHE_SEC = 30

_code_cache: dict = {"at": 0.0, "value": None}


# ------------------------------------------------------------ who asked


def process_command(pid: int, limit: int | None = 200) -> str:
    """The command line of a process, cut to `limit` characters ('' when it is
    gone or unreadable)."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(out.split())[:limit]


def initiator(command: str) -> dict:
    """Who is running this vibetrack command: its pid, the parent (a terminal,
    or an agent such as Codex that ran the command) and the parent's command."""
    ppid = os.getppid()
    return {"command": command, "pid": os.getpid(), "ppid": ppid, "parent": process_command(ppid),
            "at": db.now()}


def describe(info: dict) -> str:
    parent = f" '{info['parent']}'" if info.get("parent") else ""
    return f"`vibetrack {info.get('command')}` (pid {info.get('pid')}, parent pid {info.get('ppid')}{parent})"


def note_request(conn, command: str) -> dict:
    info = initiator(command)
    db.set_meta(conn, REQUEST_KEY, json.dumps(info))
    return info


def load_json(conn, key: str) -> dict | None:
    raw = db.get_meta(conn, key)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def last_request(conn, now: int | None = None) -> dict | None:
    """The restart note, when it is recent enough to explain a stop or start."""
    info = load_json(conn, REQUEST_KEY)
    now = db.now() if now is None else now
    if info is None or not isinstance(info.get("at"), int) or now - info["at"] > REQUEST_FRESH_SEC:
        return None
    return info


# --------------------------------------------------------- the pending flag


def pending(conn) -> dict | None:
    return load_json(conn, PENDING_KEY)


def request_soft(conn, command: str) -> dict:
    """`--wait`: the daemon stops taking work and exits when its runs end."""
    info = initiator(command)
    db.set_meta(conn, PENDING_KEY, json.dumps(info))
    db.set_meta(conn, REQUEST_KEY, json.dumps(info))
    return info


def clear_pending(conn) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (PENDING_KEY,))


# ------------------------------------------------------------- the runs


def active_runs(conn) -> list:
    """Queued and running runs, with the task keys to name them (VIBETR-12)."""
    return conn.execute(
        "SELECT r.id, r.status, t.id AS task_id, t.number, t.title, p.key FROM runs r "
        "JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
        "WHERE r.status IN ('queued', 'running') ORDER BY r.id"
    ).fetchall()


def running_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM runs WHERE status = 'running'").fetchone()[0]


def task_refs(runs: list) -> str:
    return ", ".join(dict.fromkeys(store.ref_text(r["key"], r["number"]) for r in runs))


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def waiting_text(conn) -> str:
    """For Home: how long the daemon still waits."""
    return f"restart pending: waiting for {plural(running_count(conn), 'run')}"


# --------------------------------------------------------- the daemon alive


def daemon_alive(conn, now: int | None = None) -> bool:
    heartbeat = int(db.get_meta(conn, "daemon_heartbeat") or 0)
    now = db.now() if now is None else now
    return bool(heartbeat) and now - heartbeat < HEARTBEAT_STALE_SEC


# ------------------------------------------------------ old code detection


def package_dir() -> Path:
    return Path(__file__).resolve().parent


def code_stamp(use_cache: bool = False) -> dict:
    """The version and the newest modification time of the package's files
    (code, templates, static files): what the running daemon was started from."""
    if use_cache and _code_cache["value"] is not None and time.monotonic() - _code_cache["at"] < CODE_CACHE_SEC:
        return _code_cache["value"]
    newest = 0
    for dirpath, dirnames, filenames in os.walk(package_dir()):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                continue
            try:
                newest = max(newest, int(os.stat(os.path.join(dirpath, name)).st_mtime))
            except OSError:
                continue
    value = {"version": __version__, "mtime": newest}
    _code_cache.update(at=time.monotonic(), value=value)
    return value


def record_code(conn) -> None:
    """At the daemon's start: the code it runs."""
    db.set_meta(conn, CODE_KEY, json.dumps(code_stamp()))


def code_is_old(conn) -> bool:
    """The files on disk are newer than the code the running daemon started with."""
    started = load_json(conn, CODE_KEY)
    if started is None:
        return False  # a daemon from before this record: nothing to compare
    now = code_stamp(use_cache=True)
    return now["version"] != started.get("version") or now["mtime"] > (started.get("mtime") or 0)
