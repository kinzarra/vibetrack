"""What a task's agent left running after its runs ended.

Asked to start a local server and leave it up, an agent does; the process
then outlives the run, and the task, until somebody stops it. Every process
an agent starts inherits the run's environment, which names the run's Claude
session (`CLAUDE_CODE_SESSION_ID`) next to VibeTrack's own mark
(`VIBETRACK_AGENT_RUN`), so a process is traced back to its task by that
session, wherever it runs from. The task's page lists them with a Stop button,
and the Processes page lists all of them, of every task, with what each one
takes (processor, memory), where it runs and since when.

The Processes page also lists what was not started by an agent: the person's
own development programs (Python, Node and the like, started from a terminal
or an editor), by the folder they run in. Those are recognised by the program's
name only; applications, Claude Code and VibeTrack itself are left out.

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
PS_COLUMNS = "pid=,pcpu=,rss=,etime=,command="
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
    {"pid", "session", "command", "cpu" (percent of one core), "memory"
    (bytes), "seconds" (alive for)}: the user's own processes whose environment
    carries VibeTrack's mark and a Claude session. Cached for a few seconds."""
    global _cache
    with _lock:
        if not fresh and _cache is not None and time.monotonic() - _cache[0] < CACHE_SEC:
            return _cache[1]
    found = []
    for line in _run("ps", "-Aww", "-E", "-o", PS_COLUMNS).splitlines():
        if MARK not in line:
            continue
        row = _row(line)
        session = SESSION.search(line)
        if row is None or session is None or row["pid"] == os.getpid():
            continue
        found.append({**row, "session": session.group(1)})
    _exact_commands(found)
    with _lock:
        _cache = (time.monotonic(), found)
    return found


def _row(line: str, with_env: bool = True) -> dict | None:
    """One line of `ps -o PS_COLUMNS`, without the environment `-E` appends to the command."""
    parts = line.split(None, 4)
    if len(parts) < 5 or not parts[0].isdigit():
        return None
    env = ENV_START.search(parts[4]) if with_env else None
    command = (parts[4][:env.start()] if env else parts[4]).strip()
    try:
        cpu, memory = float(parts[1].replace(",", ".")), int(parts[2]) * 1024
    except ValueError:
        cpu, memory = 0.0, 0
    return {"pid": int(parts[0]), "command": command[:COMMAND_MAX], "cpu": cpu, "memory": memory,
            "seconds": _seconds(parts[3])}


def _exact_commands(rows: list[dict]) -> None:
    """Put each row's command as `ps` gives it without the environment. Cut
    out of a line that carries the environment, a command ends at its first
    `name=value` argument (`spawn_main(tracker_fd=5, ...)`)."""
    if not rows:
        return
    exact = {}
    for line in _run("ps", "-ww", "-o", "pid=,command=", "-p", ",".join(str(row["pid"]) for row in rows)).splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and command.strip():
            exact[int(pid)] = command.strip()[:COMMAND_MAX]
    for row in rows:
        row["command"] = exact.get(row["pid"], row["command"])


def _seconds(elapsed: str) -> int:
    """`ps` elapsed time, [[dd-]hh:]mm:ss, in seconds."""
    days, _, clock = elapsed.rpartition("-")
    try:
        total = 0
        for part in clock.split(":"):
            total = total * 60 + int(part)
        return total + (int(days) * 86400 if days else 0)
    except ValueError:
        return 0


def stats(pids: list[int]) -> dict[int, dict]:
    """What `scan` tells about a process, for these pids, whatever their environment."""
    if not pids:
        return {}
    rows = (_row(line, with_env=False)
            for line in _run("ps", "-ww", "-o", PS_COLUMNS, "-p", ",".join(map(str, pids))).splitlines())
    return {row["pid"]: row for row in rows if row is not None}


def folders(pids: list[int]) -> dict[int, str]:
    """The folder each of `pids` runs in."""
    if not pids:
        return {}
    out: dict[int, str] = {}
    pid = None
    for line in _run("lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids)), "-Fpn").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            out[pid] = line[1:]
    return out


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


def overview(conn, fresh: bool = False) -> dict:
    """Everything agents have running now, for the Processes page: {"groups",
    "left" (processes of ended runs), "busy" (of runs still going), "cpu",
    "memory"}. A group is one task: {"task_id", "ref", "title", "task_status",
    "project", "run_id", "live" (its run is still going), "cpu", "memory",
    "processes"}; a process is {"pid", "command", "cpu", "memory", "seconds",
    "ports", "folder", "agent" (the run's own Claude process: stopped by
    stopping the run)}. Left-behind groups come first, the heaviest on top.
    A process whose session no run of the tracker has is not listed."""
    found = [p for p in scan(fresh) if not _is_shell_wrapper(p["command"])]
    runs = _runs_of(conn, {p["session"] for p in found})
    groups: dict[int, dict] = {}
    for run in runs.values():
        if run["live"] or any(p["session"] == run["session_id"] for p in found):
            groups.setdefault(run["task_id"], {
                "task_id": run["task_id"], "ref": f"{run['key']}-{run['number']}", "title": run["title"],
                "task_status": run["task_status"], "project": run["project"], "run_id": run["run_id"],
                "live": False, "processes": []})
            if run["live"]:
                groups[run["task_id"]].update(live=True, run_id=run["run_id"])
    agents = stats([run["pid"] for run in runs.values() if run["live"] and run["pid"]])
    for run in runs.values():
        if run["live"] and run["pid"] in agents:
            groups[run["task_id"]]["processes"].append({**agents[run["pid"]], "command": "Claude Code (the agent itself)",
                                                        "agent": True})
    for p in found:
        if p["session"] in runs and p["pid"] not in agents:
            groups[runs[p["session"]]["task_id"]]["processes"].append({**p, "agent": False})
    pids = [p["pid"] for g in groups.values() for p in g["processes"]]
    listening, where = ports(pids), folders(pids)
    for g in groups.values():
        for p in g["processes"]:
            p["ports"], p["folder"] = sorted(listening.get(p["pid"], [])), where.get(p["pid"])
        g["processes"].sort(key=lambda p: (not p["agent"], -p["memory"]))
        g["cpu"], g["memory"] = sum(p["cpu"] for p in g["processes"]), sum(p["memory"] for p in g["processes"])
    ordered = sorted((g for g in groups.values() if g["processes"]), key=lambda g: (g["live"], -g["memory"]))
    return {"groups": ordered,
            "left": sum(len(g["processes"]) for g in ordered if not g["live"]),
            "busy": sum(len(g["processes"]) for g in ordered if g["live"]),
            "cpu": sum(g["cpu"] for g in ordered), "memory": sum(g["memory"] for g in ordered)}


def _runs_of(conn, sessions: set[str]) -> dict[str, dict]:
    """The newest run of each of these Claude sessions, and every run still
    going, by session: {"session_id", "run_id", "pid", "live", "task_id",
    "title", "number", "task_status", "key", "project"}."""
    marks = ",".join("?" * len(sessions))
    out: dict[str, dict] = {}
    for row in conn.execute(
            "SELECT r.session_id, r.id AS run_id, r.pid, r.status IN ('queued', 'running') AS live, t.id AS task_id, "
            "t.title, t.number, t.status AS task_status, p.key, p.name AS project "
            "FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
            f"WHERE r.session_id IN ({marks}) OR r.status = 'running' ORDER BY r.id", tuple(sessions)):
        key = row["session_id"] or f"run-{row['run_id']}"
        live = bool(row["live"]) or (key in out and out[key]["live"])
        out[key] = {**dict(row), "live": live}
    return out


def _left_sessions(conn) -> set[str]:
    """The sessions of ended runs that still have something running."""
    runs = _runs_of(conn, {p["session"] for p in scan(fresh=True)})
    return {session for session, run in runs.items() if not run["live"]}


def stop(conn, task_id: int) -> int:
    """Stop everything the task's ended runs left running. Returns how many were stopped."""
    wanted = sessions_of(conn, task_id)
    return _stop(lambda p: p["session"] in wanted)


def stop_process(conn, pid: int) -> int:
    """Stop one process an agent started, by pid. A pid that is not such a
    process, or is the Claude process of a run still going (that one is
    stopped by stopping the run), is left alone. Returns 0 or 1."""
    runs = _runs_of(conn, {p["session"] for p in scan(fresh=True)})
    agents = {run["pid"] for run in runs.values() if run["live"]}
    if pid in agents:
        return 0
    return _stop(lambda p: p["pid"] == pid and p["session"] in runs)


def stop_all(conn) -> int:
    """Stop everything ended runs left running, of every task. What belongs
    to a run that is still going is not touched. Returns how many were stopped."""
    wanted = _left_sessions(conn)
    return _stop(lambda p: p["session"] in wanted)


def _stop(chosen) -> int:
    """Stop the scanned processes `chosen` picks."""
    return _end(lambda: {p["pid"] for p in scan(fresh=True) if chosen(p)})


def _end(current) -> int:
    """Stop the processes `current()` names: asked to quit first, killed if
    still there a few seconds later. They are looked up again right before
    each signal, so a pid that was reused meanwhile is never touched.
    Returns how many were stopped."""
    targets = current()
    if not targets:
        return 0
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in targets & current():
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + STOP_WAIT_SEC
        while time.monotonic() < deadline:
            if not current() & targets:
                break
            time.sleep(0.2)
    return len(targets) - len(current() & targets)


# ------------------------------------------------- not started by an agent

RUNTIMES = ("python", "node", "npm", "npx", "pnpm", "yarn", "bun", "deno", "uv", "uvicorn", "gunicorn", "celery",
            "ruby", "php", "java", "next-server", "vite", "webpack", "nodemon", "ts-node", "tsx", "flask", "django-admin")
NOT_OURS = ("/Applications/", "/System/", "/usr/libexec/", "/Library/Apple/", "/Library/Application Support/")
CLAUDE = re.compile(r"(?:^|/)claude(?:\s|$)|/claude/versions/")
PS_OWN = "pid=,ppid=,pcpu=,rss=,etime=,command="


def _is_runtime(command: str) -> bool:
    """Is this command line a development program (by the name it runs under)?"""
    if command.startswith(NOT_OURS) or "-m vibetrack" in command or " vibetrack " in f" {command} ":
        return False
    first = command.split(" ", 1)[0]
    name = first.rsplit("/", 1)[-1].lower()
    return name.startswith("python") or name.rstrip("0123456789.") in RUNTIMES or name in RUNTIMES


def own(conn=None) -> list[dict]:
    """Development programs running on this Mac that no agent started, by
    folder: [{"folder", "project" (a project whose repository holds the
    folder, or None), "task" (the task whose run's working folder it is:
    {"task_id", "ref", "title"}, or None), "cpu", "memory", "count",
    "processes": [{"pid", "command", "cpu", "memory", "seconds", "ports"}]}],
    the heaviest folder first.
    Left out: anything an agent's run started (it is in `overview`), what
    Claude Code starts for itself (its helper servers), applications and
    VibeTrack itself with whatever started it."""
    rows: dict[int, dict] = {}
    for line in _run("ps", "-xww", "-E", "-o", PS_OWN).splitlines():
        pid, _, rest = line.strip().partition(" ")
        ppid, _, tail = rest.strip().partition(" ")
        row = _row(f"{pid} {tail}")
        if row is not None and ppid.isdigit():
            rows[row["pid"]] = {**row, "ppid": int(ppid), "marked": MARK in line}
    mine = set()
    pid = os.getpid()
    while pid in rows and pid not in mine:  # VibeTrack and whatever started it
        mine.add(pid)
        pid = rows[pid]["ppid"]
    found = []
    for row in rows.values():
        parent = rows.get(row["ppid"])
        if row["marked"] or row["pid"] in mine or row["ppid"] == os.getpid() or not _is_runtime(row["command"]):
            continue
        if parent is not None and CLAUDE.search(parent["command"]):
            continue
        found.append(row)
    _exact_commands(found)
    where, listening = folders([p["pid"] for p in found]), ports([p["pid"] for p in found])
    repos, tasks = _repos(conn), _worktree_tasks(conn)
    groups: dict[str, dict] = {}
    for p in found:
        folder = where.get(p["pid"]) or ""
        group = groups.setdefault(folder, {"folder": folder, "project": _project_of(folder, repos),
                                           "task": _inside(folder, tasks), "processes": []})
        program, _, rest = p["command"].partition(" ")
        group["processes"].append({"pid": p["pid"], "command": f"{program.rsplit('/', 1)[-1]} {rest}".strip(), "cpu": p["cpu"], "memory": p["memory"],
                                   "seconds": p["seconds"], "ports": sorted(listening.get(p["pid"], []))})
    for group in groups.values():
        group["processes"].sort(key=lambda p: p["pid"])
        group["cpu"] = sum(p["cpu"] for p in group["processes"])
        group["memory"] = sum(p["memory"] for p in group["processes"])
        group["count"] = len(group["processes"])
    return sorted(groups.values(), key=lambda g: -g["memory"])


def _repos(conn) -> list[tuple[str, str]]:
    if conn is None:
        return []
    return [(os.path.realpath(row["path"]), row["name"]) for row in conn.execute(
        "SELECT r.path, p.name FROM repos r JOIN projects p ON p.id = r.project_id ORDER BY length(r.path) DESC")]


def _worktree_tasks(conn) -> list[tuple[str, dict]]:
    """The working folders of runs, each with its task: a program someone
    started there by hand belongs to that task, though no agent started it."""
    if conn is None:
        return []
    return [(os.path.realpath(row["worktree"]), {"task_id": row["task_id"], "ref": f"{row['key']}-{row['number']}",
                                                 "title": row["title"]})
            for row in conn.execute(
                "SELECT r.worktree, t.id AS task_id, t.title, t.number, p.key FROM runs r "
                "JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
                "WHERE r.worktree IS NOT NULL AND r.worktree != '' ORDER BY r.id DESC")]


def _inside(folder: str, places: list[tuple[str, object]]):
    return next((what for path, what in places if folder == path or folder.startswith(path + "/")), None)


def _project_of(folder: str, repos: list[tuple[str, str]]) -> str | None:
    return _inside(folder, repos)


def stop_own(pid: int | None = None, folder: str | None = None, everything: bool = False) -> int:
    """Stop development programs no agent started: one by `pid`, all that run
    in `folder`, or every one listed (`everything`). Only what `own` lists at
    that moment can be named."""
    def current() -> set[int]:
        return {p["pid"] for group in own() for p in group["processes"]
                if everything or (pid is not None and p["pid"] == pid)
                or (folder is not None and group["folder"] == folder)}
    return _end(current)
