"""Command line: projects, tasks, runs and the scheduler daemon."""

import argparse
import os
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from vibetrack import (
    agents, attachments, db, housekeeping, launchd, mcp_register, mergequeue, paths, restart, runchanges, runner, scheduler,
    session, settings, store, taskqueue, updates,
)

HEARTBEAT_STALE_SEC = 90


def web_url() -> str:
    return f"http://127.0.0.1:{paths.web_port()}"


def login_url() -> str:
    """The link that logs a browser in to the dashboard (see `session.py`)."""
    return session.login_url(paths.web_port())


def fmt_time(epoch: int | None) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M") if epoch else "-"


def table(rows: list[tuple], headers: tuple) -> None:
    rows = [tuple("" if c is None else str(c) for c in row) for row in rows]
    widths = [max([len(h), *(len(r[i]) for r in rows)]) for i, h in enumerate(headers)]
    for row in [headers, *rows]:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())


def find_project(conn, key: str):
    row = conn.execute("SELECT * FROM projects WHERE key = ?", (key.upper(),)).fetchone()
    if row is None:
        sys.exit(f"no project with key {key.upper()!r} (see: vibetrack project list)")
    return row


def repo_arg(value: str) -> tuple[str, str | None]:
    """`PATH` or `label=PATH`. The part before `=` is a label only when it has
    no `/` and the rest is an existing directory, so a path that contains `=`
    keeps working."""
    label, sep, rest = value.partition("=")
    if sep and label and "/" not in label and rest and Path(rest).expanduser().is_dir():
        return rest, label
    return value, None


def cmd_project_add(args) -> None:
    conn = db.connect()
    key = args.key or store.suggest_key(args.name)
    repos = [repo_arg(value) for value in args.repo]
    try:
        project_id = store.create_project(
            conn, args.name, key, [path for path, _ in repos], [label for _, label in repos]
        )
    except store.KeyTaken as exc:
        sys.exit(f"{exc}, pass another with --key")
    except store.Invalid as exc:
        sys.exit(str(exc))
    project = store.get_project(conn, project_id)
    count = conn.execute("SELECT count(*) FROM repos WHERE project_id = ?", (project_id,)).fetchone()[0]
    print(f"project {project['key']} created with {count} repo(s)")


def cmd_project_list(args) -> None:
    conn = db.connect()
    rows = conn.execute(
        "SELECT p.key, p.name, group_concat("
        "CASE WHEN r.label IS NULL THEN r.path ELSE r.label || '=' || r.path END, ', ') AS repos "
        "FROM projects p LEFT JOIN repos r ON r.project_id = p.id GROUP BY p.id ORDER BY p.key"
    ).fetchall()
    table([(r["key"], r["name"], r["repos"]) for r in rows], ("KEY", "NAME", "REPOS"))


def cmd_task_add(args) -> None:
    conn = db.connect()
    project = find_project(conn, args.project)
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    try:
        agent_id = store.find_agent(conn, args.agent)["id"] if args.agent else None
        task_id = store.create_task(
            conn,
            project["id"],
            args.title,
            prompt,
            schedule=args.schedule,
            model=args.model,
            allowed_tools=args.allowed_tools,
            timeout_sec=args.timeout,
            agent_id=agent_id,
        )
    except store.Invalid as exc:
        sys.exit(str(exc))
    next_run_at = store.get_task(conn, task_id)["next_run_at"]
    line = f"task {store.ref_of(conn, task_id)} created"
    if next_run_at:
        line += f", first run {fmt_time(next_run_at)}"
    print(line)


def cmd_task_list(args) -> None:
    conn = db.connect()
    rows = conn.execute(
        "SELECT t.*, p.key, "
        "(SELECT status FROM runs WHERE task_id = t.id ORDER BY id DESC LIMIT 1) AS last_status, "
        "(SELECT started_at FROM runs WHERE task_id = t.id ORDER BY id DESC LIMIT 1) AS last_at "
        "FROM tasks t JOIN projects p ON p.id = t.project_id ORDER BY t.kind DESC, t.id"
    ).fetchall()
    table(
        [
            (
                store.ref_text(r["key"], r["number"]),
                r["kind"],
                r["title"][:40],
                (r["schedule"] or "-") + ("" if r["enabled"] else " (off)"),
                fmt_time(r["next_run_at"]),
                r["last_status"] or (r["status"] if r["kind"] == "once" else "-"),
                fmt_time(r["last_at"]),
            )
            for r in rows
        ],
        ("ID", "KIND", "TITLE", "SCHEDULE", "NEXT RUN", "STATE", "LAST RUN"),
    )


def cmd_agent_list(args) -> None:
    conn = db.connect()
    modes = {key: label for key, label, _ in store.access.MODES}
    table(
        [
            (
                a["name"] + (" (default)" if a["is_default"] else ""),
                a["role"],
                a["model"] or "-",
                a["effort"] or "-",
                modes.get(a["permission_mode"], a["permission_mode"]),
                " ".join(filter(None, [a["allowed_tools"], "browser" if a["use_browser"] else None])) or "-",
                str(agents.max_parallel(a)),
            )
            for a in agents.all_agents(conn)
        ],
        ("NAME", "ROLE", "MODEL", "EFFORT", "ACCESS", "ALLOWED", "AT ONCE"),
    )


def task_id_arg(value: str) -> int:
    """Accepts `12` (the global task id) or `KEY-12` (task 12 of project KEY)."""
    conn = db.connect()
    try:
        return store.resolve_ref(conn, value)[0]
    except store.Invalid as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    finally:
        conn.close()


def cmd_run(args) -> None:
    conn = db.connect()
    try:
        run_id = store.run_now(conn, args.task)
    except store.Invalid as exc:
        sys.exit(str(exc))
    print(f"run {run_id} queued; the daemon picks it up within {scheduler.TICK_SEC}s")


def cmd_stop(args) -> None:
    """Stop a queued or running run; works from any process, the daemon
    records the end (see `runner.cancel_run`)."""
    conn = db.connect()
    target = args.target.strip()
    if target.isdecimal():
        run_id = int(target)
    else:
        key, _, number = target.rpartition("-")
        if not key or not number.isdecimal():
            sys.exit(f"{target!r} is neither a run id (12) nor a task (KEY-12)")
        try:
            task_id, _ = store.resolve_ref(conn, target)
        except store.Invalid as exc:
            sys.exit(f"{exc} (see: vibetrack task list)")
        row = conn.execute(
            "SELECT id FROM runs WHERE task_id = ? AND status IN ('queued', 'running') ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            sys.exit(f"{target.upper()} has no queued or running run to stop")
        run_id = row["id"]
    try:
        status = runner.cancel_run(conn, run_id)
    except store.Invalid as exc:
        sys.exit(str(exc))
    if status == "cancelled":
        print(f"run {run_id} stopped")
    elif status == "stopping":
        print(f"run {run_id}: stop requested; the process is exiting (check: vibetrack show {run_id})")
    else:
        print(f"run {run_id} had already ended ({status}) before it could be stopped")


def cmd_runs(args) -> None:
    conn = db.connect()
    where, params = ("WHERE r.task_id = ?", (args.task,)) if args.task else ("", ())
    rows = conn.execute(
        "SELECT r.*, p.key, t.number FROM runs r JOIN tasks t ON t.id = r.task_id "
        f"JOIN projects p ON p.id = t.project_id {where} ORDER BY r.id DESC LIMIT ?",
        (*params, args.limit),
    ).fetchall()
    table(
        [
            (
                r["id"],
                store.ref_text(r["key"], r["number"]),
                r["trigger"],
                r["attempt"],
                r["status"],
                fmt_time(r["started_at"]),
                f"{r['finished_at'] - r['started_at']}s" if r["finished_at"] and r["started_at"] else "-",
                (r["summary"] or r["error"] or "").replace("\n", " ")[:60],
            )
            for r in rows
        ],
        ("RUN", "TASK", "TRIGGER", "TRY", "STATUS", "STARTED", "TOOK", "RESULT"),
    )


MERGE_FINAL = ("merged", "failed", "cancelled", "reverted")


def cmd_merge(args) -> None:
    """Accept a task's changes from the terminal: the same merge queue as the
    dashboard's Accept button (no git runs here; the daemon merges). Without a
    task, shows the queue."""
    conn = db.connect()
    if args.task is None:
        show_merge_queue(conn)
        return
    try:
        found = mergequeue.enqueue(conn, args.task, "cli")
    except store.Invalid as exc:
        sys.exit(str(exc))
    ref = store.ref_of(conn, args.task)
    print(f"{ref} is in the merge queue ({mergequeue.ordinal(found['position'] or 1)}); "
          f"the daemon merges it within {scheduler.TICK_SEC}s" + ("" if found["new"] else " (it was queued already)"))
    if not args.wait:
        return
    last = None
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        item = mergequeue.get_item(conn, found["id"])
        text = mergequeue.describe(conn, item)
        if text != last:
            print(text, flush=True)
            last = text
        if item["status"] in MERGE_FINAL:
            if item["status"] != "merged":  # a script that waits must not take it for merged
                sys.exit(item["reason"] or f"the merge was {item['status']}")
            return
        time.sleep(1)
    sys.exit(f"still in the merge queue after {args.timeout}s; it carries on in the daemon")


def show_merge_queue(conn) -> None:
    found = mergequeue.overview(conn)
    rows = found["active"] + found["failed"]
    if not rows:
        print("the merge queue is empty")
        return
    table([(i["ref"], i["text"], (i["reason"] or "")[:70]) for i in rows], ("TASK", "STATE", "WHY"))


def cmd_show(args) -> None:
    conn = db.connect()
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (args.run,)).fetchone()
    if run is None:
        sys.exit(f"no run {args.run}")
    for field in ("status", "trigger", "attempt", "exit_code", "session_id", "log_path"):
        print(f"{field + ':':12} {run[field]}")
    print(f"{'started:':12} {fmt_time(run['started_at'])}")
    print(f"{'finished:':12} {fmt_time(run['finished_at'])}")
    if run["session_id"]:
        print(f"{'resume:':12} claude --resume {run['session_id']}")
    for field in ("summary", "error"):
        if run[field]:
            print(f"\n{field}:\n{run[field]}")
    if run["branch"]:
        print_changes(conn, run)


def print_changes(conn, run) -> None:
    """What the run changed in its worktree, as `git diff --stat` does."""
    found = runchanges.inspect(conn, run)
    print(f"\nbranch:      {run['branch']} (from {(run['base_commit'] or '')[:12]})")
    changes = found["changes"]
    if changes is None:
        print(f"changes:     cannot be read: {found['error']}")
        return
    if changes.empty:
        print("changes:     none, the agent did not change any file")
        return
    print(f"changes:     {changes.count} file(s), +{changes.added} -{changes.deleted}")
    for f in changes.files:
        print(f"  {'bin' if f.binary else f'+{f.added} -{f.deleted}':>12}  {f.path}")
    if changes.count > len(changes.files):
        print(f"  ... and {changes.count - len(changes.files)} more")
    if changes.too_big:
        print(f"the diff is too large to show: open the branch {run['branch']}")


def cmd_daemon(args) -> int:
    db.refuse_agent_run("daemon")
    daemon = scheduler.Daemon()
    if args.no_web:
        return daemon.run_forever()
    from vibetrack.web import server

    return server.run_daemon_with_web(daemon)


def cmd_web(args) -> int:
    from vibetrack.web import server

    return server.run_web_only()


def active_runs(conn) -> list:
    return conn.execute(
        "SELECT r.id, r.status, t.id AS task_id, t.title, p.key FROM runs r "
        "JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
        "WHERE r.status = 'running' ORDER BY r.id"
    ).fetchall()


def before_restart(args) -> None:
    """Restarting the scheduler cuts off the agents that are working. They
    continue automatically afterwards; --wait lets them finish first."""
    conn = db.connect()
    try:
        running = active_runs(conn)
        if not running or not launchd.is_loaded():
            return
        names = ", ".join(f"{store.ref_text(r['key'], r['number'])} {r['title']}" for r in running)
        if not getattr(args, "wait", False):
            print(f"{len(running)} agent run(s) in progress: {names}")
            print("They are stopped now and continue in the same Claude session after the restart.")
            print("Use --wait to let them finish first.")
            return
        print(f"waiting for {len(running)} agent run(s) to finish: {names} (Ctrl+C to cancel)")
        while active_runs(conn):
            time.sleep(5)
    except KeyboardInterrupt:
        sys.exit("cancelled; the scheduler was not restarted")
    finally:
        conn.close()


def flag_suffix(args) -> str:
    return " --now" if getattr(args, "now", False) else " --wait" if getattr(args, "wait", False) else ""


def active_guard(conn, args, command: str) -> str:
    """What to do about the agents that are working when the daemon must
    restart: "go" (restart now: nobody to cut off, or --now), "wait" (the
    flag is set, the daemon restarts itself when they have finished) or
    "refused" (nothing was changed; the message says how to go on)."""
    active = restart.active_runs(conn)
    if not active:
        return "go"
    n = len(active)
    who = f"{n} agent{'s are' if n != 1 else ' is'} working: {restart.task_refs(active)}"
    if args.now:
        print(f"WARNING: {who}. --now interrupts them; each continues in a new run of the same "
              "Claude session, but the work of this run so far is lost.")
        return "go"
    if args.wait:
        restart.request_soft(conn, command + " --wait")
        print(f"{who}.")
        print(f"restart pending: new runs do not start, and the daemon restarts by itself when "
              f"{restart.plural(restart.running_count(conn), 'run')} finish (see: vibetrack status)")
        return "wait"
    print(f"{who}. Restart with --wait (after they finish) or --now (interrupts them)", file=sys.stderr)
    print("nothing was restarted", file=sys.stderr)
    return "refused"


def print_where() -> None:
    print(f"data: {paths.home()}")
    print(f"dashboard: {login_url()}")
    print("open it in your browser with: vibetrack open (the link logs this browser in; keep it private)")


def register_mcp() -> None:
    if mcp_register.is_current() is True:
        print(f"MCP server already registered in Claude Code as {mcp_register.NAME!r}, nothing changed")
        return
    try:
        mcp_register.install()
        print(f"MCP server registered in Claude Code (user scope) as {mcp_register.NAME!r}")
    except mcp_register.RegisterError as exc:
        print(f"MCP server not registered ({exc}); run: vibetrack mcp-install")


def cmd_install(args) -> int:
    db.refuse_agent_run("install")
    conn = db.connect(adopt=True)
    if runner.find_claude() is None:
        conn.close()
        sys.exit("claude CLI not found; install Claude Code first")
    try:
        loaded = launchd.is_loaded()
        running = loaded and restart.daemon_alive(conn)
        plist_changed = launchd.plist_differs()
        old_code = running and restart.code_is_old(conn)
        if running and not plist_changed and not old_code:
            print(f"already installed, nothing changed: the daemon is running ({launchd.plist_path()})")
        else:
            if running:
                outcome = active_guard(conn, args, "install")
                if outcome == "refused":
                    return 1
                if outcome == "wait":
                    if plist_changed:
                        print("the LaunchAgent plist differs from what install would write (Python path or "
                              "environment); it is not touched now. Run vibetrack install again when no "
                              "agent is working to apply it. The daemon restarts with the new code.")
                    register_mcp()
                    return 0
            restart.note_request(conn, "install" + flag_suffix(args))
            try:
                path = launchd.install()
            except launchd.InstallError as exc:
                sys.exit(str(exc))
            print(f"daemon installed and started: {path}")
        register_mcp()
        print_where()
        return 0
    finally:
        conn.close()


def cmd_restart(args) -> int:
    """Restart the daemon (new code) without cutting off the agents that work."""
    db.refuse_agent_run("restart")
    conn = db.connect()
    try:
        if not launchd.is_loaded():
            sys.exit("the daemon is not installed in launchd; start it with: vibetrack install")
        if restart.daemon_alive(conn):
            outcome = active_guard(conn, args, "restart")
            if outcome == "refused":
                return 1
            if outcome == "wait":
                return 0
        restart.note_request(conn, "restart" + flag_suffix(args))
        try:
            launchd.kickstart()
        except launchd.InstallError as exc:
            sys.exit(str(exc))
        print("daemon restarted")
        return 0
    finally:
        conn.close()


def cmd_uninstall(args) -> None:
    db.refuse_agent_run("uninstall")
    before_restart(args)
    try:
        was_loaded = launchd.uninstall()
    except launchd.InstallError as exc:
        sys.exit(str(exc))
    print("daemon stopped and removed" if was_loaded else "daemon was not installed")
    try:
        removed = mcp_register.uninstall()
        print("MCP server removed from Claude Code" if removed else "MCP server was not registered")
    except mcp_register.RegisterError as exc:
        print(f"MCP server not removed ({exc}); run: vibetrack mcp-uninstall")
    print(f"your data is kept in {paths.home()}")


def cmd_mcp(args) -> None:
    from vibetrack import mcp_server

    # Started inside an agent's run, this is how the agent writes comments and hands in.
    db.allow_agent_writes()
    mcp_server.serve()


def cmd_mcp_install(args) -> None:
    try:
        mcp_register.install()
    except mcp_register.RegisterError as exc:
        sys.exit(str(exc))
    print(f"MCP server registered in Claude Code (user scope) as {mcp_register.NAME!r}")
    print("in any Claude Code session, try: what's on my VibeTrack list?")


def cmd_mcp_uninstall(args) -> None:
    try:
        removed = mcp_register.uninstall()
    except mcp_register.RegisterError as exc:
        sys.exit(str(exc))
    print("MCP server removed from Claude Code" if removed else "MCP server was not registered")


def dashboard_problem() -> str | None:
    """Why the dashboard would not open, in words the person can act on; None
    when it answers. `open` used to print the link whatever was behind it."""
    import socket
    import urllib.error
    import urllib.request
    port = paths.web_port()
    with socket.socket() as probe:
        probe.settimeout(1)
        other = probe.connect_ex(("127.0.0.1", port)) == 0
    if other:  # something listens there: is it VibeTrack?
        try:
            with urllib.request.urlopen(f"{web_url()}/healthz", timeout=3) as reply:
                if b'"ok"' in reply.read(200):
                    return None
        except (urllib.error.URLError, OSError, ValueError):
            pass
    if other:
        return (f"another program is using port {port}, so the dashboard cannot start there. See which one with:\n"
                f"  lsof -nP -iTCP:{port} -sTCP:LISTEN\n"
                f"Quit it and run: uv run vibetrack restart --now")
    if not launchd.is_loaded():
        return "VibeTrack is not started yet. Run: uv run vibetrack install"
    return (f"VibeTrack is installed but its dashboard does not answer. Run: uv run vibetrack restart --now\n"
            f"If it still does not open, the reason is at the end of {paths.daemon_log_path()}")


def cmd_open(args) -> None:
    """Log this computer's browser in to the dashboard and open it."""
    url = login_url()
    problem = None if args.no_browser else dashboard_problem()
    if problem is not None:
        print(f"The dashboard is not running: {problem}", file=sys.stderr)
        raise SystemExit(1)
    print(f"dashboard: {url}")
    print("this link logs a browser in to VibeTrack; do not share it")
    if args.no_browser:
        return
    if sys.platform == "darwin":
        subprocess.run(["open", url], check=False)
    else:
        webbrowser.open(url)


def cmd_secret(args) -> None:
    if not args.rotate:
        print(f"the dashboard login secret is kept in {paths.secret_path()} (readable by you only)")
        print("vibetrack open logs a browser in; vibetrack secret --rotate logs every browser out")
        return
    session.rotate()
    print("new secret written; every browser is logged out and old login links stop working")
    print(f"log in again with: vibetrack open  ({login_url()})")


def cmd_status(args) -> None:
    conn = db.connect(tolerate=True)
    heartbeat = int(db.get_meta(conn, "daemon_heartbeat") or 0)
    age = db.now() - heartbeat
    alive = heartbeat and age < HEARTBEAT_STALE_SEC
    print(f"home:      {paths.home()}")
    print(f"dashboard: {login_url() if args.link else web_url() + '  (vibetrack open, or status --link)'}")
    print(f"claude:    {runner.find_claude() or 'NOT FOUND'}")
    print(f"launchd:   {'loaded' if launchd.is_loaded() else 'not installed'} ({launchd.label()})")
    print(f"daemon:    {'alive' if alive else 'not running'}"
          + (f", last heartbeat {age}s ago" if heartbeat else "")
          + (", runs old code (vibetrack restart --wait)" if alive and restart.code_is_old(conn) else ""))
    drift = db.schema_drift(conn)
    failure = db.schema_failure(conn)
    print("schema:    " + (f"{db.user_version(conn)} migrations, as in the code" if not drift and not failure
                           else f"{failure} (the database is read-only; make the migration idempotent, "
                                "then vibetrack restart)" if failure
                           else f"MISMATCH: {db.drift_text(drift)}"))
    if conn.read_only_reason and not failure:
        print(f"           read-only: {conn.read_only_reason}")
    pending = restart.pending(conn)
    if pending:
        print(f"restart:   pending, waiting for {restart.plural(restart.running_count(conn), 'run')} "
              f"(asked by {restart.describe(pending)})")
    release = updates.available(conn)
    if release:
        print(f"update:    VibeTrack {release['version']} is available (vibetrack update)")
    registered = mcp_register.is_registered()
    print("mcp:       " + {True: "registered in Claude Code", False: "not registered (vibetrack mcp-install)",
                            None: "unknown"}[registered])
    active = conn.execute(
        "SELECT status, count(*) AS n FROM runs WHERE status IN ('queued', 'running') GROUP BY status"
    ).fetchall()
    print("active:    " + (", ".join(f"{r['n']} {r['status']}" for r in active) or "none"))
    used = housekeeping.storage(conn)
    size = attachments.size_label
    print(f"storage:   attachments {size(used['attachments'])}"
          f" ({size(used['attachments_closed'])} in closed tasks), logs {size(used['logs'])}")
    kept = {key: settings.days(key) for key in settings.SETTINGS}
    started = db.get_meta(conn, taskqueue.WORKERS_KEY)
    note = f"; the daemon runs with {started} until it restarts (vibetrack install)" if (
        started and int(started) != kept["workers"]) else ""
    print(f"workers:   {kept['workers']} run{'' if kept['workers'] == 1 else 's'} at once{note}  (vibetrack config workers)")
    print("keeping:   " + ", ".join(
        f"{label} {'forever' if kept[key] == 0 else str(kept[key]) + ' days'}"
        for key, label in (("log_days", "run logs"), ("attach_days", "attachments after a task closes"),
                           ("worktree_days", "unused run worktrees"))
    ) + "  (vibetrack config)")


def cmd_config(args) -> None:
    if args.key is None:
        for key, setting in settings.SETTINGS.items():
            value, source = settings.lookup(key)
            where = {"env": f"from ${setting.env}", "file": f"from {settings.path()}", "default": "default"}[source]
            print(f"{key:12} {value:>4}  ({where}) - {setting.help}")
        return
    if args.key not in settings.SETTINGS:
        sys.exit(f"unknown setting {args.key!r}; one of: {', '.join(settings.SETTINGS)}")
    if args.value is None:
        print(settings.days(args.key))
        return
    if args.value == "default":
        settings.save(args.key, None)
    else:
        number = settings.parse(args.key, args.value)
        if number is None:
            sys.exit(f"the value of {args.key} is {settings.SETTINGS[args.key].describe()}, or 'default'")
        settings.save(args.key, number)
    value, source = settings.lookup(args.key)
    print(f"{args.key} = {value}")
    env = settings.SETTINGS[args.key].env
    if source == "env":
        print(f"note: ${env} is set in this shell and wins over the file")
    if args.key == "workers":
        print("the daemon reads it when it starts: run `vibetrack install` to restart it now "
              "(runs in progress are interrupted and continue)")
    elif args.key == "update_check":
        print("the daemon reads it on its next tick; `vibetrack update --check` asks GitHub now")
    else:
        print("the daemon reads it at its next cleanup (within an hour)")


def print_release_status(conn, state: dict) -> None:
    release = updates.available(conn)
    checked = fmt_time(state.get("checked_at")) if state.get("checked_at") else "never"
    if state.get("error"):
        print(f"update check failed ({state['error']}), checked {checked}")
    if release:
        print(f"VibeTrack {release['version']} is available (you have {updates.about.current_version()}): "
              f"{release['url']}")
    elif not state.get("error"):
        print(f"VibeTrack {updates.about.current_version()} is the latest release (checked {checked})")


def cmd_update(args) -> int:
    """Check GitHub for a new release and install it (what **Update now** does)."""
    conn = db.connect()
    try:
        if args.apply:
            if not updates.VERSION_RE.fullmatch(args.apply):
                sys.exit(f"--apply takes a version such as 0.5.0, not {args.apply!r}")
            # Started by the dashboard, which has claimed the update already.
            state = updates.progress(conn) or {}
            if not (state.get("status") == "running" and state.get("to") == args.apply
                    and state.get("pid") in (None, os.getpid())):
                try:
                    updates.claim(conn, args.apply)
                except updates.UpdateError as exc:
                    sys.exit(str(exc))
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S} update to {args.apply} (pid {os.getpid()})", flush=True)
            final = updates.apply(conn, args.apply, log=lambda text: print(text, flush=True))
            return 0 if final.get("status") == "done" else 1
        state = updates.check(conn, force=True)
        print_release_status(conn, state)
        release = updates.available(conn)
        if args.check or release is None:
            return 1 if state.get("error") else 0
        reason = updates.preflight()
        if reason:
            print(f"cannot update automatically: {reason}", file=sys.stderr)
            print(f"update by hand: {updates.manual_steps()}", file=sys.stderr)
            return 1
        try:
            updates.claim(conn, release["version"])
        except updates.UpdateError as exc:
            sys.exit(str(exc))
        final = updates.apply(conn, release["version"])
        if final.get("status") != "done":
            return 1
        if restart.pending(conn):
            print("the daemon restarts with the new code as soon as no agent is working (see: vibetrack status)")
        return 0
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vibetrack", description=__doc__)
    from vibetrack import __version__

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    project = sub.add_parser("project", help="manage projects").add_subparsers(dest="sub", required=True)
    add = project.add_parser("add", help="create a project from one or more local repos")
    add.add_argument("name")
    add.add_argument("--repo", action="append", required=True,
                     help="path to a local repository, or label=PATH, e.g. backend=~/code/api (repeatable)")
    add.add_argument("--key", help="short id prefix, e.g. LAND")
    add.set_defaults(func=cmd_project_add)
    project.add_parser("list", help="list projects").set_defaults(func=cmd_project_list)

    task = sub.add_parser("task", help="manage tasks").add_subparsers(dest="sub", required=True)
    add = task.add_parser("add", help="create a task; with --schedule it becomes recurring")
    add.add_argument("--project", required=True, help="project key")
    add.add_argument("--title", required=True)
    add.add_argument("--prompt", required=True, help="what Claude should do; '-' reads stdin")
    add.add_argument("--schedule", help="'daily 09:00', 'weekdays 09:00', 'mon,thu 18:30', 'every 30m'")
    add.add_argument("--model", help="model alias or id for this task")
    add.add_argument("--allowed-tools", help="tools the unattended run may use, e.g. 'Read Bash(git *)'")
    add.add_argument("--timeout", type=int, default=None,
                     help="seconds before the run is killed (default: the project's limit, else 1800)")
    add.add_argument("--agent", help="agent name (default: the project's agent)")
    add.set_defaults(func=cmd_task_add)
    task.add_parser("list", help="list tasks").set_defaults(func=cmd_task_list)

    agent = sub.add_parser("agent", help="agents: who runs tasks and how").add_subparsers(dest="sub", required=True)
    agent.add_parser("list", help="list agents (edit them in the dashboard)").set_defaults(func=cmd_agent_list)

    run = sub.add_parser("run", help="queue a task to run now")
    run.add_argument("task", type=task_id_arg)
    run.set_defaults(func=cmd_run)

    stop = sub.add_parser("stop", help="stop a queued or running run (a run id, or a task like LAND-12)")
    stop.add_argument("target", help="run id, or TASK-KEY to stop that task's active run")
    stop.set_defaults(func=cmd_stop)

    merge = sub.add_parser("merge", help="accept a task's changes through the merge queue (no task: show the queue)")
    merge.add_argument("task", type=task_id_arg, nargs="?")
    merge.add_argument("--wait", action="store_true", help="wait until it is merged (or has failed)")
    merge.add_argument("--timeout", type=int, default=3600, help="seconds --wait waits at most (default 3600)")
    merge.set_defaults(func=cmd_merge)

    runs = sub.add_parser("runs", help="run history")
    runs.add_argument("task", type=task_id_arg, nargs="?")
    runs.add_argument("--limit", type=int, default=20)
    runs.set_defaults(func=cmd_runs)

    show = sub.add_parser("show", help="details of one run")
    show.add_argument("run", type=int)
    show.set_defaults(func=cmd_show)

    daemon = sub.add_parser("daemon", help="run the scheduler and the dashboard in the foreground")
    daemon.add_argument("--no-web", action="store_true", help="run the scheduler without the dashboard")
    daemon.set_defaults(func=cmd_daemon)
    sub.add_parser("web", help="run only the dashboard, without the scheduler (development)").set_defaults(func=cmd_web)
    install = sub.add_parser("install", help="start the scheduler at login (macOS LaunchAgent); "
                                             "does nothing when it is already installed and current")
    uninstall = sub.add_parser("uninstall", help="stop and remove the LaunchAgent")
    uninstall.add_argument("--wait", action="store_true",
                           help="let running agents finish before the scheduler stops")
    uninstall.set_defaults(func=cmd_uninstall)
    restart_cmd = sub.add_parser("restart", help="restart the scheduler (to run new code) without cutting off "
                                                 "the agents that are working")
    for command, func in ((install, cmd_install), (restart_cmd, cmd_restart)):
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--wait", action="store_true",
                          help="when agents are working: stop taking new runs and restart once they have finished")
        mode.add_argument("--now", action="store_true",
                          help="when agents are working: restart at once; their runs are interrupted and continue after")
        command.set_defaults(func=func)
    status = sub.add_parser("status", help="is the scheduler alive?")
    status.add_argument("--link", action="store_true", help="print the dashboard link that logs a browser in")
    status.set_defaults(func=cmd_status)
    config = sub.add_parser("config", help="how long run logs and attachments are kept")
    config.add_argument("key", nargs="?", help=", ".join(settings.SETTINGS))
    config.add_argument("value", nargs="?", help="days (0 keeps everything) or 'default'")
    config.set_defaults(func=cmd_config)
    update = sub.add_parser("update", help="install the latest VibeTrack release from GitHub "
                                           "(the daemon restarts once no agent is working)")
    update.add_argument("--check", action="store_true", help="only ask GitHub whether there is a new release")
    update.add_argument("--apply", metavar="VERSION", help=argparse.SUPPRESS)
    update.set_defaults(func=cmd_update)
    opener = sub.add_parser("open", help="open the dashboard in your browser, logged in")
    opener.add_argument("--no-browser", action="store_true", help="only print the link")
    opener.set_defaults(func=cmd_open)
    secret = sub.add_parser("secret", help="the dashboard login secret")
    secret.add_argument("--rotate", action="store_true",
                        help="replace it: every browser is logged out, old links stop working")
    secret.set_defaults(func=cmd_secret)
    sub.add_parser("mcp", help="run the MCP server on stdio (Claude Code starts it)").set_defaults(func=cmd_mcp)
    sub.add_parser("mcp-install", help="register the MCP server in Claude Code (user scope)").set_defaults(
        func=cmd_mcp_install)
    sub.add_parser("mcp-uninstall", help="remove the MCP server from Claude Code").set_defaults(
        func=cmd_mcp_uninstall)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Everything VibeTrack writes (database, logs, attachments, the secret)
    # is readable by the user only.
    paths.private_umask()
    args = build_parser().parse_args(argv)
    paths.secure_home()
    try:
        return args.func(args) or 0
    except (db.SchemaError, store.Invalid, settings.Unreadable) as exc:
        sys.exit(f"vibetrack: {exc}")
