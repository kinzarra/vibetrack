"""Reviews: who looks at a task in Review, and what they said.

A task in Review has a reviewer: an actor (a person or an agent, see
actors.py). `tasks.reviewer_id` names it; without one the project's
(`projects.reviewer_id`) applies, and without that the owner of the board,
which is how Review worked before reviewers existed. The reviewer's verdict,
`approve` or `request_changes` with a text, is one row of `reviews`, the same
whether a person or an agent wrote it (`store.submit_review` is the only
writer). This module only reads; changes go through `store`.
"""

from vibetrack import actors, agents

APPROVE = "approve"
REQUEST_CHANGES = "request_changes"
VERDICTS = (APPROVE, REQUEST_CHANGES)
VERDICT_LABELS = {APPROVE: "Approved", REQUEST_CHANGES: "Changes requested"}
# The trigger of the run in which an agent reviewer looks at a task.
TRIGGER = "review"


def explicit(conn, task):
    """The reviewer somebody picked for the task or its project, or None
    when the owner reviews by default."""
    keys = task.keys()
    reviewer_id = task["reviewer_id"] if "reviewer_id" in keys else None
    if reviewer_id is None:
        row = conn.execute("SELECT reviewer_id FROM projects WHERE id = ?", (task["project_id"],)).fetchone()
        reviewer_id = row["reviewer_id"] if row else None
    return actors.get(conn, reviewer_id)


def reviewer_of(conn, task):
    """Who reviews the task: its reviewer, else its project's, else the owner."""
    return explicit(conn, task) or actors.owner(conn)


def agent_reviewer(conn, task):
    """The agent that reviews the task, or None (a person reviews it)."""
    reviewer = explicit(conn, task)
    if reviewer is None or reviewer["kind"] != "agent":
        return None
    return actors.agent_of(conn, reviewer["id"])


def history(conn, task_id: int) -> list:
    """The verdicts on a task, newest first, with the reviewer's current name
    (the name written with the verdict when the actor is gone)."""
    return conn.execute(
        "SELECT rv.*, COALESCE(ac.name, rv.reviewer_name) AS who, ac.kind AS who_kind, "
        "ag.color AS who_color, ag.icon AS who_icon, sr.agent_id AS sent_agent_id "
        "FROM reviews rv LEFT JOIN actors ac ON ac.id = rv.reviewer_id "
        "LEFT JOIN agents ag ON ag.actor_id = rv.reviewer_id "
        "LEFT JOIN runs sr ON sr.id = rv.sent_run_id "
        "WHERE rv.task_id = ? ORDER BY rv.id DESC", (task_id,),
    ).fetchall()


def face(row) -> dict:
    """The avatar of the reviewer of a `history` row."""
    name = row["who"] or "?"
    if row["who_kind"] == "agent":
        return agents.avatar(name, row["who_color"] or 0, row["who_icon"])
    return {"name": name, "initial": name[:1].upper(), "cls": actors.HUMAN_CLS, "human": True}


