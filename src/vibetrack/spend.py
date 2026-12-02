"""Where the subscription goes: runs by agent and model, and what was wasted.

`cost_usd` is what `claude` reports for a run at API prices. On a subscription
nothing is billed per run, but it is the best measure there is of how much of
the usage windows a run took, so the Usage page compares runs by it.
"""

from vibetrack import db, router, settings, taskqueue, usage

DAY = 24 * 3600
# Run endings that bought nothing: work cut off and done again, or stopped.
WASTE = ("interrupted", "cancelled", "limited")


def _rows(conn, query: str, since: int) -> list[dict]:
    return [dict(r) for r in conn.execute(query, (since,)).fetchall()]


def summary(conn, now: int | None = None, days: int = 1) -> dict:
    now = db.now() if now is None else now
    since = now - days * DAY
    total = conn.execute(
        "SELECT count(*) AS runs, round(coalesce(sum(cost_usd), 0), 2) AS cost FROM runs WHERE queued_at > ?",
        (since,)).fetchone()
    by_agent = _rows(conn, (
        # a run without an agent row is one whose agent was deleted since
        "SELECT coalesce(a.name, r.deleted_agent || ' (deleted)', 'Deleted agent') AS name, count(*) AS runs, "
        "round(coalesce(sum(r.cost_usd), 0), 2) AS cost FROM runs r LEFT JOIN agents a ON a.id = r.agent_id "
        "WHERE r.queued_at > ? GROUP BY 1 ORDER BY cost DESC, runs DESC"), since)
    by_model = _rows(conn, (
        "SELECT coalesce(model, 'default') AS name, count(*) AS runs, "
        "round(coalesce(sum(cost_usd), 0), 2) AS cost FROM runs WHERE queued_at > ? "
        "GROUP BY coalesce(model, 'default') ORDER BY cost DESC, runs DESC"), since)
    marks = ",".join("?" * len(WASTE))
    waste = conn.execute(
        f"SELECT count(*) AS runs, round(coalesce(sum(cost_usd), 0), 2) AS cost FROM runs "
        f"WHERE queued_at > ? AND (status IN ({marks}) OR trigger = 'retry')", (since, *WASTE)).fetchone()
    top_tasks = _rows(conn, (
        "SELECT t.id, p.key, t.number, t.title, count(*) AS runs, round(coalesce(sum(r.cost_usd), 0), 2) AS cost "
        "FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
        "WHERE r.queued_at > ? GROUP BY t.id ORDER BY cost DESC, runs DESC LIMIT 5"), since)
    for group in (by_agent, by_model, top_tasks):
        for row in group:
            row["share"] = round(100 * row["cost"] / total["cost"]) if total["cost"] else 0
    return {
        "days": days, "runs": total["runs"], "cost": total["cost"],
        "by_agent": by_agent, "by_model": by_model, "top_tasks": top_tasks,
        "waste": {"runs": waste["runs"], "cost": waste["cost"],
                  "share": round(100 * waste["runs"] / total["runs"]) if total["runs"] else 0},
        "opus_share": router.opus_share(conn, now),
    }


def page(conn, now: int | None = None) -> dict:
    """Everything the Usage page shows."""
    now = db.now() if now is None else now
    values = {key: settings.lookup(key) for key in ("workers", "opus_share", "limit_batch", "pause_at_week")}
    return {
        "usage": usage.load(conn),
        "forecast": usage.forecast(conn, now=now),
        "week_pause": taskqueue.week_pause(conn, now),
        "profile": settings.current_profile(),
        "profiles": settings.PROFILES,
        "values": {k: v[0] for k, v in values.items()},
        "from_env": [k for k, v in values.items() if v[1] == "env"],
        "settings": settings.SETTINGS,
        "running_workers": int(db.get_meta(conn, taskqueue.WORKERS_KEY) or settings.workers()),
        "day": summary(conn, now, 1),
        "week": summary(conn, now, 7),
    }
