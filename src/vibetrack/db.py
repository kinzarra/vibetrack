"""SQLite storage. The DB file is the only integration point between the
daemon, the CLI and (later) the web UI and the MCP server: every process opens
its own connection, WAL mode lets them read while one writes."""

import hashlib
import inspect
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from vibetrack import paths

ACTIVE = ("queued", "running")

# Every row also gets a random UUIDv4 `uid`. The integer `id` stays the local
# key (joins, the LAND-12 display number); `uid` is the identity that survives
# a future sync between machines, where integer ids would collide.
UID = (
    "TEXT NOT NULL UNIQUE DEFAULT (lower("
    "hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || "
    "substr(hex(randomblob(2)), 2) || '-' || "
    "substr('89ab', (random() & 3) + 1, 1) || substr(hex(randomblob(2)), 2) || '-' || "
    "hex(randomblob(6))))"
)

class Rebuild(str):
    """A migration that rebuilds a table (new table, copy, drop, rename): the
    only way to change a CHECK constraint in SQLite. It runs with foreign keys
    off, or dropping the old table would cascade into its child rows; see
    `migrate`."""


IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> bool:
    """`ALTER TABLE table ADD COLUMN column ddl`, unless the column is there
    already. For migrations: the live database may already hold what a
    migration adds (code of a branch ran on it before the merge), and a plain
    ADD COLUMN would then fail the whole upgrade. Returns True when it added
    the column. A migration may be a function `fn(conn)` that calls this."""
    if not IDENTIFIER.match(table) or not IDENTIFIER.match(column):
        raise ValueError(f"not a table or column name: {table!r}, {column!r}")
    present = {row[1].lower() for row in conn.execute(f"PRAGMA table_info({table})")}
    if column.lower() in present:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


class Procedure(Rebuild):
    """A migration written as a function of the connection, for a change that
    must be safe to apply to a database that already has part of it (a copy of
    the code that ran it before it was merged): it looks at the schema before
    it changes anything. The text is what `migration_hash` takes (the code
    behind it may be edited without making the database look different), and
    what documents it. It may rebuild a table, so it runs like a `Rebuild`."""

    def __new__(cls, text: str, fn):
        obj = super().__new__(cls, text)
        obj.fn = fn
        return obj

    def __call__(self, conn: sqlite3.Connection) -> None:
        # `apply_migration` runs a callable migration as a function
        self.fn(conn)


TASK_COLUMNS = (
    "id, uid, project_id, repo_id, kind, title, prompt, status, schedule, enabled, next_run_at, "
    "retry_at, retry_attempt, model, allowed_tools, timeout_sec, max_budget_usd, created_at, "
    "updated_at, claimed_at, claimed_session, permission_mode, agent_id, use_browser"
)

# The columns `runs` had before the migration that added `cancelled`.
RUN_COLUMNS = (
    "id, uid, task_id, trigger, attempt, status, scheduled_for, queued_at, started_at, finished_at, "
    "pid, session_id, exit_code, cost_usd, summary, error, log_path, outcome, resume_session, "
    "agent_id, message, worktree, branch, base_commit"
)

def columns_of(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def agent_area(conn: sqlite3.Connection) -> None:
    """agents.area: see the text of the migration below. Agents that exist
    get the direction their role's title points to. A no-op on a database
    that already has the column."""
    from vibetrack import agents  # no import cycle at call time

    if "area" in columns_of(conn, "agents"):
        return
    conn.execute("ALTER TABLE agents ADD COLUMN area TEXT")
    for row in conn.execute("SELECT id, role FROM agents").fetchall():
        conn.execute("UPDATE agents SET area = ? WHERE id = ?", (agents.guess_area(row[1]), row[0]))


def agent_palette(conn: sqlite3.Connection) -> None:
    """Expand the palette while preserving every agent column, index and reference."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agents'").fetchone()[0]
    expanded, count = re.subn(r"color BETWEEN 0 AND 7", "color BETWEEN 0 AND 15", sql)
    if not count:
        if "color BETWEEN 0 AND 15" in sql:
            return
        raise ValueError("unrecognized agents color constraint")
    expanded = re.sub(r'CREATE TABLE ["`\[]?agents["`\]]?', "CREATE TABLE agents_palette", expanded, count=1, flags=re.I)
    kept = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name = 'agents' AND type IN ('index', 'trigger') "
        "AND sql IS NOT NULL ORDER BY type, name")]
    conn.execute(expanded)
    columns = ", ".join(columns_of(conn, "agents"))
    conn.execute(f"INSERT INTO agents_palette ({columns}) SELECT {columns} FROM agents")
    conn.execute("DROP TABLE agents")
    conn.execute("ALTER TABLE agents_palette RENAME TO agents")
    for statement in kept:
        conn.execute(statement)


def blocked_status(conn: sqlite3.Connection) -> None:
    """Blocked: see the text of the migration below. Every step first looks at
    what the database already has, so it can run on a database where
    `blocked_reason` and the new CHECK were added by hand or by an earlier
    copy of this code, and applies only what is missing."""
    sql = (conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone() or [""])[0]
    fresh = "blocked_reason" not in columns_of(conn, "tasks")
    if fresh or "'blocked'" not in sql:
        # `tasks` is rebuilt from its own definition (so every column a migration
        # before this one added is kept): the status CHECK gains `blocked`, and
        # `blocked_reason` is appended when it is missing
        conn.execute("DROP TABLE IF EXISTS tasks_new")
        conn.execute(blocked_tasks_table(sql, fresh))
        shared = [c for c in columns_of(conn, "tasks") if c in columns_of(conn, "tasks_new")]
        listed = ", ".join(shared)
        conn.execute(f"INSERT INTO tasks_new ({listed}) SELECT {listed} FROM tasks")
        # the table's own indexes and triggers, whatever migration made them: a dropped table takes them
        kept = [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'tasks' AND type IN ('index', 'trigger') "
            "AND sql IS NOT NULL ORDER BY type, name")]
        conn.execute("DROP TABLE tasks")
        conn.execute("ALTER TABLE tasks_new RENAME TO tasks")
        for statement in kept:
            conn.execute(statement)
    # a dropped table takes its indexes and triggers; these are no-ops when they exist
    for statement in split_statements(BLOCKED_TASKS_INDEXES):
        conn.execute(statement)
    for table in ("agents", "projects"):
        add_column_if_missing(conn, table, "escalate_to", "INTEGER REFERENCES actors(id) ON DELETE SET NULL")
    if fresh:
        # Only on the upgrade that adds the status: a database that had it
        # already has had its blocked tasks moved (or left alone) before.
        conn.execute(BLOCKED_MOVE)


PROJECT_GUIDES = f"""
    CREATE TABLE IF NOT EXISTS project_guides (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        status     TEXT NOT NULL CHECK (status IN ('writing', 'draft', 'active', 'superseded', 'discarded', 'failed')),
        source     TEXT NOT NULL CHECK (source IN ('claude', 'person')),
        body       TEXT,
        request    TEXT,
        error      TEXT,
        pid        INTEGER,
        cost_usd   REAL,
        created_at INTEGER NOT NULL,
        decided_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS project_guides_by_project ON project_guides(project_id, id DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS project_guides_one_active ON project_guides(project_id) WHERE status = 'active';
    CREATE UNIQUE INDEX IF NOT EXISTS project_guides_one_pending ON project_guides(project_id)
        WHERE status IN ('writing', 'draft');
"""


def project_guide(conn: sqlite3.Connection) -> None:
    """The project guide: see the text of the migration below. Every step is a
    no-op on a database that already has it."""
    add_column_if_missing(conn, "projects", "brief", "TEXT")
    add_column_if_missing(conn, "repos", "note", "TEXT")
    for statement in split_statements(PROJECT_GUIDES):
        conn.execute(statement)


PULL_REQUESTS = f"""
    CREATE TABLE IF NOT EXISTS pull_requests (
        id           INTEGER PRIMARY KEY,
        uid          {UID},
        task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        run_id       INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        repo_top     TEXT,
        provider     TEXT NOT NULL DEFAULT 'github' CHECK (provider IN ('github', 'gitlab')),
        host         TEXT,
        repo_slug    TEXT,
        number       INTEGER,
        url          TEXT,
        head_branch  TEXT,
        base_branch  TEXT,
        state        TEXT NOT NULL DEFAULT 'opening'
                     CHECK (state IN ('collecting', 'opening', 'open', 'merged', 'closed', 'failed')),
        checks       TEXT NOT NULL DEFAULT 'none' CHECK (checks IN ('none', 'pending', 'passing', 'failing')),
        review       TEXT NOT NULL DEFAULT 'none' CHECK (review IN ('none', 'approved', 'changes_requested')),
        merge_sha    TEXT,
        error        TEXT,
        push_wanted  INTEGER NOT NULL DEFAULT 1,
        pushed_sha   TEXT,
        head_sha     TEXT,
        fixes        INTEGER NOT NULL DEFAULT 0,
        fix_sha      TEXT,
        feedback_id  TEXT,
        feedback_at  TEXT,
        base_note    TEXT,
        poll_errors  INTEGER NOT NULL DEFAULT 0,
        next_poll_at INTEGER,
        created_at   INTEGER NOT NULL,
        updated_at   INTEGER NOT NULL,
        finished_at  INTEGER
    );
    CREATE UNIQUE INDEX IF NOT EXISTS pull_requests_one_live ON pull_requests(task_id)
        WHERE state IN ('collecting', 'opening', 'open');
    CREATE INDEX IF NOT EXISTS pull_requests_by_state ON pull_requests(state, id);
    CREATE INDEX IF NOT EXISTS pull_requests_by_task ON pull_requests(task_id, id DESC);
"""


def read_only_run_branches(conn: sqlite3.Connection) -> None:
    """Planning and review runs: see the text of the migration below."""
    conn.execute(
        "UPDATE runs SET worktree = NULL, branch = NULL, base_commit = NULL "
        "WHERE (purpose = 'plan' OR trigger = 'review') AND branch IS NOT NULL "
        "AND status NOT IN ('queued', 'running')")


def pull_request_delivery(conn: sqlite3.Connection) -> None:
    """Pull request delivery: see the text of the migration below. Every step
    is a no-op on a database that already has it."""
    add_column_if_missing(conn, "projects", "delivery",
                          "TEXT NOT NULL DEFAULT 'local' CHECK (delivery IN ('local', 'pr'))")
    add_column_if_missing(conn, "projects", "pr_base", "TEXT")
    add_column_if_missing(conn, "tasks", "delivery", "TEXT CHECK (delivery IN ('local', 'pr'))")
    add_column_if_missing(conn, "merge_queue", "target", "TEXT")
    for statement in split_statements(PULL_REQUESTS):
        conn.execute(statement)


def task_scope(conn: sqlite3.Connection) -> None:
    """`tasks.repo_only`: see the text of the migration below. A no-op on a
    database that already has the column."""
    add_column_if_missing(conn, "tasks", "repo_only", "INTEGER NOT NULL DEFAULT 0")


def task_delivers(conn: sqlite3.Connection) -> None:
    """`tasks.delivers`: see the text of the migration below. A no-op on a
    database that already has the column."""
    add_column_if_missing(conn, "tasks", "delivers", "TEXT")


def run_side_worktrees(conn: sqlite3.Connection) -> None:
    """`runs.side_worktrees`: see the text of the migration below. A no-op on
    a database that already has the column."""
    add_column_if_missing(conn, "runs", "side_worktrees", "TEXT")


def trusted_actions(conn: sqlite3.Connection) -> None:
    """`projects.trust` and `runs.refused`: see the text of the migration
    below. A no-op on a database that already has the columns."""
    add_column_if_missing(conn, "projects", "trust", "TEXT")
    add_column_if_missing(conn, "runs", "refused", "TEXT")


def project_run_timeout(conn: sqlite3.Connection) -> None:
    """projects.run_timeout: see the text of the migration below. A no-op on
    a database that already has it."""
    add_column_if_missing(conn, "projects", "run_timeout", "INTEGER")


def run_kept(conn: sqlite3.Connection) -> None:
    """runs.kept_at: see the text of the migration below. A no-op on a
    database that already has it."""
    add_column_if_missing(conn, "runs", "kept_at", "INTEGER")


def deploy_tracking(conn: sqlite3.Connection) -> None:
    """Deploy tracking: see the text of the migration below. Every step is a
    no-op on a database that already has it."""
    add_column_if_missing(conn, "projects", "verify_deploy", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "projects", "verify_how", "TEXT")
    add_column_if_missing(conn, "pull_requests", "deploy_state",
                          "TEXT CHECK (deploy_state IN ('waiting', 'running', 'deployed', 'failed', 'none', 'unknown'))")
    add_column_if_missing(conn, "pull_requests", "deploy_started_at", "INTEGER")
    add_column_if_missing(conn, "pull_requests", "deploy_finished_at", "INTEGER")
    add_column_if_missing(conn, "pull_requests", "deploy_url", "TEXT")
    add_column_if_missing(conn, "pull_requests", "deploy_error", "TEXT")
    add_column_if_missing(conn, "pull_requests", "verify_run_id", "INTEGER REFERENCES runs(id) ON DELETE SET NULL")
    add_column_if_missing(conn, "pull_requests", "verify_state",
                          "TEXT CHECK (verify_state IN ('queued', 'yes', 'no', 'unsure', 'failed', 'stopped'))")


def run_deleted_agent(conn: sqlite3.Connection) -> None:
    """`runs.deleted_agent`: see the text of the migration below. A no-op on a
    database that already has it."""
    add_column_if_missing(conn, "runs", "deleted_agent", "TEXT")


BLOCKED_STATUSES = "'backlog', 'todo', 'in_progress', 'blocked', 'review', 'done', 'canceled'"


def blocked_tasks_table(sql: str, add_reason: bool) -> str:
    """The `CREATE TABLE` of the rebuilt `tasks`, made from the definition it has now."""
    new, changed = re.subn(r"CHECK\s*\(\s*status\s+IN\s*\([^)]*\)\s*\)",
                           f"CHECK (status IN ({BLOCKED_STATUSES}))", sql, count=1)
    if not changed:
        raise sqlite3.DatabaseError("the status CHECK of the tasks table was not found")
    new = re.sub(r"^\s*CREATE\s+TABLE\s+(\"tasks\"|tasks)", "CREATE TABLE tasks_new", new, count=1)
    if add_reason:
        new = new.rstrip()
        if not new.endswith(")"):
            raise sqlite3.DatabaseError("the tasks table definition is not what the migration expects")
        new = new[:-1].rstrip() + ", blocked_reason TEXT)"
    return new


BLOCKED_TASKS_INDEXES = """
    CREATE UNIQUE INDEX IF NOT EXISTS tasks_by_number ON tasks(project_id, number);
    CREATE INDEX IF NOT EXISTS tasks_by_parent ON tasks(parent_id);
    CREATE INDEX IF NOT EXISTS tasks_by_assignee ON tasks(assignee_id);
    CREATE TRIGGER IF NOT EXISTS tasks_closed_at AFTER UPDATE OF status ON tasks
    WHEN (NEW.status IN ('done', 'canceled')) IS NOT (OLD.status IN ('done', 'canceled'))
    BEGIN
        UPDATE tasks SET closed_at = CASE WHEN NEW.status IN ('done', 'canceled')
            THEN CAST(strftime('%s', 'now') AS INTEGER) END WHERE id = NEW.id;
    END;
    CREATE TRIGGER IF NOT EXISTS tasks_number AFTER INSERT ON tasks WHEN NEW.number IS NULL
    BEGIN
        UPDATE tasks SET number = (SELECT next_number FROM projects WHERE id = NEW.project_id) WHERE id = NEW.id;
        UPDATE projects SET next_number = next_number + 1 WHERE id = NEW.project_id;
    END;
"""
# A one-off task in Review whose latest run ended `ok` with the outcome `blocked`
# and that nobody has answered (no comment from a person) or touched since.
BLOCKED_MOVE = """
    UPDATE tasks SET
        status = 'blocked',
        blocked_reason = substr((SELECT r.summary FROM runs r WHERE r.id = (SELECT max(id) FROM runs WHERE task_id = tasks.id)), 1, 2000)
    WHERE kind = 'once' AND status = 'review'
      AND EXISTS (SELECT 1 FROM runs r WHERE r.id = (SELECT max(id) FROM runs WHERE task_id = tasks.id)
                  AND r.status = 'ok' AND r.outcome = 'blocked'
                  AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.task_id = tasks.id
                                  AND (c.author = 'you' OR c.actor_id IN (SELECT id FROM actors WHERE kind = 'human'))
                                  AND c.created_at >= COALESCE(r.finished_at, 0))
                  AND tasks.updated_at <= COALESCE(r.finished_at, 0) + 5)
"""


MIGRATIONS = [
    f"""
    CREATE TABLE projects (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        key        TEXT NOT NULL UNIQUE,
        name       TEXT NOT NULL,
        created_at INTEGER NOT NULL
    );

    CREATE TABLE repos (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        path       TEXT NOT NULL,
        url        TEXT,
        UNIQUE (project_id, path)
    );

    CREATE TABLE tasks (
        id             INTEGER PRIMARY KEY,
        uid            {UID},
        project_id     INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        repo_id        INTEGER REFERENCES repos(id) ON DELETE SET NULL,
        kind           TEXT NOT NULL CHECK (kind IN ('once', 'recurring')),
        title          TEXT NOT NULL,
        prompt         TEXT NOT NULL,
        status         TEXT NOT NULL DEFAULT 'todo'
                       CHECK (status IN ('todo', 'in_progress', 'done', 'canceled')),
        schedule       TEXT,
        enabled        INTEGER NOT NULL DEFAULT 1,
        next_run_at    INTEGER,
        retry_at       INTEGER,
        retry_attempt  INTEGER NOT NULL DEFAULT 0,
        model          TEXT,
        allowed_tools  TEXT,
        timeout_sec    INTEGER NOT NULL DEFAULT 1800,
        max_budget_usd REAL,
        created_at     INTEGER NOT NULL,
        updated_at     INTEGER NOT NULL
    );

    CREATE TABLE runs (
        id            INTEGER PRIMARY KEY,
        uid           {UID},
        task_id       INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        trigger       TEXT NOT NULL
                      CHECK (trigger IN ('schedule', 'catchup', 'retry', 'manual')),
        attempt       INTEGER NOT NULL DEFAULT 1,
        status        TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'running', 'ok', 'failed',
                                        'timeout', 'interrupted')),
        scheduled_for INTEGER,
        queued_at     INTEGER NOT NULL,
        started_at    INTEGER,
        finished_at   INTEGER,
        pid           INTEGER,
        session_id    TEXT,
        exit_code     INTEGER,
        cost_usd      REAL,
        summary       TEXT,
        error         TEXT,
        log_path      TEXT
    );
    -- The engine's "never two runs of one task at once" guarantee.
    CREATE UNIQUE INDEX runs_one_active ON runs(task_id)
        WHERE status IN ('queued', 'running');
    CREATE INDEX runs_by_task ON runs(task_id, id DESC);

    CREATE TABLE comments (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        run_id     INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        author     TEXT NOT NULL,
        body       TEXT NOT NULL,
        created_at INTEGER NOT NULL
    );

    CREATE TABLE meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # Stage 3: who wrote a comment (the Claude Code session behind the MCP
    # server) and a role label per repository ("backend", "frontend").
    """
    ALTER TABLE comments ADD COLUMN session_id TEXT;
    ALTER TABLE repos ADD COLUMN label TEXT;
    """,
    # When a Claude session took a one-off task through the MCP server.
    """
    ALTER TABLE tasks ADD COLUMN claimed_at INTEGER;
    ALTER TABLE tasks ADD COLUMN claimed_session TEXT;
    """,
    # What the agent itself reported at the end of an unattended run:
    # 'done' or 'blocked'. A run can exit cleanly and still not have done the work.
    """
    ALTER TABLE runs ADD COLUMN outcome TEXT;
    """,
    # How much an unattended run may do without asking (see access.py).
    """
    ALTER TABLE tasks ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'auto';
    """,
    # Screenshots and files attached to a task; the bytes live on disk.
    f"""
    CREATE TABLE attachments (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        name       TEXT NOT NULL,
        stored     TEXT NOT NULL,
        mime       TEXT,
        size       INTEGER NOT NULL,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX attachments_by_task ON attachments(task_id, id);
    """,
    # A run that continues an earlier session instead of starting a new one.
    """
    ALTER TABLE runs ADD COLUMN resume_session TEXT;
    """,
    # Agents: named presets of how Claude runs a task (see agents.py). The
    # default agent "Claude" reproduces how runs worked before agents existed.
    f"""
    CREATE TABLE agents (
        id              INTEGER PRIMARY KEY,
        uid             {UID},
        name            TEXT NOT NULL,
        role            TEXT NOT NULL DEFAULT '',
        color           INTEGER NOT NULL DEFAULT 0 CHECK (color BETWEEN 0 AND 7),
        model           TEXT,
        effort          TEXT,
        permission_mode TEXT NOT NULL DEFAULT 'auto',
        allowed_tools   TEXT,
        use_browser     INTEGER NOT NULL DEFAULT 0,
        instructions    TEXT NOT NULL DEFAULT '',
        is_default      INTEGER NOT NULL DEFAULT 0,
        created_at      INTEGER NOT NULL,
        updated_at      INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX agents_by_name ON agents(name COLLATE NOCASE);
    CREATE UNIQUE INDEX agents_one_default ON agents(is_default) WHERE is_default = 1;
    INSERT INTO agents (name, role, color, permission_mode, instructions, is_default, created_at, updated_at)
        VALUES ('Claude', 'General', 0, 'auto', '', 1,
                CAST(strftime('%s', 'now') AS INTEGER), CAST(strftime('%s', 'now') AS INTEGER));
    ALTER TABLE tasks ADD COLUMN agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL;
    ALTER TABLE tasks ADD COLUMN use_browser INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE projects ADD COLUMN agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL;
    ALTER TABLE runs ADD COLUMN agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL;
    """,
    # Where an imported agent came from: a GitHub link or a local file path
    # (see agent_import.py). NULL for agents made in VibeTrack.
    """
    ALTER TABLE agents ADD COLUMN source TEXT;
    """,
    # The Review step: a finished agent run moves a one-off task to 'review'
    # and a person closes it. `tasks.status` has a CHECK constraint, so the
    # table is rebuilt with every column, default and reference it had.
    # A comment can be sent to the agent (`sent_run_id`: the run it started),
    # a run can carry that reply (`message`), and an agent can skip review.
    Rebuild(f"""
    CREATE TABLE tasks_new (
        id              INTEGER PRIMARY KEY,
        uid             {UID},
        project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        repo_id         INTEGER REFERENCES repos(id) ON DELETE SET NULL,
        kind            TEXT NOT NULL CHECK (kind IN ('once', 'recurring')),
        title           TEXT NOT NULL,
        prompt          TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'todo'
                        CHECK (status IN ('todo', 'in_progress', 'review', 'done', 'canceled')),
        schedule        TEXT,
        enabled         INTEGER NOT NULL DEFAULT 1,
        next_run_at     INTEGER,
        retry_at        INTEGER,
        retry_attempt   INTEGER NOT NULL DEFAULT 0,
        model           TEXT,
        allowed_tools   TEXT,
        timeout_sec     INTEGER NOT NULL DEFAULT 1800,
        max_budget_usd  REAL,
        created_at      INTEGER NOT NULL,
        updated_at      INTEGER NOT NULL,
        claimed_at      INTEGER,
        claimed_session TEXT,
        permission_mode TEXT NOT NULL DEFAULT 'auto',
        agent_id        INTEGER REFERENCES agents(id) ON DELETE SET NULL,
        use_browser     INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO tasks_new ({TASK_COLUMNS}) SELECT {TASK_COLUMNS} FROM tasks;
    DROP TABLE tasks;
    ALTER TABLE tasks_new RENAME TO tasks;
    ALTER TABLE runs ADD COLUMN message TEXT;
    ALTER TABLE comments ADD COLUMN sent_run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL;
    ALTER TABLE agents ADD COLUMN skip_review INTEGER NOT NULL DEFAULT 0;
    """),
    # The Home page asks for the runs of the last 14 days (`queued_at >= ? OR
    # finished_at >= ?`); without these two indexes that is a scan of every
    # run ever made. Indexes only: no data changes.
    """
    CREATE INDEX IF NOT EXISTS runs_by_queued ON runs(queued_at);
    CREATE INDEX IF NOT EXISTS runs_by_finished ON runs(finished_at);
    """,
    # Backlog: drafts and ideas agents leave alone, while To do becomes the
    # queue the scheduler takes work from (see taskqueue.py). One-off tasks
    # already in To do that never ran are held (`queue_hold`, their ids) until
    # the person confirms on Home, so the upgrade starts nothing by itself.
    Rebuild(f"""
    CREATE TABLE tasks_new (
        id              INTEGER PRIMARY KEY,
        uid             {UID},
        project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        repo_id         INTEGER REFERENCES repos(id) ON DELETE SET NULL,
        kind            TEXT NOT NULL CHECK (kind IN ('once', 'recurring')),
        title           TEXT NOT NULL,
        prompt          TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'todo'
                        CHECK (status IN ('backlog', 'todo', 'in_progress', 'review', 'done', 'canceled')),
        schedule        TEXT,
        enabled         INTEGER NOT NULL DEFAULT 1,
        next_run_at     INTEGER,
        retry_at        INTEGER,
        retry_attempt   INTEGER NOT NULL DEFAULT 0,
        model           TEXT,
        allowed_tools   TEXT,
        timeout_sec     INTEGER NOT NULL DEFAULT 1800,
        max_budget_usd  REAL,
        created_at      INTEGER NOT NULL,
        updated_at      INTEGER NOT NULL,
        claimed_at      INTEGER,
        claimed_session TEXT,
        permission_mode TEXT NOT NULL DEFAULT 'auto',
        agent_id        INTEGER REFERENCES agents(id) ON DELETE SET NULL,
        use_browser     INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO tasks_new ({TASK_COLUMNS}) SELECT {TASK_COLUMNS} FROM tasks;
    DROP TABLE tasks;
    ALTER TABLE tasks_new RENAME TO tasks;
    INSERT INTO meta (key, value)
        SELECT 'queue_hold', json_group_array(id) FROM tasks t
        WHERE t.kind = 'once' AND t.status = 'todo'
          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id = t.id)
        HAVING count(*) > 0;
    DELETE FROM meta WHERE key = 'autopilot';
    """),
    # Attachments stored once per content (`attachments/<sha256>.<ext>`, see
    # attachments.py): rows whose `sha256` is still NULL are in the old
    # per-task folder until `attachments.migrate_files` moves them. An
    # archived row lost its original and keeps only a preview (`thumb`).
    # `closed_at`: when a one-off task last went to Done or Canceled, kept by
    # a trigger so every path that changes the status (the board, the MCP
    # server, the runner) sets it.
    """
    ALTER TABLE attachments ADD COLUMN sha256 TEXT;
    ALTER TABLE attachments ADD COLUMN original_size INTEGER;
    ALTER TABLE attachments ADD COLUMN archived_at INTEGER;
    ALTER TABLE attachments ADD COLUMN kept_days INTEGER;
    ALTER TABLE attachments ADD COLUMN thumb TEXT;
    CREATE INDEX attachments_by_stored ON attachments(stored);
    ALTER TABLE tasks ADD COLUMN closed_at INTEGER;
    UPDATE tasks SET closed_at = updated_at WHERE status IN ('done', 'canceled');
    CREATE TRIGGER tasks_closed_at AFTER UPDATE OF status ON tasks
    WHEN (NEW.status IN ('done', 'canceled')) IS NOT (OLD.status IN ('done', 'canceled'))
    BEGIN
        UPDATE tasks SET closed_at = CASE WHEN NEW.status IN ('done', 'canceled')
            THEN CAST(strftime('%s', 'now') AS INTEGER) END WHERE id = NEW.id;
    END;
    """,
    # Isolated runs (see worktree.py): where a run's git worktree is, the
    # branch it works on and the commit it started from (HEAD of the user's
    # repository at that moment), so the changes can be shown, accepted or
    # thrown away. All NULL for a run made in the folder itself (a project
    # that allows runs without git, or a run from before this migration).
    # `projects.allow_no_git`: set on purpose in the project's settings; a
    # folder without git is otherwise refused, since an agent working in it
    # leaves no history to undo its changes.
    """
    ALTER TABLE runs ADD COLUMN worktree TEXT;
    ALTER TABLE runs ADD COLUMN branch TEXT;
    ALTER TABLE runs ADD COLUMN base_commit TEXT;
    ALTER TABLE projects ADD COLUMN allow_no_git INTEGER NOT NULL DEFAULT 0;
    """,
    # A run the user stopped ends as 'cancelled' (not 'interrupted', which the
    # scheduler continues on its own), and `cancel_requested` is how a stop
    # asked for from another process (the CLI, a dashboard without the
    # scheduler) reaches the process that owns the run. `runs.status` has a
    # CHECK constraint, so the table is rebuilt with every column it had.
    Rebuild(f"""
    CREATE TABLE runs_new (
        id               INTEGER PRIMARY KEY,
        uid              {UID},
        task_id          INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        trigger          TEXT NOT NULL
                         CHECK (trigger IN ('schedule', 'catchup', 'retry', 'manual')),
        attempt          INTEGER NOT NULL DEFAULT 1,
        status           TEXT NOT NULL DEFAULT 'queued'
                         CHECK (status IN ('queued', 'running', 'ok', 'failed',
                                           'timeout', 'interrupted', 'cancelled')),
        scheduled_for    INTEGER,
        queued_at        INTEGER NOT NULL,
        started_at       INTEGER,
        finished_at      INTEGER,
        pid              INTEGER,
        session_id       TEXT,
        exit_code        INTEGER,
        cost_usd         REAL,
        summary          TEXT,
        error            TEXT,
        log_path         TEXT,
        outcome          TEXT,
        resume_session   TEXT,
        agent_id         INTEGER REFERENCES agents(id) ON DELETE SET NULL,
        message          TEXT,
        worktree         TEXT,
        branch           TEXT,
        base_commit      TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO runs_new ({RUN_COLUMNS}) SELECT {RUN_COLUMNS} FROM runs;
    DROP TABLE runs;
    ALTER TABLE runs_new RENAME TO runs;
    CREATE UNIQUE INDEX runs_one_active ON runs(task_id)
        WHERE status IN ('queued', 'running');
    CREATE INDEX runs_by_task ON runs(task_id, id DESC);
    CREATE INDEX runs_by_queued ON runs(queued_at);
    CREATE INDEX runs_by_finished ON runs(finished_at);
    """),
    # The folders a running run holds (see repolock.py), written when the run
    # is claimed: a JSON object of real paths by kind of hold (a JSON list in
    # the first version, still read). NULL for runs claimed before this
    # migration; a new column only, no data changes.
    """
    ALTER TABLE runs ADD COLUMN repo_keys TEXT;
    """,
    # How many tasks an agent works on at once (see taskqueue.py): 1 keeps the
    # old rule of one task at a time. The CHECK is the range the form accepts.
    """
    ALTER TABLE agents ADD COLUMN max_parallel INTEGER NOT NULL DEFAULT 1 CHECK (max_parallel BETWEEN 1 AND 5);
    """,
    # Decomposition: subtasks, dependencies, priority and a due date.
    # `parent_id` is SET NULL, not CASCADE: deleting a parent must not wipe
    # its subtasks' runs, comments and files behind the user's back (and
    # `store.delete_task` refuses a task with an active run, which a cascade
    # would skip); the subtasks simply become top-level tasks.
    # `priority` is 0..3, shown as P0 (most urgent) .. P3; 2 (P2) is the
    # default, so every existing task keeps its old place on the board.
    # `due_at` is an epoch, NULL for no due date. A dependency is removed with
    # either of its tasks. New columns and a new table only: no data changes.
    """
    ALTER TABLE tasks ADD COLUMN parent_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL;
    ALTER TABLE tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 2 CHECK (priority BETWEEN 0 AND 3);
    ALTER TABLE tasks ADD COLUMN due_at INTEGER;
    CREATE INDEX tasks_by_parent ON tasks(parent_id);
    CREATE TABLE task_deps (
        task_id       INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        depends_on_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        created_at    INTEGER NOT NULL,
        PRIMARY KEY (task_id, depends_on_id),
        CHECK (task_id != depends_on_id)
    );
    CREATE INDEX task_deps_by_dependency ON task_deps(depends_on_id);
    """,
    # Looks: the icon an agent wears instead of its initial (a key of
    # agents.ICONS; NULL keeps the initial), and a project's uploaded logo (a
    # file name under ~/.vibetrack/logos, see logos.py; NULL shows the
    # monogram). New columns only, no data changes.
    """
    ALTER TABLE agents ADD COLUMN icon TEXT;
    ALTER TABLE projects ADD COLUMN logo TEXT;
    """,
    # A run that ended on the subscription's usage limit is `limited`, not
    # `failed` (see taskqueue.py): its task stays In progress and the scheduler
    # continues it once the limit resets. `limit_until` is when it resets
    # (an epoch, set on a `limited` run); the `limit` trigger marks a run that
    # continues such a run. Both CHECKs change, so `runs` is rebuilt with
    # every column it has (the columns of the rebuild above, `repo_keys`, and
    # `limit_until`), its default and its indexes. No data changes.
    Rebuild(f"""
    CREATE TABLE runs_new (
        id               INTEGER PRIMARY KEY,
        uid              {UID},
        task_id          INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        trigger          TEXT NOT NULL
                         CHECK (trigger IN ('schedule', 'catchup', 'retry', 'manual', 'limit')),
        attempt          INTEGER NOT NULL DEFAULT 1,
        status           TEXT NOT NULL DEFAULT 'queued'
                         CHECK (status IN ('queued', 'running', 'ok', 'failed',
                                           'timeout', 'interrupted', 'cancelled', 'limited')),
        scheduled_for    INTEGER,
        queued_at        INTEGER NOT NULL,
        started_at       INTEGER,
        finished_at      INTEGER,
        pid              INTEGER,
        session_id       TEXT,
        exit_code        INTEGER,
        cost_usd         REAL,
        summary          TEXT,
        error            TEXT,
        log_path         TEXT,
        outcome          TEXT,
        resume_session   TEXT,
        agent_id         INTEGER REFERENCES agents(id) ON DELETE SET NULL,
        message          TEXT,
        worktree         TEXT,
        branch           TEXT,
        base_commit      TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        repo_keys        TEXT,
        limit_until      INTEGER
    );
    INSERT INTO runs_new ({RUN_COLUMNS}, cancel_requested, repo_keys)
        SELECT {RUN_COLUMNS}, cancel_requested, repo_keys FROM runs;
    DROP TABLE runs;
    ALTER TABLE runs_new RENAME TO runs;
    CREATE UNIQUE INDEX runs_one_active ON runs(task_id)
        WHERE status IN ('queued', 'running');
    CREATE INDEX runs_by_task ON runs(task_id, id DESC);
    CREATE INDEX runs_by_queued ON runs(queued_at);
    CREATE INDEX runs_by_finished ON runs(finished_at);
    """),
    # Task numbers per project: LAND-1, LAND-2, ... without gaps made by other
    # projects' tasks. `tasks.number` is what people say and write; the
    # global `tasks.id` stays the internal key (URLs, joins). A project hands
    # out numbers from `projects.next_number`, in the same transaction that
    # inserts the task, and UNIQUE (project_id, number) is the safety net.
    # Existing tasks keep number = id, so every old reference LAND-<id> still
    # names the same task; a project's counter continues after its highest
    # number. Numbers start from 1 only in projects made after this
    # migration. `task_aliases`: an old (project, number) that now names a
    # task, for a task moved to another project (it gets a new number there).
    # A trigger numbers a task inserted without a number (any other writer
    # of the table), in the same statement. New columns, tables and a
    # trigger only: no existing value changes.
    """
    ALTER TABLE tasks ADD COLUMN number INTEGER;
    UPDATE tasks SET number = id;
    CREATE UNIQUE INDEX tasks_by_number ON tasks(project_id, number);
    ALTER TABLE projects ADD COLUMN next_number INTEGER NOT NULL DEFAULT 1;
    UPDATE projects SET next_number =
        COALESCE((SELECT max(number) FROM tasks WHERE tasks.project_id = projects.id), 0) + 1;
    CREATE TABLE task_aliases (
        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        number     INTEGER NOT NULL,
        task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (project_id, number)
    );
    CREATE INDEX task_aliases_by_task ON task_aliases(task_id);
    CREATE TRIGGER tasks_number AFTER INSERT ON tasks WHEN NEW.number IS NULL
    BEGIN
        UPDATE tasks SET number = (SELECT next_number FROM projects WHERE id = NEW.project_id) WHERE id = NEW.id;
        UPDATE projects SET next_number = next_number + 1 WHERE id = NEW.project_id;
    END;
    """,
    # The merge queue (see mergequeue.py): Accept puts a run's branch in line and
    # the daemon merges one at a time, in a worktree of its own. `projects.check_command`
    # is run there before a merge (empty: no check); `projects.auto_merge` is NULL
    # for "on when there is a check_command", else 1 or 0. `runs.purpose` marks
    # a run the queue started to resolve a conflict or fix a failed check
    # ('merge_conflict', 'merge_checks', 'merge_return'). In `merge_queue`,
    # `dirty` is what to do with uncommitted changes of the working copy
    # (NULL or 'commit': a WIP commit; 'stash'), `problem` and `files` say why
    # an item failed for the Review panel ('dirty', 'conflict', 'check'),
    # `base_sha` .. `merge_sha` is what the merge added to the branch (a revert
    # takes back exactly that). New columns and a new table only.
    f"""
    ALTER TABLE projects ADD COLUMN check_command TEXT;
    ALTER TABLE projects ADD COLUMN auto_merge INTEGER;
    ALTER TABLE runs ADD COLUMN purpose TEXT;
    CREATE TABLE merge_queue (
        id          INTEGER PRIMARY KEY,
        uid         {UID},
        task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        run_id      INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        kind        TEXT NOT NULL DEFAULT 'merge' CHECK (kind IN ('merge', 'revert')),
        source      TEXT NOT NULL DEFAULT 'manual',
        status      TEXT NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'merging', 'resolving', 'merged', 'failed', 'reverted', 'cancelled')),
        step        TEXT,
        fixes       INTEGER NOT NULL DEFAULT 0,
        rounds      INTEGER NOT NULL DEFAULT 0,
        loops       INTEGER NOT NULL DEFAULT 0,
        reason      TEXT,
        detail      TEXT,
        problem     TEXT,
        files       TEXT,
        dirty       TEXT CHECK (dirty IN ('commit', 'stash')),
        base_sha    TEXT,
        merge_sha   TEXT,
        into_branch TEXT,
        revert_of   INTEGER REFERENCES merge_queue(id) ON DELETE SET NULL,
        queued_at   INTEGER NOT NULL,
        started_at  INTEGER,
        finished_at INTEGER
    );
    -- one task, one open item: pressing Accept twice does not queue twice
    CREATE UNIQUE INDEX merge_queue_one_active ON merge_queue(task_id)
        WHERE status IN ('queued', 'merging', 'resolving');
    CREATE INDEX merge_queue_by_status ON merge_queue(status, id);
    CREATE INDEX merge_queue_by_task ON merge_queue(task_id, id DESC);
    """,
    # Actors: whoever a task can be assigned to, an agent or a person (see
    # actors.py). An agent is an actor of kind 'agent' (`agents.actor_id`,
    # one to one; SQLite cannot add a UNIQUE column, so a unique index makes
    # it so), and every existing agent gets its actor here, matched by name,
    # which is unique among agents. The owner of the board is the first
    # person ('You'; renamed in People), remembered in `meta`.
    # `tasks.assignee_id` is who the task is assigned to; it is filled from
    # `tasks.agent_id`, which stays as the runner's source and is kept in
    # step by store.py. A task without an agent keeps assignee NULL and
    # follows its project's agent as before. No row is changed or removed.
    f"""
    CREATE TABLE actors (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        kind       TEXT NOT NULL CHECK (kind IN ('agent', 'human')),
        name       TEXT NOT NULL,
        contact    TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    );
    CREATE INDEX actors_by_kind ON actors(kind, name COLLATE NOCASE);
    ALTER TABLE agents ADD COLUMN actor_id INTEGER REFERENCES actors(id);
    CREATE UNIQUE INDEX agents_by_actor ON agents(actor_id);
    INSERT INTO actors (kind, name, created_at, updated_at)
        SELECT 'agent', name, created_at, updated_at FROM agents ORDER BY id;
    UPDATE agents SET actor_id = (
        SELECT ac.id FROM actors ac WHERE ac.kind = 'agent' AND ac.name = agents.name);
    INSERT INTO actors (kind, name, created_at, updated_at)
        VALUES ('human', 'You', CAST(strftime('%s', 'now') AS INTEGER), CAST(strftime('%s', 'now') AS INTEGER));
    INSERT OR REPLACE INTO meta (key, value)
        SELECT 'owner_actor_id', max(id) FROM actors WHERE kind = 'human';
    ALTER TABLE tasks ADD COLUMN assignee_id INTEGER REFERENCES actors(id) ON DELETE SET NULL;
    UPDATE tasks SET assignee_id = (SELECT a.actor_id FROM agents a WHERE a.id = tasks.agent_id)
        WHERE agent_id IS NOT NULL;
    CREATE INDEX tasks_by_assignee ON tasks(assignee_id);
    """,
    # Comments point at their author (`comments.actor_id`; see actors.py), so
    # the code asks "a person wrote it" or "an agent wrote it" of the actor's
    # kind instead of comparing a free-text name. VibeTrack itself (the
    # runner, the merge queue) is a third kind, 'system', so `actors.kind` is
    # rebuilt with its new CHECK, keeping every column and id. `author` stays
    # as the caption the comment was signed with (it is filled with the
    # actor's name for new comments, and read only when the actor is gone:
    # deleting an agent leaves its comments, with actor_id NULL).
    # Existing comments are matched by what they were signed with:
    #   'you'                    -> the board's owner;
    #   'claude'                 -> the agent of the task (its own, else its
    #                               project's, else the default agent);
    #   'vibetrack', 'scheduler',
    #   or an empty signature    -> the system actor;
    #   anything else            -> a person with that name (an existing
    #                               person of that name, ignoring case, else
    #                               a new one), so no signature is lost.
    # No comment is changed except for `actor_id`; none is removed.
    Rebuild(f"""
    CREATE TABLE actors_new (
        id         INTEGER PRIMARY KEY,
        uid        {UID},
        kind       TEXT NOT NULL CHECK (kind IN ('agent', 'human', 'system')),
        name       TEXT NOT NULL,
        contact    TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    );
    INSERT INTO actors_new (id, uid, kind, name, contact, created_at, updated_at)
        SELECT id, uid, kind, name, contact, created_at, updated_at FROM actors;
    DROP TABLE actors;
    ALTER TABLE actors_new RENAME TO actors;
    CREATE INDEX actors_by_kind ON actors(kind, name COLLATE NOCASE);
    INSERT INTO actors (kind, name, created_at, updated_at)
        VALUES ('system', 'VibeTrack', CAST(strftime('%s', 'now') AS INTEGER), CAST(strftime('%s', 'now') AS INTEGER));
    INSERT OR REPLACE INTO meta (key, value)
        SELECT 'system_actor_id', max(id) FROM actors WHERE kind = 'system';
    ALTER TABLE comments ADD COLUMN actor_id INTEGER REFERENCES actors(id) ON DELETE SET NULL;
    CREATE INDEX comments_by_actor ON comments(actor_id);
    UPDATE comments SET actor_id = (SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'owner_actor_id')
        WHERE author = 'you'
        AND EXISTS (SELECT 1 FROM actors a WHERE a.id = (SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'owner_actor_id'));
    UPDATE comments SET actor_id = COALESCE(
        (SELECT ag.actor_id FROM tasks t JOIN agents ag ON ag.id = t.agent_id WHERE t.id = comments.task_id),
        (SELECT ag.actor_id FROM tasks t JOIN projects p ON p.id = t.project_id
            JOIN agents ag ON ag.id = p.agent_id WHERE t.id = comments.task_id),
        (SELECT ag.actor_id FROM agents ag WHERE ag.is_default = 1 ORDER BY ag.id LIMIT 1),
        (SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'system_actor_id'))
        WHERE author = 'claude';
    UPDATE comments SET actor_id = (SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'system_actor_id')
        WHERE actor_id IS NULL AND (author IN ('vibetrack', 'scheduler') OR trim(author) = '');
    INSERT INTO actors (kind, name, created_at, updated_at)
        SELECT 'human', min(c.author), min(c.created_at), min(c.created_at) FROM comments c
        WHERE c.actor_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM actors a WHERE a.kind = 'human' AND a.name = c.author COLLATE NOCASE)
        GROUP BY lower(c.author);
    UPDATE comments SET actor_id = (
        SELECT a.id FROM actors a WHERE a.kind = 'human' AND a.name = comments.author COLLATE NOCASE
        ORDER BY a.id LIMIT 1)
        WHERE actor_id IS NULL;
    """),
    # Users and sessions (see users.py and session.py). A user is a person
    # who can log in to the dashboard: `actor_id` is the person they are
    # (a 'human' actor, one to one), `role` what they may do. Until now the
    # dashboard had one login secret and whoever held its cookie was "you";
    # the migration makes that one person the only user, with the role
    # 'owner', linked to the owner's actor (`meta.owner_actor_id`; the first
    # person if it is missing). A session is one logged-in browser: the cookie
    # holds a random token and only its SHA-256 is stored in `token_hash`. The
    # old cookies (an HMAC of the secret) are not honored: nothing in this
    # schema can match them, so each browser logs in once more with
    # `vibetrack open`. New tables only: no existing value changes (who wrote
    # a comment is `comments.actor_id`, made by the migration before this one).
    #
    # It is idempotent: a database that already has the tables or the owner
    # (this schema was applied by hand or by an earlier draft of this
    # migration) keeps them and gets only what is missing, so running it twice,
    # or over a half-made schema, changes nothing and cannot fail.
    f"""
    CREATE TABLE IF NOT EXISTS users (
        id          INTEGER PRIMARY KEY,
        uid         {UID},
        actor_id    INTEGER NOT NULL UNIQUE REFERENCES actors(id),
        name        TEXT NOT NULL,
        email       TEXT,
        role        TEXT NOT NULL CHECK (role IN ('owner', 'manager', 'member', 'viewer')),
        created_at  INTEGER NOT NULL,
        disabled_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS sessions (
        id           INTEGER PRIMARY KEY,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash   TEXT NOT NULL UNIQUE,
        created_at   INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        expires_at   INTEGER NOT NULL,
        user_agent   TEXT
    );
    CREATE INDEX IF NOT EXISTS sessions_by_user ON sessions(user_id, last_seen_at);
    CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions(expires_at);
    INSERT INTO users (actor_id, name, role, created_at)
        SELECT ac.id, ac.name, 'owner', CAST(strftime('%s', 'now') AS INTEGER)
        FROM actors ac
        WHERE ac.kind = 'human'
        AND NOT EXISTS (SELECT 1 FROM users WHERE role = 'owner')
        AND NOT EXISTS (SELECT 1 FROM users WHERE actor_id = ac.id)
        ORDER BY (ac.id = CAST((SELECT value FROM meta WHERE key = 'owner_actor_id') AS INTEGER)) DESC, ac.id
        LIMIT 1;
    """,
    # The model a run used and why (see router.py: an agent or task whose model
    # is "auto" gets one picked per run). An epic (`tasks.is_epic`) is a one-off
    # task a Product Owner agent plans into subtasks: `plans` keeps each plan it
    # proposed (a JSON list of subtasks) until a person approves or replaces it.
    # New columns and a new table only: no row changes.
    f"""
    ALTER TABLE runs ADD COLUMN model TEXT;
    ALTER TABLE runs ADD COLUMN model_reason TEXT;
    ALTER TABLE tasks ADD COLUMN is_epic INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE plans (
        id          INTEGER PRIMARY KEY,
        uid         {UID},
        task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        run_id      INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        status      TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'approved', 'rejected', 'superseded')),
        summary     TEXT,
        body        TEXT NOT NULL,
        created_at  INTEGER NOT NULL,
        decided_at  INTEGER
    );
    CREATE INDEX plans_by_task ON plans(task_id, id DESC);
    CREATE INDEX runs_by_model ON runs(queued_at, model);
    """,
    # Reviews: a task in Review has a reviewer, a person or an agent, and the
    # reviewer's verdict is a row of `reviews`, the same for both (see
    # store.submit_review). `tasks.reviewer_id` and `projects.reviewer_id` name
    # the reviewer (NULL: the project's reviewer, else the owner of the board,
    # which is how Review worked before); an actor that is deleted leaves the
    # reviews it wrote (`reviewer_id` becomes NULL, `reviewer_name` keeps the
    # name). `reviews.run_id` is the review run an agent made its verdict in,
    # `sent_run_id` the run that carried "request changes" back to the
    # assignee. A new `review` trigger marks the run of an agent reviewer, so
    # `runs` is rebuilt with every column it has, its defaults and indexes.
    # Existing tasks have no reviewer and no review rows: the closings from
    # Review to Done that happened before are not turned into verdicts.
    Rebuild(f"""
    CREATE TABLE runs_new (
        id               INTEGER PRIMARY KEY,
        uid              {UID},
        task_id          INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        trigger          TEXT NOT NULL
                         CHECK (trigger IN ('schedule', 'catchup', 'retry', 'manual', 'limit', 'review')),
        attempt          INTEGER NOT NULL DEFAULT 1,
        status           TEXT NOT NULL DEFAULT 'queued'
                         CHECK (status IN ('queued', 'running', 'ok', 'failed',
                                           'timeout', 'interrupted', 'cancelled', 'limited')),
        scheduled_for    INTEGER,
        queued_at        INTEGER NOT NULL,
        started_at       INTEGER,
        finished_at      INTEGER,
        pid              INTEGER,
        session_id       TEXT,
        exit_code        INTEGER,
        cost_usd         REAL,
        summary          TEXT,
        error            TEXT,
        log_path         TEXT,
        outcome          TEXT,
        resume_session   TEXT,
        agent_id         INTEGER REFERENCES agents(id) ON DELETE SET NULL,
        message          TEXT,
        worktree         TEXT,
        branch           TEXT,
        base_commit      TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        repo_keys        TEXT,
        limit_until      INTEGER,
        purpose          TEXT,
        model            TEXT,
        model_reason     TEXT
    );
    INSERT INTO runs_new ({RUN_COLUMNS}, cancel_requested, repo_keys, limit_until, purpose, model, model_reason)
        SELECT {RUN_COLUMNS}, cancel_requested, repo_keys, limit_until, purpose, model, model_reason FROM runs;
    DROP TABLE runs;
    ALTER TABLE runs_new RENAME TO runs;
    CREATE UNIQUE INDEX runs_one_active ON runs(task_id)
        WHERE status IN ('queued', 'running');
    CREATE INDEX runs_by_task ON runs(task_id, id DESC);
    CREATE INDEX runs_by_queued ON runs(queued_at);
    CREATE INDEX runs_by_finished ON runs(finished_at);
    CREATE INDEX runs_by_model ON runs(queued_at, model);
    ALTER TABLE tasks ADD COLUMN reviewer_id INTEGER REFERENCES actors(id) ON DELETE SET NULL;
    ALTER TABLE projects ADD COLUMN reviewer_id INTEGER REFERENCES actors(id) ON DELETE SET NULL;
    CREATE TABLE reviews (
        id            INTEGER PRIMARY KEY,
        uid           {UID},
        task_id       INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        run_id        INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        reviewer_id   INTEGER REFERENCES actors(id) ON DELETE SET NULL,
        reviewer_name TEXT,
        verdict       TEXT NOT NULL CHECK (verdict IN ('approve', 'request_changes')),
        body          TEXT,
        sent_run_id   INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        created_at    INTEGER NOT NULL
    );
    CREATE INDEX reviews_by_task ON reviews(task_id, id DESC);
    CREATE INDEX reviews_by_reviewer ON reviews(reviewer_id);
    """),
    # Blocked: a one-off task whose agent said it cannot go on waits in its
    # own status, not in Review among the finished work. `tasks.status` has a
    # CHECK constraint, so `tasks` is rebuilt with every column it has now
    # (the columns of the rebuilds above plus those added since), its
    # indexes and its two triggers, which a dropped table takes with it.
    # `tasks.blocked_reason` is why, written when the task goes to Blocked
    # (the agent's own words, kept for as long as it stays there) and cleared
    # by `store.set_status` when it leaves. `escalate_to` on an agent and on a
    # project is the actor (a person or an agent) who must hear about its
    # blocked tasks; NULL falls back to the project's, then to the owner (see
    # actors.escalation). Then the data step, in a statement of its own: a
    # one-off task in Review whose latest run ended `ok` with the outcome
    # `blocked`, and that nobody has written to or run since, moves to
    # Blocked with that run's summary as the reason. Every other task is
    # left as it is.
    # It is a function (`blocked_status`) and idempotent: it looks at what the
    # database has (the column, the CHECK, each index and trigger) and applies
    # only what is missing, because a copy of this code may have added part of
    # it to a live database before it was merged. The status move runs only on
    # the upgrade that adds the column.
    Procedure("""Blocked status: tasks rebuilt with CHECK status IN (backlog, todo, in_progress, blocked, review, done, canceled)
    and tasks.blocked_reason; agents.escalate_to and projects.escalate_to; tasks in Review whose last run ended blocked move to Blocked.""", blocked_status),
    # What a project is, in the owner's words (`projects.brief`, and a line per
    # repository in `repos.note`), and the project guide made from it: one
    # Markdown document every agent of the project gets in its system prompt
    # (see guide.py). A guide Claude writes is a `draft` until a person
    # approves it; `active` is the one in use, at most one per project.
    Procedure("""Project guide: projects.brief, repos.note and the table project_guides
    (status writing, draft, active, superseded, discarded, failed; one active and one pending per project).""", project_guide),
    # A task of a project with several folders can be limited to its own one
    # (`tasks.repo_id`, else the project's first): the run changes files only
    # there, the other folders are given to read (see runner.py, repolock.py).
    Procedure("Tasks: repo_only, 1 when a run may change only the task's own repository folder.", task_scope),
    # How a project's finished work leaves VibeTrack: `local` (the merge queue
    # merges it into the person's working copy, as before) or `pr` (the daemon
    # pushes the run's branch and opens a pull request on GitHub, or a merge
    # request on GitLab, that the owner merges there; see delivery.py).
    # `pr_base` is the branch they go to (NULL: the remote's default branch).
    # `tasks.delivery` overrides the project's setting for a task without a
    # parent (NULL: the project's). `pull_requests` keeps one row per pull or
    # merge request of a delivery unit (a task, or an epic with its subtasks):
    # at most one collecting, opening or open per unit. `merge_queue.target` is
    # the branch an item merges into instead of the working copy's (an epic's
    # integration branch). Tokens are not in the database (connections.py).
    Procedure("""Pull request delivery: projects.delivery (local, pr), projects.pr_base, tasks.delivery (NULL, local, pr),
    merge_queue.target, and the table pull_requests (provider github, gitlab; state collecting, opening, open, merged,
    closed, failed; checks none, pending, passing, failing; review none, approved, changes_requested; one collecting,
    opening or open per task).""", pull_request_delivery),
    # A planning run (an epic's Product Owner) and a review run only read: the
    # worktree and the branch they got are removed when they end, but stayed on
    # the run, so Review offered to merge a branch that was gone.
    Procedure("""Planning and review runs that ended keep no worktree, branch or base commit: theirs were removed
    with the run.""", read_only_run_branches),
    # What the owner lets a project's agents do without asking, in their own
    # words (`projects.trust`): every run gets it as a rule of Claude Code's
    # safety check and as a note (see trust.py). `runs.refused` is what that
    # check (or a missing allow rule) refused the run: a JSON list of readable
    # lines, shown on a Blocked task with a button that adds them to the text.
    Procedure("""Trusted actions: projects.trust (the owner's text for the safety check of a run) and
    runs.refused (a JSON list of the actions the run was refused).""", trusted_actions),
    # After a pull request is merged, what the host ran for the merge commit
    # on the base branch (GitHub Actions runs, GitLab pipelines) is watched
    # (see deploys.py): `deploy_state` waiting, running, deployed, failed, none
    # (nothing ran) or unknown (gave up), with when it started and ended, the
    # run's address and the failure text. A project may ask for one check of
    # the live system after the deploy (`verify_deploy`, `verify_how` in the
    # owner's words); `verify_run_id` and `verify_state` are that check's run
    # and verdict, at most one per merged row.
    Procedure("""Deploy tracking: projects.verify_deploy and projects.verify_how; pull_requests.deploy_state (waiting,
    running, deployed, failed, none, unknown), deploy_started_at, deploy_finished_at, deploy_url, deploy_error,
    verify_run_id and verify_state (queued, yes, no, unsure, failed, stopped).""", deploy_tracking),
    # v35: a deleted agent takes `runs.agent_id` with it (ON DELETE SET NULL), and
    # the Usage page then could not say whose runs they were. `runs.deleted_agent`
    # keeps the name, written when the agent is deleted.
    Procedure("""runs.deleted_agent: the name of the agent that ran it, written when that agent is deleted.""",
              run_deleted_agent),
    # v36: how long a run of the project's tasks may take, in seconds, for a
    # task that sets no time limit of its own (NULL: the built-in half hour).
    # A project whose work waits for a render or a long build asks for more.
    Procedure("""projects.run_timeout: the time limit of a run, in seconds, for new tasks of the project
    that set none of their own.""", project_run_timeout),
    # v37: the person closed the task without merging what its run changed,
    # on purpose (the result lives elsewhere: a rendered file, an answer).
    # The changes stay on the run's branch, and nothing warns about them.
    Procedure("""runs.kept_at: when the person closed the task without merging this run's changes, which stay
    on its branch.""", run_kept),
    Procedure("""Agent palette: rebuild agents with color BETWEEN 0 AND 15, preserving all columns,
    indexes, triggers and references; existing colors keep their original values.""", agent_palette),
    # v39: the direction an agent works in (engineering, design, marketing,
    # product, general): the Agents page and the role gallery are grouped by it.
    Procedure("""agents.area: the direction the agent works in; existing agents get the one their role's
    title points to.""", agent_area),
    # v40: a merge request task of an epic (repomrs.py): one per repository
    # the epic's work is in, it carries that branch's merge request, and its
    # status follows the merge request's.
    Procedure("""tasks.delivers: the branch whose merge request this task carries (a merge request task of an
    epic, one per repository); NULL for any other task.""", task_delivers),
    Procedure("""runs.side_worktrees: the worktrees a run got of the project's other repositories (JSON list,
    siderepos.py); NULL when it worked in its first repository alone.""", run_side_worktrees),
]


def now() -> int:
    return int(time.time())


# --------------------------------------------------------------- guards
#
# The database is shared by everything that runs VibeTrack: the daemon, the CLI,
# the MCP server and, when an agent works on VibeTrack itself, a copy of the code
# in the agent's worktree. A copy with a migration that is not merged yet must
# never upgrade the live database (the next migration with the same number from
# main would then be skipped), so:
#
#   * only the code the daemon is installed from migrates a database that has
#     data (`code_path` in the meta table, written by `install` and the daemon);
#   * code older than the database never writes to it;
#   * the SQL of every applied migration is hashed into the meta table, so a
#     database that does not match the code is reported (`schema_drift`);
#   * a process started by the runner (`VIBETRACK_AGENT_RUN=1`) never writes to
#     the live database, except the MCP server, which is how an agent reports.

HASHES_KEY = "migration_hashes"
CODE_PATH_KEY = "code_path"
AGENT_RUN_ENV = "VIBETRACK_AGENT_RUN"
LIVE_HOME_ENV = "VIBETRACK_LIVE_HOME"

TEST_HINT = "To test, set VIBETRACK_HOME to a temporary folder."
NEWER_CODE = ("This code is newer than the VibeTrack database ({code} migrations here, the database is at "
              "{version}) and it is not the code the daemon runs from, so it will not change the database. "
              + TEST_HINT)
OLDER_CODE = ("This code is older than the VibeTrack database (it knows {code} migrations, the database is at "
              "{version}): it can read the database but never writes to it. Update this copy of VibeTrack.")
AGENT_RUN = ("This process was started by a VibeTrack agent run ({env}=1) and points at the live database "
             "({path}): it can read it but never writes to it. " + TEST_HINT)


class SchemaError(RuntimeError):
    """The code and the database do not fit; the message says what to do."""


class MigrationError(SchemaError):
    """Migration `number` fails on this database. The upgrade was rolled back,
    so the database is as it was."""

    def __init__(self, number: int, cause: BaseException) -> None:
        self.number = number
        self.cause = str(cause) or type(cause).__name__
        if not isinstance(cause, sqlite3.Error):
            self.cause = f"{type(cause).__name__}: {self.cause}"
        super().__init__(f"migration {number} fails: {self.cause}")


class ReferencesBroken(MigrationError, sqlite3.IntegrityError):
    """The upgrade would leave references to rows that are not there."""


class Connection(sqlite3.Connection):
    """A connection that knows why it is read-only (`read_only_reason`): the
    bare SQLite error says only "readonly database"."""

    read_only_reason: str | None = None
    migration_error: MigrationError | None = None  # set when the upgrade failed (the connection is read-only then)

    def execute(self, *args, **kwargs):
        try:
            return super().execute(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if self.read_only_reason and "readonly" in str(exc).lower():
                raise SchemaError(self.read_only_reason) from None
            raise


_agent_writes = False


def allow_agent_writes() -> None:
    """The MCP server calls this: it runs inside an agent's run and writes the
    agent's comments and hand-in, which the agent-run guard must not stop."""
    global _agent_writes
    _agent_writes = True


def code_root() -> Path:
    """The folder of the `vibetrack` package this process runs."""
    return Path(__file__).resolve().parent


def live_home() -> Path:
    """The data folder of the real installation: where the runner says it is
    (`VIBETRACK_LIVE_HOME`), else `~/.vibetrack`."""
    return Path(os.environ.get(LIVE_HOME_ENV) or Path.home() / ".vibetrack").resolve()


def agent_run_blocks(path: Path) -> bool:
    """True for a process of an agent run that opens the live database."""
    if _agent_writes or os.environ.get(AGENT_RUN_ENV) != "1":
        return False
    return Path(path).resolve().parent == live_home()


def refuse_agent_run(what: str) -> None:
    """For commands that change the installation itself (daemon, install,
    restart, uninstall): an agent's run may not use them on the live home."""
    if agent_run_blocks(paths.db_path()):
        raise SchemaError(f"`vibetrack {what}`: " + AGENT_RUN.format(env=AGENT_RUN_ENV, path=paths.db_path()))


def casefold(value):
    """SQL function: text for a comparison that ignores case in any alphabet."""
    return value.casefold() if isinstance(value, str) else value


def connect(path: Path | None = None, check_same_thread: bool = True, adopt: bool = False,
            tolerate: bool = False) -> sqlite3.Connection:
    """`check_same_thread=False` is for the web UI, where one request may open
    the connection in one worker thread and use it in another (never two at
    once). `adopt=True` is for `install` and the daemon: this code is the
    installation, so it may upgrade the database and is recorded as its owner.

    A connection that must not write (code older than the database, or an
    agent run on the live database) is read-only: a write raises `SchemaError`.
    Code newer than a database it does not own raises `SchemaError` here.

    A migration that fails raises `MigrationError` (the database is as it was).
    `tolerate=True`, for the daemon, the dashboard and `status`, returns a
    read-only connection instead, with `migration_error` set: they must stay up
    and say what is wrong."""
    path = path or paths.db_path()
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=check_same_thread,
                           factory=Connection)
    try:
        # Private to the user whatever the umask; SQLite gives the -wal and -shm
        # files the database file's mode.
        for suffix in ("", "-wal", "-shm"):
            paths.chmod_quietly(Path(f"{path}{suffix}"), paths.PRIVATE_FILE)
        conn.row_factory = sqlite3.Row
        # SQLite's own lower() and NOCASE know only the letters A to Z
        conn.create_function("casefold", 1, casefold, deterministic=True)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        reason = read_only_reason(conn, path)
        if reason:
            conn.read_only_reason = reason
            conn.execute("PRAGMA query_only = ON")
            return conn
        version = user_version(conn)
        if version < len(MIGRATIONS):
            if version and not adopt and not owns_database(conn):
                raise SchemaError(NEWER_CODE.format(code=len(MIGRATIONS), version=version))
            failed = recent_failure(path, version)
            try:
                if failed is not None:
                    raise failed
                if version:  # an existing database: keep a copy of it as it was
                    backup(conn, Path(path), f"before-migration-{version + 1}")
                migrate(conn)
            except MigrationError as exc:
                if not tolerate:
                    raise
                # Not a crash loop and not a dead page: the database stays as it
                # was and every process reads it, nobody writes (status says why).
                if exc is not failed:
                    remember_failure(path, version, exc)
                conn.migration_error = exc
                conn.read_only_reason = str(exc)
                conn.execute("PRAGMA query_only = ON")
                return conn
        if adopt:
            adopt_database(conn)
    except BaseException:
        conn.close()
        raise
    for suffix in ("", "-wal", "-shm"):
        paths.chmod_quietly(Path(f"{path}{suffix}"), paths.PRIVATE_FILE)
    return conn


# A migration that failed is not tried again by every connection (the web
# server opens one per request): once a minute is enough.
FAILURE_TTL_SEC = 60
_failures: dict[tuple[str, int, int], tuple[float, MigrationError]] = {}


def failure_key(path: Path, version: int) -> tuple[str, int, int]:
    return (str(Path(path).resolve()), version, len(MIGRATIONS))


def recent_failure(path: Path, version: int) -> MigrationError | None:
    found = _failures.get(failure_key(path, version))
    return found[1] if found and time.monotonic() - found[0] < FAILURE_TTL_SEC else None


def remember_failure(path: Path, version: int, error: MigrationError) -> None:
    _failures[failure_key(path, version)] = (time.monotonic(), error)


SCHEMA_ERROR_KEY = "schema_error"


def record_schema_error(path: Path, error: MigrationError, version: int) -> None:
    """Write the failure to the meta table for `vibetrack status` and the
    dashboard (other processes may run other code). A plain connection: the
    one `connect` returned is read-only."""
    value = json.dumps({"text": str(error), "number": error.number, "version": version, "at": now()})
    try:
        raw = sqlite3.connect(path, timeout=15, isolation_level=None)
        try:
            raw.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (SCHEMA_ERROR_KEY, value))
        finally:
            raw.close()
    except sqlite3.Error:
        pass  # no meta table yet (the first migration fails): the log has it


def clear_schema_error(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (SCHEMA_ERROR_KEY,))


def schema_failure(conn: sqlite3.Connection) -> str | None:
    """Why the database cannot be upgraded ("migration N fails: ..."), from this
    connection's own try or the daemon's record; None when it is not stuck."""
    if getattr(conn, "migration_error", None) is not None:
        return str(conn.migration_error)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (SCHEMA_ERROR_KEY,)).fetchone()
        found = json.loads(row[0]) if row else None
    except (ValueError, sqlite3.OperationalError):
        return None
    if isinstance(found, dict) and found.get("version") == user_version(conn) < len(MIGRATIONS):
        return str(found.get("text") or "") or None
    return None


def user_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def read_only_reason(conn: sqlite3.Connection, path: Path) -> str | None:
    if agent_run_blocks(path):
        return AGENT_RUN.format(env=AGENT_RUN_ENV, path=path)
    version = user_version(conn)
    if version > len(MIGRATIONS):
        return OLDER_CODE.format(code=len(MIGRATIONS), version=version)
    return None


def owns_database(conn: sqlite3.Connection) -> bool:
    """Is this the code the daemon is installed from? A database with no owner
    recorded (made before this check) or whose owner's folder is gone is open
    to any code, once; `install` and the daemon then record themselves."""
    recorded = get_meta(conn, CODE_PATH_KEY)
    if not recorded:
        return True
    owner = Path(recorded)
    return not owner.exists() or owner.resolve() == code_root()


def adopt_database(conn: sqlite3.Connection) -> None:
    """Record this code as the installation's: its folder, and the hash of each
    applied migration that has none yet (a database from before hashes)."""
    with tx(conn):
        set_meta(conn, CODE_PATH_KEY, str(code_root()))
        hashes = stored_hashes(conn)
        known = min(user_version(conn), len(MIGRATIONS))
        missing = {str(n): migration_hash(n) for n in range(1, known + 1) if str(n) not in hashes}
        if missing:
            set_meta(conn, HASHES_KEY, json.dumps({**hashes, **missing}))


def migration_hash(number: int) -> str:
    """SHA-256 of the SQL of migration `number` (1 is the first)."""
    return hashlib.sha256(migration_source(MIGRATIONS[number - 1]).encode("utf-8")).hexdigest()


def migration_source(migration) -> str:
    """What identifies a migration: its SQL, or the source of a function. A
    `Procedure` is identified by its fixed text, not by the code behind it."""
    if isinstance(migration, Procedure) or not callable(migration):
        return str(migration)
    try:
        return inspect.getsource(migration)
    except (OSError, TypeError):
        return getattr(migration, "__qualname__", repr(migration))


def stored_hashes(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        # by position: `migrate` also runs on a plain connection without Row
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (HASHES_KEY,)).fetchone()
        value = json.loads(row[0] if row else "{}")
    except (ValueError, sqlite3.OperationalError):
        return {}
    return value if isinstance(value, dict) else {}


def schema_drift(conn: sqlite3.Connection) -> list[int]:
    """Numbers of the applied migrations whose SQL in the database's record
    differs from the same migration in this code. Migrations with no record
    (database from before hashes) are not judged."""
    hashes = stored_hashes(conn)
    known = min(user_version(conn), len(MIGRATIONS))
    return [n for n in range(1, known + 1) if hashes.get(str(n)) not in (None, migration_hash(n))]


def drift_text(numbers: list[int]) -> str:
    listed = ", ".join(str(n) for n in numbers)
    return (f"the database schema differs from the code: migration {listed}. The database was changed by other "
            f"code (a worktree or a copy of VibeTrack?); check it before restarting anything")


def comment_actor_upgrade(conn: sqlite3.Connection, script: str) -> str:
    """Some v23 databases already recorded comment authors before v24 shipped."""
    column = conn.execute("SELECT type FROM pragma_table_info('comments') WHERE name = 'actor_id'").fetchone()
    if column is None:
        return script
    reference = conn.execute(
        """SELECT 1 FROM pragma_foreign_key_list('comments')
           WHERE "from" = 'actor_id' AND "table" = 'actors' AND "to" = 'id' AND on_delete = 'SET NULL'"""
    ).fetchone()
    if column[0].upper() != "INTEGER" or not reference:
        raise SchemaError("existing comments.actor_id does not match the v24 foreign key")

    # Adapt only this upgrade path. The published SQL and its fingerprint stay stable.
    script = script.replace("ALTER TABLE comments ADD COLUMN actor_id INTEGER REFERENCES actors(id) ON DELETE SET NULL;", "")
    script = script.replace("CREATE INDEX comments_by_actor", "CREATE INDEX IF NOT EXISTS comments_by_actor")
    return script.replace("WHERE author =", "WHERE actor_id IS NULL AND author =")


# Indexes for what the scheduler asks on every tick (see EXPLAIN QUERY PLAN):
# due recurring tasks, the To do queue and runs waiting for the usage limit
# scanned whole tables before. Made by the daemon's housekeeping, not a
# migration: they change no data and every version of the code can use them.
TICK_INDEXES = (
    "CREATE INDEX IF NOT EXISTS tasks_by_kind_status ON tasks(kind, status)",
    "CREATE INDEX IF NOT EXISTS tasks_due ON tasks(next_run_at) WHERE kind = 'recurring' AND enabled = 1",
    "CREATE INDEX IF NOT EXISTS runs_limited ON runs(limit_until) WHERE status = 'limited'",
    # a task's feed and an agent's last runs, read on every task and Agents page
    "CREATE INDEX IF NOT EXISTS comments_by_task_id ON comments(task_id, id)",
    "CREATE INDEX IF NOT EXISTS runs_by_agent_id ON runs(agent_id, id)",
)


def ensure_indexes(conn) -> None:
    for statement in TICK_INDEXES:
        conn.execute(statement)


BACKUPS_KEEP = 7


def backups_dir(db_file: Path) -> Path:
    return Path(db_file).parent / "backups"


def backup(conn: sqlite3.Connection, db_file: Path, label: str, keep: int = BACKUPS_KEEP) -> Path | None:
    """A consistent copy of the database (SQLite's online backup, safe while
    others write) as `backups/vibetrack-<label>.db`; only the newest `keep`
    copies stay. Best effort: a failed copy never stops the caller, and leaves
    nothing behind that could pass for a good one (or push a good one out)."""
    if str(db_file) in ("", ":memory:"):
        return None
    try:
        folder = backups_dir(db_file)
        folder.mkdir(mode=0o700, exist_ok=True)
        target = folder / f"vibetrack-{label}.db"
        partial = folder / f".{target.name}.{os.getpid()}.partial"
        try:
            copy = sqlite3.connect(partial)
            try:
                conn.backup(copy)
            finally:
                copy.close()
            os.chmod(partial, 0o600)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        old = sorted(folder.glob("vibetrack-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[keep:]
        for stale in old:
            stale.unlink(missing_ok=True)
        return target
    except (OSError, sqlite3.Error) as exc:
        print(f"backup {label}: {exc!r}", flush=True)
        return None


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= len(MIGRATIONS):
        return
    # SQLite ignores `PRAGMA foreign_keys` inside a transaction, so a table
    # rebuild turns them off for this connection before it begins, checks the
    # references itself before committing, and turns them back on after.
    rebuild = any(isinstance(MIGRATIONS[i], Rebuild) for i in range(version, len(MIGRATIONS)))
    enforced = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if rebuild and enforced:
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with tx(conn):
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            # Every upgrade checks references, not only a rebuild: a migration
            # that fills a new reference column from old data (actors) must
            # not leave a dangling one either.
            before = foreign_key_problems(conn)
            applied = {}
            for index in range(version, len(MIGRATIONS)):
                try:
                    migration = MIGRATIONS[index]
                    if index + 1 == 24:
                        migration = comment_actor_upgrade(conn, migration)
                    apply_migration(conn, migration)
                except Exception as exc:
                    raise MigrationError(index + 1, exc) from exc
                conn.execute(f"PRAGMA user_version = {index + 1}")
                applied[str(index + 1)] = migration_hash(index + 1)
            # The fingerprint of what this code applied, in the same transaction.
            set_meta(conn, HASHES_KEY, json.dumps({**stored_hashes(conn), **applied}))
            # Problems the database already had are not this migration's;
            # any new one rolls the whole upgrade back.
            added = foreign_key_problems(conn) - before
            if added:
                raise ReferencesBroken(len(MIGRATIONS), sqlite3.IntegrityError(
                    f"migration broke {len(added)} references: {sorted(added)[:5]}"))
    finally:
        if rebuild and enforced:
            conn.execute("PRAGMA foreign_keys = ON")


def apply_migration(conn: sqlite3.Connection, migration) -> None:
    """A migration is SQL (statements split by `split_statements`) or a function
    `fn(conn)` for what SQL alone cannot say, such as `add_column_if_missing`."""
    if callable(migration):
        migration(conn)
        return
    for statement in split_statements(migration):
        conn.execute(statement)


# What a migration creates, to tell the agent what the live database already
# has when the migration fails on it. Only statements that fail on an existing
# object count (`IF NOT EXISTS` and `add_column_if_missing` do not).
_NAME = r"[\"`\[]?(\w+)[\"`\]]?"
CREATES = [
    ("table", re.compile(r"CREATE\s+TABLE\s++(?!IF\s+NOT\s+EXISTS)" + _NAME, re.I)),
    ("index", re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s++(?!IF\s+NOT\s+EXISTS)" + _NAME, re.I)),
    ("trigger", re.compile(r"CREATE\s+TRIGGER\s++(?!IF\s+NOT\s+EXISTS)" + _NAME, re.I)),
    ("view", re.compile(r"CREATE\s+VIEW\s++(?!IF\s+NOT\s+EXISTS)" + _NAME, re.I)),
]
ADDS_COLUMN = re.compile(r"ALTER\s+TABLE\s+" + _NAME + r"\s+ADD\s+(?:COLUMN\s+)?" + _NAME, re.I)


def created_objects(source: str) -> list[tuple[str, str]]:
    """(kind, name) of what the SQL creates; a column is ("column", "table.name")."""
    found = [(kind, match.group(1)) for kind, pattern in CREATES for match in pattern.finditer(source)]
    found += [("column", f"{m.group(1)}.{m.group(2)}") for m in ADDS_COLUMN.finditer(source)]
    return found


def exists_in(conn: sqlite3.Connection, kind: str, name: str) -> bool:
    if kind == "column":
        table, column = name.split(".", 1)
        return column.lower() in {row[1].lower() for row in conn.execute(f"PRAGMA table_info({table})")}
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = ? AND name = ? COLLATE NOCASE", (kind, name)).fetchone()
    return row is not None


def pending_conflicts(conn: sqlite3.Connection) -> list[dict]:
    """What the migrations this database has not applied yet would create and
    the database already has: `{"migration": n, "kind": ..., "name": ...}`."""
    out = []
    for number in range(user_version(conn) + 1, len(MIGRATIONS) + 1):
        for kind, name in created_objects(migration_source(MIGRATIONS[number - 1])):
            if exists_in(conn, kind, name):
                out.append({"migration": number, "kind": kind, "name": name})
    return out


def foreign_key_problems(conn: sqlite3.Connection) -> set[tuple]:
    return {tuple(row) for row in conn.execute("PRAGMA foreign_key_check")}


def split_statements(script: str) -> list[str]:
    """Statements of a migration; a trigger's `BEGIN ... END;` body, which has
    semicolons of its own, stays one statement."""
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    out, buffer = [], ""
    for piece in "\n".join(lines).split(";"):
        buffer += piece + ";"
        if sqlite3.complete_statement(buffer):
            if buffer.strip(" \n;"):
                out.append(buffer.strip().rstrip(";").strip())
            buffer = ""
    if buffer.strip(" \n;"):
        out.append(buffer.strip().rstrip(";").strip())
    return out


@contextmanager
def tx(conn: sqlite3.Connection):
    """Write transaction: takes the write lock up front, so a claim made
    inside it cannot race with another process."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def delete_meta(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (key,))


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def queue_run(
    conn: sqlite3.Connection,
    task_id: int,
    trigger: str,
    attempt: int = 1,
    scheduled_for: int | None = None,
    agent_id: int | None = None,
    resume_session: str | None = None,
    message: str | None = None,
    queued_at: int | None = None,
    purpose: str | None = None,
) -> int | None:
    """Queue a run; None if the task already has an active one. `purpose`
    marks a run the merge queue asks for (see mergequeue.py). `agent_id`
    is the agent that will run it (see `agents.resolve`); `resume_session`
    the session it continues; `message` the user's reply it carries;
    `queued_at` its place in the line for a repository (now by default; see
    repolock.py)."""
    try:
        cursor = conn.execute(
            "INSERT INTO runs (task_id, trigger, attempt, scheduled_for, queued_at, agent_id, "
            "resume_session, message, purpose) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, trigger, attempt, scheduled_for, now() if queued_at is None else queued_at,
             agent_id, resume_session, message, purpose),
        )
    except sqlite3.IntegrityError:
        return None
    return cursor.lastrowid
