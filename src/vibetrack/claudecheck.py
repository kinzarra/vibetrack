"""Is Claude Code installed and signed in?

Every run is a headless `claude`. Someone who installed VibeTrack but has no
Claude Code yet, or never signed in, would only see runs fail; so the daemon
asks `claude auth status` now and then (no tokens are spent) and the
dashboard shows what to do. The answer is kept in `meta` so that pages never
start a process.

States: "ready", "missing" (no `claude` on this Mac), "signed_out", and
"unknown" (an older Claude Code without `auth status`, or an answer that
cannot be read: nothing is shown then).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

from vibetrack import db, runner

KEY = "claude_state"
READY_EVERY_SEC = 600  # a working setup is asked rarely
WAITING_EVERY_SEC = 20  # someone is fixing it right now: notice soon
TIMEOUT_SEC = 20
SHOWN = ("missing", "signed_out")

_lock = threading.Lock()


def probe() -> str:
    """Ask Claude Code itself. Never raises."""
    binary = runner.find_claude()
    if binary is None:
        return "missing"
    try:
        done = subprocess.run([binary, "auth", "status"], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=TIMEOUT_SEC, check=False)
    except FileNotFoundError:
        return "missing"
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        return "unknown"
    if not isinstance(answer, dict) or not isinstance(answer.get("loggedIn"), bool):
        return "unknown"
    return "ready" if answer["loggedIn"] else "signed_out"


def check(conn) -> str:
    state = probe()
    db.set_meta(conn, KEY, json.dumps({"state": state, "at": db.now()}))
    return state


def load(conn) -> dict:
    try:
        saved = json.loads(db.get_meta(conn, KEY) or "{}")
    except ValueError:
        saved = {}
    return saved if isinstance(saved, dict) else {}


def notice(conn) -> str | None:
    """What a page should say: "missing", "signed_out", or None."""
    state = load(conn).get("state")
    return state if state in SHOWN else None


def due(conn) -> bool:
    saved = load(conn)
    every = WAITING_EVERY_SEC if saved.get("state") in SHOWN else READY_EVERY_SEC
    return db.now() - int(saved.get("at") or 0) >= every


def maybe_check_async() -> bool:
    """For the daemon's loop: ask in a background thread when it is time.
    A daemon started by a test (VIBETRACK_PARENT_PID) never asks."""
    if os.environ.get("VIBETRACK_PARENT_PID") or _lock.locked():
        return False
    conn = db.connect()
    try:
        if not due(conn):
            return False
    finally:
        conn.close()

    def work() -> None:
        if not _lock.acquire(blocking=False):
            return
        try:
            connection = db.connect()
            try:
                check(connection)
            finally:
                connection.close()
        except Exception as exc:  # noqa: BLE001 - a check must never hurt the daemon
            print(f"claude check failed: {type(exc).__name__}", flush=True)
        finally:
            _lock.release()

    threading.Thread(target=work, name="claude-check", daemon=True).start()
    return True
