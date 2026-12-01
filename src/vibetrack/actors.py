"""Actors: whoever a task can be assigned to.

An actor is an agent (kind 'agent': a row of `agents` points at it through
`agents.actor_id`, one to one, and its name follows the agent's) or a person
(kind 'human': someone who moves their tasks by hand; no run is ever started
for them). VibeTrack itself is the one actor of kind 'system': it signs what
the runner and the merge queue write. The board's owner is the first person,
made by the migration as 'You' (see db.py).

A comment points at its author (`comments.actor_id`): "a person wrote it" is
`actors.kind = 'human'`, "an agent wrote it" is `'agent'`. Comments, reviews
and escalations will point at actors too.

`tasks.assignee_id` is who a task is assigned to. NULL means "whoever runs
the project's tasks": the project's agent, else the default agent, as before
actors existed. Changing it goes through `store` (validation, `Invalid`).
"""

from vibetrack import db

KINDS = ("agent", "human", "system")
NAME_MAX = 60
CONTACT_MAX = 200
OWNER_KEY = "owner_actor_id"
SYSTEM_KEY = "system_actor_id"
SYSTEM_NAME = "VibeTrack"
OWNER_NAME = "You"
# The avatar color of a person: agents use their own color, people one shade.
HUMAN_CLS = "tag-human"


def get(conn, actor_id):
    if actor_id in (None, ""):
        return None
    return conn.execute("SELECT * FROM actors WHERE id = ?", (actor_id,)).fetchone()


def people(conn) -> list:
    """Every person, the owner first."""
    owner_id = owner_id_of(conn)
    return conn.execute(
        "SELECT * FROM actors WHERE kind = 'human' ORDER BY (id = ?) DESC, name COLLATE NOCASE, id",
        (owner_id if owner_id is not None else -1,),
    ).fetchall()


def owner_id_of(conn) -> int | None:
    try:
        return int(db.get_meta(conn, OWNER_KEY) or "")
    except ValueError:
        return None


def owner(conn):
    """The person who owns the board ('You' until renamed); the first person
    if the remembered one is gone."""
    row = get(conn, owner_id_of(conn))
    if row is not None and row["kind"] == "human":
        return row
    return conn.execute("SELECT * FROM actors WHERE kind = 'human' ORDER BY id LIMIT 1").fetchone()


def owner_id(conn) -> int:
    """The id of the board's owner, the author of what the user writes in the
    web UI. Call it inside a transaction when it may have to make one: a board
    without any person (their rows were removed by hand) gets 'You' again."""
    row = owner(conn)
    if row is not None:
        return row["id"]
    now = db.now()
    actor_id = conn.execute(
        "INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('human', ?, ?, ?)",
        (OWNER_NAME, now, now),
    ).lastrowid
    db.set_meta(conn, OWNER_KEY, str(actor_id))
    return actor_id


def system_id(conn) -> int:
    """The id of the system actor, the author of what VibeTrack writes itself
    (stopped runs, merge queue messages). Made here if the migration's is gone."""
    try:
        remembered = int(db.get_meta(conn, SYSTEM_KEY) or "")
    except ValueError:
        remembered = None
    row = get(conn, remembered)
    if row is None or row["kind"] != "system":
        row = conn.execute("SELECT * FROM actors WHERE kind = 'system' ORDER BY id LIMIT 1").fetchone()
    if row is not None:
        if row["id"] != remembered:
            db.set_meta(conn, SYSTEM_KEY, str(row["id"]))
        return row["id"]
    now = db.now()
    actor_id = conn.execute(
        "INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('system', ?, ?, ?)",
        (SYSTEM_NAME, now, now),
    ).lastrowid
    db.set_meta(conn, SYSTEM_KEY, str(actor_id))
    return actor_id


def of_agent(conn, agent_id) -> int | None:
    """The actor id of an agent, made now for an agent that has none (one
    inserted without `store.create_agent`). Call it inside a transaction."""
    if agent_id is None:
        return None
    agent = conn.execute("SELECT id, name, actor_id FROM agents WHERE id = ?", (agent_id,)).fetchone()
    if agent is None:
        return None
    if agent["actor_id"] is not None:
        return agent["actor_id"]
    now = db.now()
    actor_id = conn.execute(
        "INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('agent', ?, ?, ?)",
        (agent["name"], now, now),
    ).lastrowid
    conn.execute("UPDATE agents SET actor_id = ? WHERE id = ?", (actor_id, agent_id))
    return actor_id


def agent_of(conn, actor_id):
    """The agent behind an actor of kind 'agent', else None."""
    if actor_id is None:
        return None
    return conn.execute("SELECT * FROM agents WHERE actor_id = ?", (actor_id,)).fetchone()


def task_human(conn, task):
    """The person a task is assigned to, or None (an agent, or nobody)."""
    keys = task.keys() if hasattr(task, "keys") else ()
    actor_id = task["assignee_id"] if "assignee_id" in keys else None
    if actor_id is None:
        return None
    row = get(conn, actor_id)
    return row if row is not None and row["kind"] == "human" else None


def face(actor) -> dict | None:
    """Initial and color class of a person, for their avatar."""
    if actor is None:
        return None
    name = actor["name"] or "?"
    return {"name": name, "initial": name[:1].upper(), "cls": HUMAN_CLS, "human": True}


def human_note(person) -> str:
    """Why nothing runs a person's task: shown instead of Run, and as the
    error of everything that would start an agent."""
    return (f"This task is assigned to {person['name']}, a person: no agent runs it. "
            "Move it through the statuses by hand, or assign it to an agent to run it.")


def escalation(conn, task):
    """Who must hear that `task` is blocked: the `escalate_to` of the task's
    agent, else of its project, else the owner of the board. The first one
    that is set (and still exists) wins; None only on a board with nobody.
    A task assigned to a person has no agent: its project's, then the owner."""
    keys = task.keys() if hasattr(task, "keys") else ()
    agent_id = task["agent_id"] if "agent_id" in keys else None
    project_id = task["project_id"] if "project_id" in keys else None
    candidates = []
    if agent_id is None and project_id is not None and task_human(conn, task) is None:
        # a task that follows its project's agent (or the default one)
        row = conn.execute(
            "SELECT COALESCE(p.agent_id, (SELECT id FROM agents WHERE is_default = 1)) AS aid "
            "FROM projects p WHERE p.id = ?", (project_id,)).fetchone()
        agent_id = row["aid"] if row else None
    if agent_id is not None:
        row = conn.execute("SELECT escalate_to FROM agents WHERE id = ?", (agent_id,)).fetchone()
        candidates.append(row["escalate_to"] if row else None)
    if project_id is not None:
        row = conn.execute("SELECT escalate_to FROM projects WHERE id = ?", (project_id,)).fetchone()
        candidates.append(row["escalate_to"] if row else None)
    for actor_id in candidates:
        found = get(conn, actor_id)
        if found is not None:
            return found
    return owner(conn)
