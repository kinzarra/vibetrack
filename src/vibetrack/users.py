"""Users and what their role allows.

A user is someone who can log in to the dashboard (see `session.py`): a row of
`users` pointing at a 'human' actor (`users.actor_id`, one to one; comments
and actions of the user are attributed to that actor) and a role. Today there
is one user, the owner, made by the migration; the model already holds many.

Roles, from most to least: `owner`, `manager`, `member`, `viewer`. What a
role may do is a set of actions; `can(user, action)` asks, `require` raises
`Forbidden` (the dashboard answers 403). Only two actions exist so far:
`read` (every GET) and `write` (every POST). A viewer reads and changes
nothing; the other roles may do both for now.
"""

from vibetrack import actors, db

ROLES = ("owner", "manager", "member", "viewer")
READ = "read"
WRITE = "write"
PERMISSIONS = {
    "owner": frozenset({READ, WRITE}),
    "manager": frozenset({READ, WRITE}),
    "member": frozenset({READ, WRITE}),
    "viewer": frozenset({READ}),
}
NAME_MAX = 60
EMAIL_MAX = 200


class Forbidden(Exception):
    """The user's role does not allow the action."""


class Invalid(ValueError):
    """A user that cannot be made, with a message fit to show."""


def can(user, action: str) -> bool:
    """Whether `user` (a row or dict of `users`, or None) may do `action`.
    No user, a disabled user and an unknown role may do nothing."""
    if user is None or user["disabled_at"] is not None:
        return False
    return action in PERMISSIONS.get(user["role"], ())


def require(user, action: str) -> None:
    if not can(user, action):
        role = user["role"] if user is not None else "no user"
        raise Forbidden(f"your role ({role}) does not allow this")


def get(conn, user_id):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def owner(conn):
    """The user who owns the board, or None if there is none that can log in."""
    return conn.execute(
        "SELECT * FROM users WHERE role = 'owner' AND disabled_at IS NULL ORDER BY id LIMIT 1"
    ).fetchone()


def create(conn, actor_id: int, name: str, role: str, email: str | None = None) -> int:
    """A user for a person (a 'human' actor that is not a user yet)."""
    name = (name or "").strip()
    email = (email or "").strip() or None
    if role not in ROLES:
        raise Invalid(f"role must be one of: {', '.join(ROLES)}")
    if not name or len(name) > NAME_MAX:
        raise Invalid(f"name must be 1 to {NAME_MAX} characters")
    if email is not None and len(email) > EMAIL_MAX:
        raise Invalid(f"email is longer than {EMAIL_MAX} characters")
    with db.tx(conn):
        actor = actors.get(conn, actor_id)
        if actor is None or actor["kind"] != "human":
            raise Invalid("a user is a person: pick a human actor")
        if conn.execute("SELECT 1 FROM users WHERE actor_id = ?", (actor_id,)).fetchone():
            raise Invalid(f"{actor['name']} is a user already")
        return conn.execute(
            "INSERT INTO users (actor_id, name, email, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (actor_id, name, email, role, db.now()),
        ).lastrowid
