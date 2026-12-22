"""Install Claude Code and sign in to it from the dashboard.

Someone who is not at home in a terminal should not have to open one: the
banner that says Claude Code is missing or signed out (claudecheck) has a
button, and this module does what the button says, in a thread of the
dashboard's own process.

* install: Anthropic's own installer, `curl -fsSL https://claude.ai/install.sh | bash`,
  the same command install.sh and the guide give. Then, if nobody is signed
  in yet, sign-in starts by itself.
* sign in: `claude auth login`. Claude Code opens its sign-in page in the
  browser and waits for it to call back; nothing is typed in a terminal and
  VibeTrack never sees a password or a token.

One job at a time. Its state is kept in `meta`, for the banner: {"what",
"state": running | done | failed, "at", "note"}.
"""

from __future__ import annotations

import json
import subprocess
import threading

from vibetrack import claudecheck, db, runner

KEY = "claude_setup"
INSTALL = "install"
LOGIN = "login"
INSTALL_COMMAND = "curl -fsSL https://claude.ai/install.sh | bash"
INSTALL_TIMEOUT_SEC = 900
LOGIN_TIMEOUT_SEC = 600  # how long the sign-in page may stay open
NOTE_LIMIT = 300

_lock = threading.Lock()
_alive = threading.Event()  # a job of this process is at work


def load(conn) -> dict:
    """The job the banner tells about, or {}. A job marked running that no
    thread of this process works on was cut off by a restart: it reads as failed."""
    try:
        saved = json.loads(db.get_meta(conn, KEY) or "{}")
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        return {}
    if saved.get("state") == "running" and not _alive.is_set():
        saved = {**saved, "state": "failed", "note": "It was interrupted. Press the button again."}
    return saved


def save(conn, what: str, state: str, note: str = "") -> None:
    db.set_meta(conn, KEY, json.dumps({"what": what, "state": state, "at": db.now(), "note": note[:NOTE_LIMIT]}))


def tail(text: str | None) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:NOTE_LIMIT] if lines else ""


def install() -> tuple[bool, str]:
    try:
        done = subprocess.run(["/bin/bash", "-c", INSTALL_COMMAND], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SEC,
                              env=runner.child_env(), check=False)
    except subprocess.TimeoutExpired:
        return False, "The installer did not finish in 15 minutes."
    except OSError as exc:
        return False, f"The installer could not start: {type(exc).__name__}."
    if done.returncode != 0 or runner.find_claude() is None:
        return False, tail(done.stderr) or tail(done.stdout) or "The installer failed."
    return True, ""


def login() -> tuple[bool, str]:
    binary = runner.find_claude()
    if binary is None:
        return False, "Claude Code is not installed."
    try:
        subprocess.run([binary, "auth", "login", "--claudeai"], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=LOGIN_TIMEOUT_SEC,
                       env=runner.child_env(), check=False)
    except subprocess.TimeoutExpired:
        return False, "Nobody signed in within 10 minutes. Press the button to try again."
    except OSError as exc:
        return False, f"Claude Code could not start: {type(exc).__name__}."
    if claudecheck.probe() == "ready":
        return True, ""
    return False, "Sign-in did not finish. Press the button to try again."


def work(what: str) -> None:
    """The job itself, in its own thread. Never raises."""
    conn = db.connect()
    try:
        steps = [INSTALL, LOGIN] if what == INSTALL else [LOGIN]
        for step in steps:
            save(conn, step, "running")
            ok, note = install() if step == INSTALL else login()
            state = claudecheck.check(conn)
            if not ok:
                save(conn, step, "failed", note)
                return
            if state == "ready":
                break  # installed and signed in already: nothing more to do
        save(conn, steps[-1], "done")
    except Exception as exc:  # noqa: BLE001 - a button must never hurt the dashboard
        try:
            save(conn, what, "failed", f"It failed: {type(exc).__name__}.")
        except Exception:  # noqa: BLE001
            pass
    finally:
        conn.close()
        _alive.clear()
        _lock.release()


def start(conn, what: str) -> bool:
    """Start a job unless one is at work. True if it started."""
    if what not in (INSTALL, LOGIN) or not _lock.acquire(blocking=False):
        return False
    _alive.set()
    try:
        save(conn, what, "running")
        threading.Thread(target=work, args=(what,), name=f"claude-{what}", daemon=True).start()
    except BaseException:  # no thread will release it, and the button would do nothing until a restart
        _alive.clear()
        _lock.release()
        raise
    return True


def view(conn) -> dict | None:
    """What the banner shows: None when Claude Code is ready and no job has
    anything to say; else {"state": missing | signed_out, "job": {...} | None}."""
    job = load(conn)
    running = job.get("state") == "running"
    state = claudecheck.notice(conn)
    if state is None and not running:
        return None
    if state is None:
        state = "missing" if job.get("what") == INSTALL else "signed_out"
    return {"state": state, "job": job if job.get("state") in ("running", "failed") else None}
