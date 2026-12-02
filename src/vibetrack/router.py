"""The "auto" model: VibeTrack picks the model of a run, and says why.

An agent or a task whose model is `auto` does not pass that word to `claude`:
`choose` turns it into a real alias before the run starts, from rules that are
cheap and visible (no model call):

  * planning an epic (the Product Owner) -> opus: one good plan saves many runs;
  * a task that failed or was blocked twice on a cheaper model -> one step up;
  * risky work (database migrations, schema, security, concurrency,
    architecture, a large refactor) -> opus;
  * text-only work (docs, README, copy, translations, release notes) -> haiku;
  * everything else -> sonnet.

Opus has a quota: when more than `opus_share` percent of the runs of the last
24 hours used it, a rule that would pick opus for risk picks sonnet instead
(planning and an escalation after failures keep opus). The choice and its
reason are recorded on the run (`runs.model`, `runs.model_reason`).
"""

import re

from vibetrack import db, settings

AUTO = "auto"
LADDER = ("haiku", "sonnet", "opus")
DEFAULT = "sonnet"
WINDOW_SEC = 24 * 3600

# Tasks are also written in Russian. The escaped words in the three patterns below are the Russian for the
# English ones beside them (migration, schema, security, architecture; documentation, typo, translation; code,
# function, test, bug, template, component).
RISKY = re.compile(
    r"\b(migrat\w*|schema|database|sqlite|postgres|security|secur\w*|auth\w*|permission\w*|"
    r"concurren\w*|race condition|deadlock|lock(ing|s)?|architect\w*|refactor\w*|redesign|"
    r"\u043c\u0438\u0433\u0440\u0430\u0446\w*|\u0441\u0445\u0435\u043c\w*|\u0431\u0430\u0437\w* \u0434\u0430\u043d\u043d\u044b\u0445|\u0431\u0435\u0437\u043e\u043f\u0430\u0441\u043d\w*|\u0430\u0432\u0442\u043e\u0440\u0438\u0437\w*|\u043f\u0440\u0430\u0432\w* \u0434\u043e\u0441\u0442\u0443\u043f\u0430|"
    r"\u0430\u0440\u0445\u0438\u0442\u0435\u043a\u0442\u0443\u0440\w*|\u0440\u0435\u0444\u0430\u043a\u0442\u043e\u0440\w*|\u0433\u043e\u043d\u043a\w*|\u0431\u043b\u043e\u043a\u0438\u0440\u043e\u0432\u043a\w*)\b",
    re.IGNORECASE,
)
TEXT_ONLY = re.compile(
    r"\b(readme|docs?|documentation|changelog|release notes|typo\w*|copy ?writ\w*|wording|"
    r"translat\w*|spelling|\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442\u0430\u0446\w*|\u043e\u043f\u0435\u0447\u0430\u0442\u043a\w*|\u043f\u0435\u0440\u0435\u0432\u043e\u0434\w*|\u0442\u0435\u043a\u0441\u0442\w*|\u0444\u043e\u0440\u043c\u0443\u043b\u0438\u0440\u043e\u0432\u043a\w*)\b",
    re.IGNORECASE,
)
CODE_HINT = re.compile(
    r"\b(code|function|endpoint|api|test\w*|bug|css|html|template|component|query|"
    r"\u043a\u043e\u0434\w*|\u0444\u0443\u043d\u043a\u0446\u0438\w*|\u0442\u0435\u0441\u0442\w*|\u0431\u0430\u0433\w*|\u0432\u0435\u0440\u0441\u0442\u043a\w*|\u0432\u0451\u0440\u0441\u0442\u043a\w*|\u0448\u0430\u0431\u043b\u043e\u043d\w*|\u043a\u043e\u043c\u043f\u043e\u043d\u0435\u043d\u0442\w*)\b",
    re.IGNORECASE,
)
LONG_PROMPT = 6000


def step_up(model: str) -> str:
    """The next model up the ladder (opus stays opus)."""
    return LADDER[min(LADDER.index(model) + 1, len(LADDER) - 1)] if model in LADDER else "opus"


def opus_share(conn, now: int | None = None) -> int:
    """Percent of the runs of the last 24 hours that ran on opus (0 if none)."""
    now = db.now() if now is None else now
    row = conn.execute(
        "SELECT count(*) AS n, sum(model = 'opus') AS opus FROM runs "
        "WHERE queued_at > ? AND model IS NOT NULL", (now - WINDOW_SEC,)
    ).fetchone()
    return round(100 * (row["opus"] or 0) / row["n"]) if row["n"] else 0


def failures_on(conn, task_id: int, before_run: int | None) -> list[str]:
    """The models of this task's earlier runs that failed or ended blocked,
    newest first."""
    rows = conn.execute(
        "SELECT model FROM runs WHERE task_id = ? AND id < ? AND model IS NOT NULL "
        "AND (status IN ('failed', 'timeout') OR (status = 'ok' AND outcome = 'blocked')) "
        "ORDER BY id DESC",
        (task_id, before_run if before_run is not None else 1 << 62),
    ).fetchall()
    return [r["model"] for r in rows]


def choose(conn, task, run=None, *, purpose: str | None = None, now: int | None = None) -> tuple[str, str]:
    """(model alias, reason) for a run of `task` whose model is `auto`."""
    if purpose == "plan":
        return "opus", "planning an epic: one good plan saves many runs"
    failed = failures_on(conn, task["id"], run["id"] if run is not None else None)
    if len(failed) >= 2:
        model = step_up(failed[0])
        return model, f"{len(failed)} earlier runs failed or were blocked (last on {failed[0]}): one step up"
    text = f"{task['title']}\n{task['prompt'] or ''}"
    risky = RISKY.search(text)
    if risky or len(task["prompt"] or "") > LONG_PROMPT:
        why = f"risky work ({risky.group(0).lower()})" if risky else "a long, detailed task"
        cap = settings.lookup("opus_share")[0]
        share = opus_share(conn, now)
        if cap < 100 and share >= cap:
            return DEFAULT, f"{why}, but opus already ran {share}% of today's runs (limit {cap}%)"
        return "opus", why
    if TEXT_ONLY.search(text) and not CODE_HINT.search(text):
        return "haiku", "text-only work (docs, copy)"
    return DEFAULT, "ordinary implementation"
