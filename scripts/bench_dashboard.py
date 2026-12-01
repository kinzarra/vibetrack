"""Times the dashboard pages and one scheduler tick on made-up data.

    VIBETRACK_HOME=$(mktemp -d) uv run python scripts/bench_dashboard.py [runs] [tasks]

Defaults: 5000 runs and 500 tasks (a heavy user); `80 35` is the size of a
small live board. Never point it at the real `~/.vibetrack`: it writes there.
It prints, per page, the median of several requests in milliseconds, and for
the tick the statements that read a whole table (`EXPLAIN QUERY PLAN` says
SCAN) so a missing index shows up by name.
"""

import os
import random
import re
import sqlite3
import statistics
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from vibetrack import db, paths, scheduler, session, store, updates

PAGES = ["/", "/tasks", "/agents", "/projects", "/recurring", "/partials/home/attention",
         "/partials/home/working", "/partials/home/merge"]
REPEATS = 7


def refuse_live_home() -> None:
    home = Path(os.environ.get("VIBETRACK_HOME") or Path.home() / ".vibetrack").resolve()
    if home == (Path.home() / ".vibetrack").resolve():
        sys.exit("set VIBETRACK_HOME to a temporary folder")


def build(conn, runs: int, tasks: int) -> None:
    rng = random.Random(1)
    now = int(time.time())
    repo = paths.home().parent / (paths.home().name + "-repos")
    projects = []
    for number in range(5):
        folder = repo / f"p{number}"
        folder.mkdir(parents=True, exist_ok=True)
        pid = store.create_project(conn, f"Project {number}", f"PRJ{number}", [str(folder)])
        store.set_project_allow_no_git(conn, pid, True)
        projects.append(pid)
    agents = [store.create_agent(conn, f"Agent {n}", "role", color=n) for n in range(6)]
    statuses = ["done"] * 6 + ["canceled", "backlog", "todo", "todo", "in_progress", "review", "review"]
    ids = []
    for n in range(tasks):
        recurring = n % 8 == 0
        task = store.create_task(
            conn, projects[n % 5], f"Task {n}", f"Prompt {n}", schedule="every 1h" if recurring else None,
            agent_id=agents[n % 6], status="todo" if recurring else rng.choice(statuses))
        ids.append(task)
    task_rows = conn.execute("SELECT id, status, kind FROM tasks").fetchall()
    outcomes = ["ok", "ok", "ok", "ok", "failed", "timeout", "interrupted", "cancelled"]
    active_taken: set[int] = set()
    for n in range(runs):
        task = rng.choice(task_rows)
        started = now - rng.randint(0, 30 * 86400)
        status = rng.choice(outcomes)
        if task["status"] == "in_progress" and task["id"] not in active_taken and n % 50 == 0:
            status = "running"
            active_taken.add(task["id"])
            started = now - 120
        finished = None if status == "running" else started + rng.randint(30, 3000)
        conn.execute(
            "INSERT INTO runs (task_id, trigger, attempt, status, queued_at, started_at, finished_at, cost_usd, "
            "summary, agent_id, worktree, branch, outcome) VALUES (?, 'manual', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["id"], status, started - 5, started, finished, round(rng.random(), 2), f"summary {n}",
             agents[n % 6], f"/nonexistent/wt/{n}", f"vibetrack/x-{n}", "completed" if status == "ok" else None))
    for task in task_rows:
        for k in range(3):
            conn.execute("INSERT INTO comments (task_id, author, body, created_at, actor_id) VALUES (?, 'me', ?, ?, 1)",
                         (task["id"], f"comment {k}", now - rng.randint(0, 20 * 86400)))
    conn.commit()


def median_ms(call) -> float:
    call()
    times = []
    for _ in range(REPEATS):
        start = time.perf_counter()
        call()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


def shape(sql: str) -> str:
    """A statement without its values, so the same query asked again counts as one."""
    sql = re.sub(r"'[^']*'", "?", re.sub(r"\s+", " ", sql))
    return re.sub(r"\b\d+\b", "?", sql)


SMALL = ("projects", "agents", "actors", "repos", "meta", "users", "sqlite_master")


def scans(conn, statements: list[str]) -> dict[str, str]:
    """The statements that read a whole table (`EXPLAIN QUERY PLAN` says SCAN)."""
    found: dict[str, str] = {}
    for sql in dict.fromkeys(re.sub(r"\s+", " ", s) for s in statements):
        if not re.match(r"(SELECT|WITH)", sql, re.I):
            continue
        try:
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        except sqlite3.Error:
            continue
        for row in plan:
            hit = re.match(r"SCAN (\w+)", row[3])
            if hit and "USING" not in row[3] and "CONSTANT" not in row[3] and hit.group(1) not in SMALL:
                found.setdefault(f"{row[3]} [{sql[:60]}]", sql[:230])
    return found


def query_report(app, client, page: str) -> str:
    """How many statements a page runs, which one is repeated (an N+1) and which scan `runs`."""
    from vibetrack.web import app as web_app
    seen: list[str] = []
    real = web_app.get_conn

    def traced():
        for conn in real():
            conn.set_trace_callback(seen.append)
            yield conn
            conn.set_trace_callback(None)

    app.dependency_overrides[real] = traced
    try:
        client.get(page)
    finally:
        app.dependency_overrides.pop(real, None)
    probe = db.connect()
    full = "".join(f"; SCAN {t} <- {q}" for t, q in scans(probe, seen).items())
    probe.close()
    counts: dict[str, int] = {}
    for sql in seen:
        counts[shape(sql)] = counts.get(shape(sql), 0) + 1
    repeated = [(n, q[:90]) for q, n in counts.items() if n >= 5]
    return f"{len(seen)} statements" + "".join(f"; x{n} {q}" for n, q in repeated) + full


def pages(app_factory) -> dict[str, float]:
    base = "http://127.0.0.1:7878"
    app = app_factory(7878)
    client = TestClient(app, base_url=base, headers={"Origin": base})
    client.get(f"/login?t={session.secret()}", follow_redirects=False)
    out = {}
    for page in PAGES:
        response = client.get(page)
        out[page] = median_ms(lambda p=page: client.get(p)) if response.status_code == 200 else float("nan")
        print(f"   {page}: {query_report(app, client, page)}")
    return out


def tick(conn) -> tuple[float, list[str]]:
    """One scheduler tick, and the statements of it that scan a whole table."""
    updates.maybe_check_async = lambda: False  # no request to GitHub from a benchmark
    daemon = scheduler.Daemon(workers=2)
    daemon.dispatch = lambda run_id: None
    daemon.dispatch_merge = lambda c: None
    daemon.tick(conn)  # the first tick also does the hourly housekeeping
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    ms = median_ms(lambda: daemon.tick(conn))
    conn.set_trace_callback(None)
    found = scans(conn, statements)
    daemon.pool.shutdown(wait=False)
    daemon.merge_pool.shutdown(wait=False)
    return ms, [f"{table}  <-  {sql}" for table, sql in found.items()]


def main() -> None:
    refuse_live_home()
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    tasks = int(sys.argv[2]) if len(sys.argv) > 2 else 500
    from vibetrack.web.app import create_app
    conn = db.connect()
    started = time.perf_counter()
    build(conn, runs, tasks)
    print(f"{runs} runs, {tasks} tasks built in {time.perf_counter() - started:.1f} s")
    for page, ms in pages(create_app).items():
        print(f"{page:32} {ms:8.1f} ms")
    ms, scans = tick(conn)
    print(f"{'scheduler tick':32} {ms:8.1f} ms")
    for line in scans:
        print("  SCAN", line)


if __name__ == "__main__":
    main()
