"""Read-side of the Home dashboard.

Pure functions of a connection and a moment (`now`), so tests can pin time.
Every query is bounded: by a LIMIT, or by the last 14 days of runs. Day
boundaries are local midnights, like every other time the dashboard shows.
Nothing here writes to the database.
"""

from datetime import datetime, timedelta
from datetime import time as clock
from pathlib import Path

from vibetrack import (
    actors, agents, attachments, db, housekeeping, queries, repolock, restart, runner, settings, store, taskqueue,
    usage,
)
from vibetrack.web import views

DAY = 86400
WEEK = 7 * DAY
CHART_DAYS = 14
ATTENTION_SHOWN = 8
ATTENTION_LIMIT = 100
STALE_SEC = 30 * 60
STREAK = 3
RECENT_DONE = 6
UP_NEXT = 6
WORKING_LIMIT = 24
SUMMARY_CHARS = 320
REASON_CHARS = 140

# The chart's result groups, bottom of the stack first.
RESULTS = (
    ("done", "Done"),
    ("blocked", "Blocked"),
    ("failed", "Failed or timed out"),
    ("interrupted", "Interrupted"),
)

# Attention kinds, first shown first. A task in Blocked is stuck until someone
# answers, so it comes before everything else (even finished work waiting in
# Review, which carries its own run state: failed or timed out).
SEVERITY = ("blocked", "review", "scheduler", "schema", "restart", "limit", "repo", "streak", "failed", "stale", "paused")
STATE_PREFIX = {"blocked": "Blocked", "failed": "Failed", "timeout": "Timed out"}


# ------------------------------------------------------------ small helpers


def day_starts(now: int, days: int = CHART_DAYS) -> list[int]:
    """Local midnights of the last `days` days (oldest first), then the next
    midnight, so day i is [starts[i], starts[i + 1]). Computed per date, so a
    daylight saving change makes that day 23 or 25 hours long, not shifted."""
    today = datetime.fromtimestamp(now).date()
    dates = [today - timedelta(days=offset) for offset in range(days - 1, -2, -1)]
    return [int(datetime.combine(d, clock.min).timestamp()) for d in dates]


def day_index(starts: list[int], epoch: int | None) -> int | None:
    if epoch is None or epoch < starts[0] or epoch >= starts[-1]:
        return None
    for index in range(len(starts) - 1):
        if epoch < starts[index + 1]:
            return index
    return None


def result(status: str, outcome: str | None) -> str | None:
    """A finished run's group in the chart; None for an active run."""
    if status == "ok":
        return "blocked" if outcome == "blocked" else "done"
    if status in ("failed", "timeout"):
        return "failed"
    if status in ("interrupted", "limited"):  # cut off, and they continue
        return "interrupted"
    # `cancelled` is the user's decision, not a result of the agent: not charted.
    return None


def succeeded(run) -> bool:
    return run["status"] == "ok" and run["outcome"] != "blocked"


def hours_minutes(seconds: int | None) -> str:
    """`3h 12m`, `45m`, `0m`: agent time at a glance."""
    seconds = max(0, int(seconds or 0))
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def elapsed(seconds: int) -> str:
    """Minute precision, so a polled card does not change every second."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "<1m"
    return hours_minutes(seconds)


def first_line(text: str | None, limit: int = REASON_CHARS) -> str:
    _, text = runner.split_verdict(text)
    for line in (text or "").splitlines():
        line = line.strip().lstrip("#*->` ").replace("**", "").replace("`", "").strip()
        if line:
            return views.short(line, limit)[0]
    return ""


def percent(part: int, whole: int) -> int | None:
    return round(100 * part / whole) if whole else None


def delta(current, previous, unit: str = "", good_up: bool = True, fmt=None) -> dict | None:
    """A signed change against the previous 7 days; None when either side is unknown."""
    if current is None or previous is None:
        return None
    change = current - previous
    if change == 0:
        return {"text": "same as the 7 days before", "dir": "flat"}
    sign = "+" if change > 0 else "−"
    amount = fmt(abs(change)) if fmt else f"{abs(change)}{unit}"
    better = (change > 0) == good_up
    return {"text": f"{sign}{amount} vs the 7 days before", "dir": "up" if better else "down"}


# ------------------------------------------------------------ run window


def window_runs(conn, since: int) -> list:
    """Runs queued or finished since `since` (at most the last 14 days)."""
    return queries.window_runs(conn, since)


def chart(runs: list, starts: list[int]) -> dict:
    """Finished runs per local day by result, plus runs started per day."""
    days = []
    for index in range(len(starts) - 1):
        date = datetime.fromtimestamp(starts[index])
        days.append({
            "start": starts[index],
            "iso": date.strftime("%Y-%m-%d"),
            "label": f"{date:%a} {date.day} {date:%b}",
            "short": f"{date.day} {date:%b}",
            "today": index == len(starts) - 2,
            "started": 0,
            **{key: 0 for key, _ in RESULTS},
        })
    for run in runs:
        index = day_index(starts, run["queued_at"])
        if index is not None:
            days[index]["started"] += 1
        group = result(run["status"], run["outcome"])
        index = day_index(starts, run["finished_at"]) if group else None
        if index is not None:
            days[index][group] += 1
    for day in days:
        day["total"] = sum(day[key] for key, _ in RESULTS)
    return shape_chart(days)


def nice_ceiling(value: int) -> int:
    """The smallest of 1, 2, 5 × 10^n not below `value`, at least 2."""
    value = max(2, value)
    magnitude = 1
    while True:
        for step in (1, 2, 5):
            if step * magnitude >= value:
                return step * magnitude
        magnitude *= 10


PLOT_H = 120
BAR_W = 16
GAP = 2


def shape_chart(days: list[dict]) -> dict:
    """Geometry for the stacked columns: each day is its own small SVG with a
    viewBox of 24 × PLOT_H, so bars keep their shape at any width."""
    top = nice_ceiling(max((d["total"] for d in days), default=0))
    scale = PLOT_H / top
    for index, day in enumerate(days):
        segments, y = [], PLOT_H
        present = [(key, label) for key, label in RESULTS if day[key]]
        for position, (key, label) in enumerate(present):
            height = max(2.0, day[key] * scale - (GAP if position < len(present) - 1 else 0))
            y_top = y - height
            last = position == len(present) - 1
            segments.append({"key": key, "label": label, "value": day[key],
                             "path": bar_path(4, y_top, BAR_W, height, rounded=last)})
            y = y_top - GAP
        day["segments"] = segments
        # A date under every third column, counted back from today.
        day["axis"] = "Today" if day["today"] else (day["short"] if (len(days) - 1 - index) % 3 == 0 else "")
        parts = [f"{day[key]} {label.lower()}" for key, label in RESULTS if day[key]]
        day["tip"] = f"{day['label']}: " + (
            f"{day['total']} finished run{'' if day['total'] == 1 else 's'} ({', '.join(parts)})" if parts else "no runs"
        )
    totals = {key: sum(d[key] for d in days) for key, _ in RESULTS}
    total = sum(totals.values())
    busiest = max(days, key=lambda d: d["total"]) if days else None
    summary = (
        f"Runs per day over the last {len(days)} days: {total} finished, "
        + ", ".join(f"{totals[key]} {label.lower()}" for key, label in RESULTS)
        + (f". Busiest day {busiest['label']} with {busiest['total']}." if busiest and busiest["total"] else ".")
    )
    return {"days": days, "top": top, "half": f"{top / 2:g}", "totals": totals, "total": total,
            "summary": summary, "legend": [{"key": k, "label": name, "value": totals[k]} for k, name in RESULTS]}


def bar_path(x: float, y: float, w: float, h: float, rounded: bool) -> str:
    """A column segment; the top one gets 4px rounded corners, the base stays square."""
    r = min(4.0, h / 2, w / 2) if rounded else 0
    x, y, w, h = (round(v, 2) for v in (x, y, w, h))
    if not r:
        return f"M{x} {y}h{w}v{h}h{-w}z"
    return (f"M{x} {round(y + r, 2)}a{r} {r} 0 0 1 {r} {-r}h{round(w - 2 * r, 2)}"
            f"a{r} {r} 0 0 1 {r} {r}v{round(h - r, 2)}h{-w}z")


# ------------------------------------------------------------------ KPIs


def kpis(conn, now: int, runs: list, chart_data: dict, attention_count: int) -> dict:
    week, before = now - WEEK, now - 2 * WEEK
    done_now, done_before = queries.done_counts(conn, now, week, before)

    def finished(since, until):
        return [r for r in runs if r["finished_at"] is not None and since < r["finished_at"] <= until
                and r["status"] not in db.ACTIVE]

    this, last = finished(week, now), finished(before, week)
    rate_now = percent(sum(succeeded(r) for r in this), len(this))
    rate_before = percent(sum(succeeded(r) for r in last), len(last))
    time_now = sum(r["finished_at"] - r["started_at"] for r in this if r["started_at"])
    time_before = sum(r["finished_at"] - r["started_at"] for r in last if r["started_at"])
    days = chart_data["days"]
    today = days[-1]["started"] if days else 0
    started = [d["started"] for d in days]
    return {
        "done": done_now or 0,
        "done_delta": delta(done_now or 0, done_before or 0),
        "runs_today": today,
        "runs_daily": started,
        "runs_week": sum(started[-7:]),
        "rate": rate_now,
        "rate_delta": delta(rate_now, rate_before, " pts"),
        "finished": len(this),
        "time": hours_minutes(time_now),
        "time_delta": delta(time_now // 60, time_before // 60, fmt=lambda m: hours_minutes(m * 60)) if this or last else None,
        "attention": attention_count,
    }


# -------------------------------------------------------------- attention


def attention(conn, now: int, sched: dict) -> dict:
    """What is wrong or waiting for a person, most severe first."""
    items = []
    if not sched["alive"]:
        items.append({
            "kind": "scheduler", "at": sched["heartbeat"] or 0,
            "title": "Scheduler stopped", "reason": (
                "Recurring tasks and background runs wait until it starts again. "
                "Start it with vibetrack daemon, or vibetrack install to start it at login."),
            "href": None, "action": None,
        })
    items += schema_notice(conn)
    items += restart_notice(conn, sched)
    items += limit_notice(conn, now)
    items += blocked_tasks(conn)
    items += waiting_review(conn)
    items += missing_repos(conn)
    items += run_problems(conn)
    items += stale_in_progress(conn, now)
    items += paused(conn)
    # One row per task: the most severe reason wins.
    seen, unique = set(), []
    for item in sorted(items, key=lambda i: (SEVERITY.index(i["kind"]), -(i["at"] or 0))):
        key = item.get("task_id")
        if key is not None and key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return {"rows": unique, "shown": unique[:ATTENTION_SHOWN], "rest": unique[ATTENTION_SHOWN:],
            "count": len(unique), "blocked": sum(1 for i in unique if "escalate" in i)}


def task_item(row, kind: str, reason: str, at, action: str | None = None, run_id=None) -> dict:
    return {
        "kind": kind, "at": at, "task_id": row["tid"], "ref": store.ref_text(row["key"], row["tnum"]),
        "title": row["title"], "project": row["project_name"], "project_key": row["key"],
        "reason": reason,
        "href": f"/runs/{run_id}" if run_id and kind not in ("blocked", "review") else f"/tasks/{row['tid']}",
        "task_href": f"/tasks/{row['tid']}", "action": action, "run_id": run_id, "who": None, "state": None,
    }


def blocked_tasks(conn) -> list[dict]:
    """One-off tasks in Blocked: the agent said it cannot go on. Each shows
    who is stuck, why (the agent's own words) and who it is escalated to."""
    rows = queries.blocked_tasks(conn, ATTENTION_LIMIT)
    out = []
    for row in rows:
        info = views.blocked_info(conn, row)
        reason = first_line(row["blocked_reason"]) or "The agent could not finish and needs your input."
        item = task_item(row, "blocked", reason, row["updated_at"], "answer", row["rid"])
        item.update(
            who=(agents.avatar(row["agent_name"], row["agent_color"], row["agent_icon"]) if row["agent_name"]
                 else agents.avatar("Claude", 0)),
            state="blocked",
            escalate=({"name": info["to"]["name"], "kind": info["to"]["kind"], "face": info["face"]}
                      if info["to"] else None),
        )
        out.append(item)
    return out


def waiting_review(conn) -> list[dict]:
    """One-off tasks in Review: the agent finished (done, failed or timed out)
    and a person has to look. Each shows the agent and the result's first line."""
    rows = queries.waiting_review(conn, ATTENTION_LIMIT)
    out = []
    owner = actors.owner(conn)
    picked: dict = {}  # reviewer id -> actor: a project's reviewer is looked up once, not per task
    for row in rows:
        reviewer_id = row["task_reviewer"] if row["task_reviewer"] is not None else row["project_reviewer"]
        if reviewer_id not in picked:
            picked[reviewer_id] = actors.get(conn, reviewer_id) or owner  # as `reviews.reviewer_of`
        reviewer = picked[reviewer_id]
        if reviewer is not None and reviewer["kind"] == "human" and owner is not None and reviewer["id"] != owner["id"]:
            continue  # another person reviews it: not waiting for the owner
        if row["handed_in"] is not None or row["rid"] is None:
            # handed in by an interactive Claude Code session (MCP)
            state, who, text = "ok", agents.avatar("Claude", 0), first_line(row["handed_in"])
        else:
            state = views.run_state({"status": row["status"], "outcome": row["outcome"]})
            who = agents.avatar(row["agent_name"], row["agent_color"], row["agent_icon"])
            first = (row["error"], row["summary"]) if state in ("failed", "timeout") else (row["summary"], row["error"])
            text = first_line(first[0]) or first_line(first[1])
        prefix = STATE_PREFIX.get(state)
        reason = f"{prefix}: {text}" if prefix and text else (prefix or text or "The agent finished. Check the result.")
        item = task_item(row, "review", reason, row["updated_at"], "review", row["rid"])
        item.update(who=who, state=state)
        out.append(item)
    return out


def schema_notice(conn) -> list[dict]:
    """The database cannot be upgraded (a migration fails), or its applied
    migrations differ from this code's (see `db.schema_drift`)."""
    failure = db.schema_failure(conn)
    if failure:
        return [{"kind": "schema", "at": 0, "title": "Database migration fails",
                 "reason": f"{failure[0].upper()}{failure[1:]}. The database was left as it was: the scheduler is "
                           "not running and VibeTrack is read-only until the migration is fixed.",
                 "href": None, "action": None}]
    drift = db.schema_drift(conn)
    if not drift:
        return []
    text = db.drift_text(drift)
    return [{"kind": "schema", "at": 0, "title": "Database schema differs from the code",
             "reason": text[0].upper() + text[1:] + ".", "href": None, "action": None}]


def restart_notice(conn, sched: dict) -> list[dict]:
    """A restart waits for the agents, or the daemon runs older code than the
    files on disk (the button asks for a restart when the agents have finished)."""
    if not sched["alive"]:
        return []
    pending = restart.pending(conn)
    if pending is not None:
        return [{
            "kind": "restart", "at": pending.get("at") or 0, "title": "Restart pending",
            "reason": restart.waiting_text(conn) + ". New runs do not start until the daemon has restarted.",
            "href": None, "action": None,
        }]
    if restart.code_is_old(conn):
        return [{
            "kind": "restart", "at": 0, "title": "Daemon runs old code",
            "reason": "The files changed after the scheduler started. A restart loads them; "
                      "nothing is interrupted when it waits for the agents.",
            "href": None, "action": "restart",
        }]
    return []


def limit_notice(conn, now: int) -> list[dict]:
    """One block for the subscription's usage limit: the To do queue stopped
    because the last run hit it, and the tasks it stopped wait to continue
    (listed, with a button to continue now)."""
    pause = taskqueue.limit_pause(conn, now)
    rows = taskqueue.waiting(conn)
    if pause is None and not rows:
        return []
    ends = [taskqueue.run_limit_until(conn, row) for row in rows]
    until = pause["until"] if pause else min((e for e in ends if e > now), default=None)
    listed = [{"ref": store.ref_text(row["key"], row["number"]), "title": row["title"], "href": f"/tasks/{row['id']}"}
              for row in rows[:ATTENTION_SHOWN]]
    item = {
        "kind": "limit", "at": pause["at"] if pause else rows[0]["finished_at"],
        "until": until, "tasks": listed, "tasks_more": max(0, len(rows) - len(listed)),
        "href": f"/runs/{pause['run_id']}" if pause else f"/runs/{rows[0]['run_id']}",
        "action": "limit_continue" if until else None,
    }
    if not rows:
        item.update(title="Queue paused: usage limit", reason=(
            "The last run stopped on the Claude subscription's usage limit. Agents take To do again when it resets"))
        return [item]
    count = f"{len(rows)} task{'' if len(rows) == 1 else 's'}"
    if until:
        item["title"] = f"Subscription limit: {count} will continue at {views.clock_time(until, now)}"
        item["reason"] = ("Their work is kept in the worktrees. The same agents continue it by themselves, "
                          "a couple at a time. Press Continue now if the limit reset sooner or you switched "
                          "account. Resets")
    else:
        item["title"] = f"Subscription limit has reset: {count} continue{'s' if len(rows) == 1 else ''}"
        item["reason"] = "A couple start on every tick, as workers and folders are free."
    return [item]


def queue_next(conn, now: int) -> list[dict]:
    """The first tasks of the To do queue: the ones that can start, then the waiting ones."""
    planned = taskqueue.plan(conn, taskqueue.workers_now(conn), now)
    entries = sorted(planned["entries"], key=lambda e: (e["position"] is None, e["position"] or 0))[:UP_NEXT]
    if not entries:
        return []
    rows = queries.tasks_view(conn, [e["task_id"] for e in entries])
    out = []
    for entry in entries:
        t = rows.get(entry["task_id"])
        if t is None:
            continue
        out.append({
            "task": t, "ref": entry["ref"], "text": taskqueue.describe(entry), "ready": entry["position"] is not None,
            "face": views.assignee_face(t),
        })
    return out


def missing_repos(conn) -> list[dict]:
    rows = queries.all_repos(conn, 200)
    out = []
    for row in rows:
        if Path(row["path"]).is_dir():
            continue
        name = row["path"].rstrip("/").rsplit("/", 1)[-1] or row["path"]
        out.append({
            "kind": "repo", "at": 0, "title": f"Missing folder: {name}",
            "project": row["project_name"], "project_key": row["key"],
            "reason": f"{views.tilde(row['path'])} no longer exists. Runs in it will fail until you fix the path.",
            "href": f"/projects/{row['pid']}/edit", "action": None,
        })
    return out


def run_problems(conn) -> list[dict]:
    """Tasks whose latest finished run (interruptions aside) ended blocked,
    failed or timed out, and which nobody has run again since."""
    rows = queries.run_problems(conn, ATTENTION_LIMIT)
    out = []
    for row in rows:
        state = views.run_state({"status": row["status"], "outcome": row["outcome"]})
        text = first_line(row["error"]) if state != "blocked" else ""
        text = text or first_line(row["summary"]) or first_line(row["error"])
        if state == "blocked":
            out.append(task_item(row, "blocked", text or "The agent could not finish and needs your input.",
                                 row["finished_at"], "open", row["rid"]))
            continue
        label = "Timed out" if state == "timeout" else "Failed"
        kind = "failed"
        if row["kind"] == "recurring" and failing_streak(conn, row["tid"]):
            kind, label = "streak", f"Last {STREAK} runs failed"
        out.append(task_item(row, kind, f"{label}: {text}" if text else label, row["finished_at"], "run", row["rid"]))
    return out


def failing_streak(conn, task_id: int) -> bool:
    last = queries.last_finished_statuses(conn, task_id, STREAK)
    return len(last) == STREAK and all(r["status"] in ("failed", "timeout") for r in last)


def stale_in_progress(conn, now: int) -> list[dict]:
    """One-off tasks In progress that nobody is working on: no active run and
    no interactive Claude session holding them, for more than 30 minutes. A
    session recorded by one of the task's own background runs has ended."""
    rows = queries.stale_in_progress(conn, now - STALE_SEC, ATTENTION_LIMIT)
    # Run starts its agent now (moving a card to In progress does that since
    # the queue; tasks left here from before it, or after a run ended, need a hand).
    return [task_item(row, "stale", "In progress, but nobody is working on it.", row["since"], "start")
            for row in rows]


def paused(conn) -> list[dict]:
    rows = queries.paused_recurring(conn, ATTENTION_LIMIT)
    return [task_item(row, "paused", "Turned off: it does not run on its schedule.", row["updated_at"], "open")
            for row in rows]


# ------------------------------------------------------------ working now


def working(conn, now: int) -> dict:
    rows = queries.working_runs(conn, WORKING_LIMIT)
    cards = []
    # Queued runs that wait for another run's repository say whose (repolock.py).
    blocked = repolock.waiting(conn) if any(run["status"] == "queued" for run in rows) else {}
    for run in rows:
        running = run["status"] == "running"
        since = run["started_at"] if running and run["started_at"] else run["queued_at"]
        cards.append({"run": run, "ref": store.ref_text(run["key"], run["tnum"]), "running": running,
                      "elapsed": elapsed(now - since), "waits": repolock.describe(blocked.get(run["id"]))})
    running = sum(c["running"] for c in cards)
    started = taskqueue.workers_now(conn)
    wanted = settings.workers()
    seen = usage.used_percent(conn, now)
    return {
        "cards": cards, "running": running, "queued": len(cards) - running, "usage": usage.load(conn),
        # Parallel runs spend the subscription's limit faster: say so on Home.
        "parallel": len(cards) if len(cards) >= 2 else 0,
        "usage_high": seen if seen is not None and seen >= taskqueue.THROTTLE_PERCENT else None,
        # `workers` changed in settings but the daemon has not restarted yet.
        "workers_pending": wanted if wanted != started else None,
        "workers": started,
    }


# --------------------------------------------------- recently done, up next


def recently_done(conn) -> list[dict]:
    rows = queries.recently_done_runs(conn, RECENT_DONE)
    out = []
    for run in rows:
        _, text = runner.split_verdict(run["summary"])
        out.append({
            "run": run, "ref": store.ref_text(run["key"], run["tnum"]),
            "summary": views.short(text, SUMMARY_CHARS)[0],
            "duration": views.duration(run["finished_at"] - run["started_at"]) if run["started_at"] and run["finished_at"] else "",
        })
    return out


def up_next(conn) -> list[dict]:
    """The next scheduled runs of enabled recurring tasks, and pending retries."""
    items = []
    for row in queries.upcoming(conn, "next_run_at", UP_NEXT):
        items.append({"at": row["next_run_at"], "retry": None, "task": row})
    for row in queries.upcoming(conn, "retry_at", UP_NEXT):
        items.append({"at": row["retry_at"], "retry": f"retry {row['retry_attempt']}/{runner.MAX_ATTEMPTS}",
                      "task": row})
    items.sort(key=lambda i: (i["at"], i["retry"] is None, i["task"]["id"]))
    for item in items:
        t = item["task"]
        item["ref"] = store.ref_text(t["key"], t["number"])
        item["face"] = agents.avatar(t["eff_agent_name"], t["eff_agent_color"], t["eff_agent_icon"]) \
            if t["eff_agent_name"] else None
    return items[:UP_NEXT]


# ------------------------------------------------------ projects and agents


def project_rows(conn, now: int, runs: list, starts: list[int]) -> list[dict]:
    week = now - WEEK
    rows = queries.project_week(conn, week, now)
    last = queries.project_last_runs(conn)
    per_day = {row["id"]: [0] * (len(starts) - 1) for row in rows}
    for run in runs:
        index = day_index(starts, run["queued_at"])
        if index is not None and run["project_id"] in per_day:
            per_day[run["project_id"]][index] += 1
    return [{
        "project": row, "open": row["open"], "in_progress": row["in_progress"], "done_week": row["done_week"],
        "last": last.get(row["id"]), "runs_daily": per_day[row["id"]],
        "runs": sum(per_day[row["id"]]),
    } for row in rows]


def agent_rows(conn, now: int, runs: list, live: dict) -> list[dict]:
    week = now - WEEK
    working_by_agent: dict = {}
    for card in live["cards"]:
        working_by_agent[card["run"]["agent_id"]] = working_by_agent.get(card["run"]["agent_id"], 0) + 1
    out = []
    for agent in agents.all_agents(conn)[:50]:
        mine = [r for r in runs if r["agent_id"] == agent["id"] and r["finished_at"] is not None
                and week < r["finished_at"] <= now and r["status"] not in db.ACTIVE]
        timed = [r["finished_at"] - r["started_at"] for r in mine if r["started_at"]]
        out.append({
            "agent": agent, "face": agents.face(agent), "runs": len(mine),
            "rate": percent(sum(succeeded(r) for r in mine), len(mine)),
            "avg": views.duration(sum(timed) // len(timed)) if timed else "",
            "working": working_by_agent.get(agent["id"], 0),
        })
    return out


# ---------------------------------------------------------------- the page


def summary_line(live: dict, attention_count: int, done: int) -> str:
    busy = live["running"]
    parts = [
        f"{busy} agent{'' if busy == 1 else 's'} working" if busy else "No agents working",
        f"{attention_count} need{'s' if attention_count == 1 else ''} you" if attention_count else "Nothing needs you",
        f"{done} done this week",
    ]
    return " · ".join(parts)


def home(conn, now: int, sched: dict | None = None) -> dict:
    """Everything the Home page shows, read in one transaction so the
    sections agree with each other."""
    sched = sched if sched is not None else views.scheduler_state(conn)
    starts = day_starts(now)
    with conn:
        queries.begin(conn)
        runs = window_runs(conn, min(starts[0], now - 2 * WEEK))
        chart_data = chart(runs, starts)
        attn = attention(conn, now, sched)
        live = working(conn, now)
        data = {
            "now": now,
            "attention": attn,
            "working": live,
            "chart": chart_data,
            "kpi": kpis(conn, now, runs, chart_data, attn["count"]),
            "recent": recently_done(conn),
            "up_next": up_next(conn),
            "queue_next": queue_next(conn, now),
            "queue_hold": taskqueue.held_waiting(conn),
            "projects": project_rows(conn, now, runs, starts),
            "agents": agent_rows(conn, now, runs, live),
        }
    data["summary"] = summary_line(live, attn["count"], data["kpi"]["done"])
    data["storage"] = storage(conn)
    return data


def storage(conn) -> dict | None:
    """The Storage card: what attachments and run logs take on disk."""
    try:
        used = housekeeping.storage(conn)
    except Exception:  # noqa: BLE001  (the page must open whatever the disk says)
        return None
    size = attachments.size_label
    return {
        "attachments": size(used["attachments"]),
        "closed": size(used["attachments_closed"]) if used["attachments_closed"] else None,
        "logs": size(used["logs"]),
        "attach_days": housekeeping.attach_days(),
        "log_days": housekeeping.log_days(),
    }
