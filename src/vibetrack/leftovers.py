"""What a task's agent left running after its runs ended.

Asked to start a local server and leave it up, an agent does; the process
then outlives the run, and the task, until somebody stops it. Every process
an agent starts inherits the run's environment, which names the run's Claude
session (`CLAUDE_CODE_SESSION_ID`) next to VibeTrack's own mark
(`VIBETRACK_AGENT_RUN`), so a process is traced back to its task by that
session, wherever it runs from. The task's page lists them with a Stop button.

Reads `ps` and `lsof`; never raises: what cannot be read is not shown.
"""

import os
import re
import signal
import subprocess
import threading
import time

MARK = "VIBETRACK_AGENT_RUN=1"
SESSION = re.compile(r"(?:^|\s)CLAUDE_CODE_SESSION_ID=([0-9a-fA-F-]{8,64})(?=\s|$)")
ENV_START = re.compile(r"\s[A-Za-z_][A-Za-z0-9_]*=")
CACHE_SEC = 5
COMMAND_MAX = 160
STOP_WAIT_SEC = 3

_lock = threading.Lock()
_cache: tuple[float, list[dict]] | None = None


def _run(*cmd: str) -> str:
    try:
        done = subprocess.run(list(cmd), capture_output=True, text=True, errors="replace", timeout=10,
                              stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout


def scan(fresh: bool = False) -> list[dict]:
    """Processes started inside an agent's run that are alive now, as
    {"pid", "session", "command"}: the user's own processes whose environment
    carries VibeTrack's mark and a Claude session. Cached for a few seconds."""
    global _cache
    with _lock:
        if not fresh and _cache is not None and time.monotonic() - _cache[0] < CACHE_SEC:
            return _cache[1]
    found = []
    for line in _run("ps", "-Aww", "-E", "-o", "pid=,command=").splitlines():
        if MARK not in line:
            continue
        pid, _, rest = line.strip().partition(" ")
        session = SESSION.search(rest)
        if not pid.isdigit() or session is None or int(pid) == os.getpid():
            continue
        env = ENV_START.search(rest)
        command = (rest[:env.start()] if env else rest).strip()
        found.append({"pid": int(pid), "session": session.group(1), "command": command[:COMMAND_MAX]})
    with _lock:
        _cache = (time.monotonic(), found)
    return found


def ports(pids: list[int]) -> dict[int, list[int]]:
    """The TCP ports each of `pids` listens on."""
    if not pids:
        return {}
    out: dict[int, list[int]] = {}
    pid = None
    for line in _run("lsof", "-nP", "-a", "-iTCP", "-sTCP:LISTEN", "-p", ",".join(map(str, pids)), "-Fpn").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None and line.rpartition(":")[2].isdigit():
            port = int(line.rpartition(":")[2])
            if port not in out.setdefault(pid, []):
                out[pid].append(port)
    return out


def sessions_of(conn, task_id: int) -> set[str]:
    """The Claude sessions of the task's runs that have ended. A run that is
    still going owns its processes: they are not left behind yet."""
    return {row[0] for row in conn.execute(
        "SELECT session_id FROM runs WHERE task_id = ? AND session_id IS NOT NULL "
        "AND status NOT IN ('queued', 'running')", (task_id,))} - {row[0] for row in conn.execute(
            "SELECT session_id FROM runs WHERE task_id = ? AND session_id IS NOT NULL "
            "AND status IN ('queued', 'running')", (task_id,))}


def _is_shell_wrapper(command: str) -> bool:
    """Claude Code's own shell around a command: the command itself is listed, not its wrapper."""
    return "shell-snapshots/" in command


def for_task(conn, task_id: int, fresh: bool = False) -> list[dict]:
    """What the task's ended runs left running: {"pid", "command", "ports"}."""
    wanted = sessions_of(conn, task_id)
    if not wanted:
        return []
    found = [p for p in scan(fresh) if p["session"] in wanted and not _is_shell_wrapper(p["command"])]
    listening = ports([p["pid"] for p in found])
    return [{"pid": p["pid"], "command": p["command"], "ports": sorted(listening.get(p["pid"], []))} for p in found]


def stop(conn, task_id: int) -> int:
    """Stop everything the task's ended runs left running: asked to quit
    first, killed if still there a few seconds later. Each process is looked
    up again right before the signal, so a pid that was reused meanwhile is
    never touched. Returns how many were stopped."""
    wanted = sessions_of(conn, task_id)
    targets = [p["pid"] for p in scan(fresh=True) if p["session"] in wanted]
    if not targets:
        return 0
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = {p["pid"] for p in scan(fresh=True) if p["session"] in wanted}
        for pid in targets:
            if pid in alive:
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
        deadline = time.monotonic() + STOP_WAIT_SEC
        while time.monotonic() < deadline:
            if not {p["pid"] for p in scan(fresh=True) if p["session"] in wanted} & set(targets):
                break
            time.sleep(0.2)
    left = {p["pid"] for p in scan(fresh=True) if p["session"] in wanted} & set(targets)
    return len(targets) - len(left)
