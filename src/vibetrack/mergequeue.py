"""The merge queue: accepting a run puts its branch in line, and the daemon
merges one branch at a time, like the merge queue of GitHub.

Why: merging by hand broke in five ways (uncommitted changes in the main
working copy, two merges at once, text conflicts with branches made from an
older main, branches that merge cleanly and still contradict each other, and
runs that changed nothing). The person should not see git errors, so nothing
here is git in a web request: Accept, `vibetrack merge KEY-N`, a finished
run with auto-merge on, and Revert only write a row to `merge_queue`; the
daemon's single merge worker (scheduler.py) does the rest.

The merge is built in a worktree of its own, `<home>/worktrees/merge-KEY-N`
on the branch `merge/KEY-N` made from the current main; the person's working
copy only ever moves forward (`git merge --ff-only`) to a finished, checked
commit, so it never holds conflict markers or a half-done merge. One item,
step by step (`_merge`; `repolock` and `worktree.repo_lock` keep two of them
from touching the repository at once):

  a. Uncommitted changes in the main working copy are saved as a local commit
     "WIP before merging KEY-N" (tracked files; the pre-commit hook runs), or,
     when the person chose so, stashed for the moment main moves and put back
     (`worktree.park`, the only place that saves them). A hook that refuses
     fails the item and leaves main as it was.
  b. `merge/KEY-N` is made from main and the run's branch is merged into it
     (`git merge --no-ff`, the merge commit main will get).
  c. A conflict is not for the person: the agent that did the task is resumed
     in the merge worktree (a normal run, shown as "resolving merge
     conflict") with the conflicting files, what came into main and which
     tasks brought it. Afterwards the item goes back to the queue.
  d. The project's `check_command` runs in the merge worktree (15 minutes at
     most). When it fails, the agent is resumed there with the output, twice
     at most.
  d2. When the branch changes `src/vibetrack/db.py` (the migrations), the
     merged code is tried on a copy of the live database (`check_migrations`):
     a migration that fails there would stop the daemon or make the database
     read-only once main has it, and the project's check, which runs on a
     temporary database, cannot see that. A failure fails the item, names the
     objects the live database already has, and hands the task back to the
     agent. Main does not move.
  e. Main moves to the finished commit with `--ff-only`. If main moved in the
     meantime, back to b (on top of the new main, keeping what the agent did).
  f. The merge worktree and branch go, and so does the run's worktree; the
     run's branch stays (`worktree_days`, then housekeeping deletes it). When
     the merge changed VibeTrack's own code in the repository the daemon runs
     from, a restart is asked for (`restart --wait`).

Statuses of an item: `queued`, `merging` (the worker holds it), `resolving`
(an agent run works on it; it does not block the others), `merged`,
`failed` (a reason a person can read, shown in the Review panel's merge
problem panel: Retry, or Return to the agent), `reverted`, `cancelled`. A
revert (`kind = 'revert'`) goes through the same queue: the changes the merge
brought (`base_sha`..`merge_sha`) are taken back in a merge worktree and main
moves forward to that commit.
"""

import json
import os
import shlex
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from vibetrack import actors, agents, datacheck, db, paths, repolock, restart, store, worktree

BRANCH_PREFIX = "vibetrack/"
CHECK_TIMEOUT_SEC = 15 * 60
MAX_FIXES = 2  # times the agent is resumed to fix a failed check
MAX_ROUNDS = 3  # times the agent is resumed to settle a merge conflict
MAX_LOOPS = 5  # times main may move on before a merge succeeds
OUTPUT_TAIL = 3000
MESSAGE_LIMIT = 7000
ACTIVE = ("queued", "merging", "resolving")
PURPOSES = ("merge_conflict", "merge_checks", "merge_return")
# Runs that work in the merge worktree (the others in the run's own worktree).
IN_MERGE_WORKTREE = ("merge_conflict", "merge_checks")
DIRTY_MODES = ("commit", "stash")
MIGRATION_FILE = "src/vibetrack/db.py"
MIGRATION_TIMEOUT_SEC = 5 * 60
# How the merged code is started on the copy: `uv run` uses the merge worktree's own environment.
MIGRATION_PYTHON = ("uv", "run", "python")
RESULT_MARK = "VIBETRACK_MIGRATION_RESULT "
# Runs in the merge worktree with VIBETRACK_HOME at the copy: connects like the daemon does (it adopts and
# migrates), and says what failed and which objects the database already had.
MIGRATION_SCRIPT = """
import json, sqlite3, sys
from vibetrack import db
out = {"ok": True}
try:
    db.connect(adopt=True).close()
except Exception as exc:
    found = []
    try:
        raw = sqlite3.connect(db.paths.db_path())  # the upgrade was rolled back: the database is as it was
        found = db.pending_conflicts(raw)
    except Exception:
        pass
    out = {"ok": False, "number": getattr(exc, "number", None),
           "error": getattr(exc, "cause", None) or type(exc).__name__ + ": " + str(exc), "existing": found}
print("%s" + json.dumps(out))
sys.exit(0 if out["ok"] else 1)
""" % RESULT_MARK
BUSY_AGENT = "The agent is working on this task. Wait for the run to finish."


class Fail(Exception):
    """The item cannot be merged; `reason` is for a person, `detail` is the raw
    output, `problem` the kind of trouble the Review panel explains
    ("dirty", "conflict", "check" or None) and `files` the files involved."""

    def __init__(self, reason: str, detail: str = "", problem: str | None = None, files=(), total: int = 0,
                 agent: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail, self.problem = reason, detail, problem
        self.agent = agent  # what the agent is told when the task goes back to it (a failed migration)
        self.files, self.total = list(files), total or len(files)


class Interrupted(Exception):
    """The daemon is stopping: the item goes back to the queue."""


class Resolving(Exception):
    """An agent run was queued for the item: its work goes on when that run ends."""


class Defer(Exception):
    """Not now (the task is busy): the item stays in the queue."""


class Done(Exception):
    """The item is finished; `sha` is the commit main moved to (None when
    there was nothing to merge), `base` what main was before it."""

    def __init__(self, sha: str | None, note: str = "", base: str | None = None) -> None:
        super().__init__(sha or "")
        self.sha, self.note, self.base = sha, note, base


class MainMoved(Exception):
    """Main got a commit while the merge was built: build it again on top."""


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def is_merge_run(run) -> bool:
    return (agents.field(run, "purpose") or "") in PURPOSES


# ---------------------------------------------------------------- reading


def get_item(conn, item_id: int):
    row = conn.execute("SELECT * FROM merge_queue WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise store.NotFound(f"no merge queue entry {item_id}")
    return row


def active_item(conn, task_id: int):
    return conn.execute(
        "SELECT * FROM merge_queue WHERE task_id = ? AND status IN ('queued', 'merging', 'resolving')",
        (task_id,),
    ).fetchone()


def latest_item(conn, task_id: int):
    """The newest entry of the task, whatever its state."""
    return conn.execute(
        "SELECT * FROM merge_queue WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()


def position(conn, item) -> int | None:
    """1 for the item the worker takes next, 2 for the one after it, ...
    None for an item that is not waiting for its turn."""
    if item["status"] == "merging":
        return 1
    if item["status"] != "queued":
        return None
    ahead = conn.execute(
        "SELECT count(*) FROM merge_queue WHERE status IN ('queued', 'merging') AND id < ?", (item["id"],)
    ).fetchone()[0]
    return ahead + 1


def problem_files(item) -> tuple[list[str], int]:
    """The files a failed item names (dirty or conflicting) and how many there are in all."""
    try:
        found = json.loads(item["files"] or "{}")
    except ValueError:
        return [], 0
    files = [str(f) for f in found.get("files", [])]
    return files, int(found.get("total") or len(files))


def describe(conn, item) -> str:
    """What the item is doing, in a sentence for the page."""
    status = item["status"]
    revert = item["kind"] == "revert"
    if status == "queued":
        n = position(conn, item)
        text = f"Queued for {'revert' if revert else 'merge'} ({ordinal(n)})"
        return text + (f": {item['reason']}" if item["reason"] else "")
    if status == "merging":
        return {"prepare": "Merging: getting ready", "update": "Merging: combining the branch with the latest main",
                "check": "Merging: running the checks",
                "migrations": "Merging: trying the migrations on a copy of your database", "integrate": "Merging into main",
                "revert": "Reverting in main"}.get(item["step"] or "", "Merging")
    if status == "resolving":
        if item["step"] == "check":
            return f"Merging: the agent fixes the failed checks (attempt {item['fixes']} of {MAX_FIXES})"
        return f"Merging: the agent settles a conflict with main (attempt {item['rounds']} of {MAX_ROUNDS})"
    if status == "merged":
        return (f"{'Reverted' if revert else 'Merged'} into {item['into_branch'] or 'main'}"
                + (f" ({item['merge_sha'][:7]})" if item["merge_sha"] else ": nothing to merge"))
    if status == "failed":
        return "Revert failed" if revert else "Merge failed"
    if status == "reverted":
        return "Merged, then reverted"
    return "Canceled"


def overview(conn, limit_done: int = 5) -> dict:
    """For Home: what is merging, what waits, what failed and why, and the last merges."""
    def rows(where: str, order: str, limit: int | None = None, params: tuple = ()):
        sql = ("SELECT q.*, t.title, t.number, p.key FROM merge_queue q JOIN tasks t ON t.id = q.task_id "
               f"JOIN projects p ON p.id = t.project_id WHERE {where} ORDER BY {order}")
        return conn.execute(sql + (f" LIMIT {int(limit)}" if limit else ""), params).fetchall()

    def shape(row) -> dict:
        return {"id": row["id"], "task_id": row["task_id"], "ref": store.ref_text(row["key"], row["number"]),
                "title": row["title"], "kind": row["kind"], "status": row["status"],
                "text": describe(conn, row), "reason": row["reason"], "detail": row["detail"],
                "sha": row["merge_sha"], "at": row["finished_at"] or row["started_at"] or row["queued_at"],
                "source": row["source"]}

    active = [shape(r) for r in rows("q.status IN ('queued', 'merging', 'resolving')",
                                     "(q.status = 'queued'), q.id")]
    failed = [shape(r) for r in rows("q.status = 'failed' AND q.id = "
                                     "(SELECT max(id) FROM merge_queue WHERE task_id = q.task_id)", "q.id DESC")]
    recent = [shape(r) for r in rows("q.status IN ('merged', 'reverted') AND q.finished_at >= ?",
                                     "q.finished_at DESC, q.id DESC", limit_done, (db.now() - 3 * 86400,))]
    return {"active": active, "failed": failed, "recent": recent,
            "empty": not (active or failed or recent)}


# --------------------------------------------------------------- queueing


def project_of(conn, task_id: int):
    return conn.execute(
        "SELECT p.* FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?", (task_id,)
    ).fetchone()


def auto_merge_on(project) -> bool:
    """Auto-merge is on for a project that has a check, unless it is switched off;
    a project can also switch it on without a check."""
    setting = agents.field(project, "auto_merge")
    if setting is None:
        return bool((agents.field(project, "check_command") or "").strip())
    return bool(setting)


def _latest_branch_run(conn, task_id: int):
    return conn.execute(
        "SELECT * FROM runs WHERE task_id = ? AND branch IS NOT NULL AND base_commit IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()


def _insert(conn, task_id: int, run_id: int, source: str, kind: str = "merge", revert_of: int | None = None) -> int:
    from vibetrack import delivery  # delivery builds on this module
    # a subtask of an epic that becomes a pull request lands in the epic's branch, not in the working copy
    target = delivery.merge_target(conn, task_id) if kind == "merge" else None
    return conn.execute(
        "INSERT INTO merge_queue (task_id, run_id, kind, source, queued_at, revert_of, target) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (task_id, run_id, kind, source, db.now(), revert_of, target)).lastrowid


def enqueue(conn, task_id: int, source: str = "manual") -> dict:
    """Accept: put the task's latest run in the merge queue. No git here.
    Returns {"id", "position", "new"}; a task already in the queue answers
    with its place (pressing Accept twice is harmless). A Done task is taken
    too: one closed by hand whose changes were never merged (see
    `runchanges.stranded`); it stays Done when they land."""
    with db.tx(conn):
        task = store.get_task(conn, task_id)
        if task["kind"] != "once":
            raise store.Invalid("only a one-off task has changes to accept")
        if (existing := active_item(conn, task_id)) is not None:
            return {"id": existing["id"], "position": position(conn, existing), "new": False}
        if store.has_active_run(conn, task_id):
            raise store.Invalid(BUSY_AGENT)
        if task["status"] not in ("review", "done"):
            raise store.Invalid("This task is not in Review any more. Reload the page.")
        run = _latest_branch_run(conn, task_id)
        if run is None:
            raise store.Invalid("This task has no run with changes to accept or discard.")
        last = latest_item(conn, task_id)
        if last is not None and last["kind"] == "merge" and last["status"] == "merged" and last["run_id"] == run["id"]:
            raise store.Invalid("These changes are merged already.")
        item_id = _insert(conn, task_id, run["id"], source)
        item = get_item(conn, item_id)
        return {"id": item_id, "position": position(conn, item), "new": True}


def auto_enqueue(conn, run, task) -> int | None:
    """A run just ended `ok` with outcome done: when the project merges by
    itself, it goes in line. Called inside `runner.finish`'s transaction."""
    if task["kind"] != "once" or is_merge_run(run):
        return None
    project = project_of(conn, task["id"])
    if project is None or not auto_merge_on(project):
        return None
    from vibetrack import delivery  # delivery builds on this module
    if delivery.is_pr_task(conn, task) and not delivery.is_subtask_of_unit(conn, task):
        return None  # its own pull request carries it (delivery.py); Accept stays by hand
    row = conn.execute("SELECT id, branch, base_commit, purpose FROM runs WHERE id = ?", (run["id"],)).fetchone()
    if row is None or not row["branch"] or not row["base_commit"] or active_item(conn, task["id"]) is not None:
        return None
    return _insert(conn, task["id"], row["id"], "auto")


def epic_landing(conn, task):
    """The run whose work must land in the epic's branch before a subtask of a
    pull request epic may close without a person (an agent reviewer approves,
    an agent closes its own tasks): the latest run with a branch, when no
    merge of it is recorded and the epic's pull request was not merged yet
    (`delivery.unit_merged`). None for any other task: it closes as before.
    Database only, so it is safe inside a transaction; a run that changed
    nothing goes through the queue too, which finds nothing to merge and closes
    the task."""
    from vibetrack import delivery, runchanges  # both build on this module
    if task["kind"] != "once" or not delivery.is_subtask_of_unit(conn, task) or delivery.unit_merged(conn, task):
        return None
    return runchanges.unmerged_run(conn, task["id"])


def land_in_epic(conn, task, run) -> int:
    """Put a subtask's run (`epic_landing`) in the merge queue, as Accept does:
    it lands in the epic's integration branch and the task closes once it is
    in. Landing there is not a merge into the person's code (that is the
    epic's pull request, merged on the host), so the project's auto-merge
    setting does not apply. Unlike Accept it is taken while a run is active
    (the review run that gave the verdict): `next_item` waits for that run to
    end before it merges. Inside a transaction; returns the item."""
    existing = active_item(conn, task["id"])
    if existing is not None:
        return existing["id"]
    item_id = _insert(conn, task["id"], run["id"], "agent")
    _note(conn, task["id"], f"Its changes were put in the merge queue: the task closes by itself once they land "
                            f"in `{get_item(conn, item_id)['target']}`.")
    return item_id


def retry(conn, item_id: int, dirty: str | None = None) -> dict:
    """Try a failed merge again, from the start. `dirty` ("commit" or
    "stash") is the person's choice for the uncommitted changes of their
    working copy; without it the earlier choice stays."""
    if dirty not in (None, "", *DIRTY_MODES):
        raise store.Invalid("unknown way to deal with your uncommitted changes")
    with db.tx(conn):
        item = get_item(conn, item_id)
        if item["status"] != "failed":
            raise store.Invalid("Only a merge that failed can be tried again.")
        if active_item(conn, item["task_id"]) is not None:
            raise store.Invalid("This task is in the merge queue already.")
        if store.has_active_run(conn, item["task_id"]):
            raise store.Invalid(BUSY_AGENT)
        conn.execute(
            "UPDATE merge_queue SET status = 'queued', step = NULL, reason = NULL, detail = NULL, problem = NULL, "
            "files = NULL, fixes = 0, rounds = 0, loops = 0, dirty = COALESCE(?, dirty), queued_at = ?, "
            "started_at = NULL, finished_at = NULL WHERE id = ?",
            (dirty or None, db.now(), item_id))
        return {"id": item_id, "position": position(conn, get_item(conn, item_id)), "new": True}


def _return_message(item, branch: str) -> str:
    into = item["into_branch"] or "main"
    if item["problem"] == "conflict":
        files, total = problem_files(item)
        listed = (" It conflicts in: " + ", ".join(f"`{f}`" for f in files[:20])
                  + (f" and {total - 20} more" if total > 20 else "") + ".") if files else ""
        return (f"[merge-queue] Merging your branch `{branch}` into `{into}` conflicts, so it was not merged.{listed} "
                f"Update your branch from `{into}` (in your worktree run `git merge {into}`), resolve the "
                "conflicts so that the intent of both sides survives, commit, check that the result still works, "
                "and end with the RESULT line as before.")
    message = (f"[merge-queue] Merging your changes into `{into}` failed.\n\n"
               f"{item['reason'] or 'No reason was recorded.'}\n")
    if item["detail"]:
        message += f"\nOutput:\n{tail(item['detail'], OUTPUT_TAIL)}\n"
    return message + ("\nFix the cause in your worktree and commit it, then end with the RESULT line. "
                      "The user will accept the changes again afterwards.")


def return_to_agent(conn, item_id: int) -> int:
    """Hand a failed merge back to the agent: it is resumed in its own
    worktree with the reason (for a conflict: update the branch from main and
    resolve it) and the output. Returns the run."""
    with db.tx(conn):
        item = get_item(conn, item_id)
        if item["status"] != "failed" or item["kind"] != "merge":
            raise store.Invalid("Only a merge that failed can be returned to the agent.")
        if store.has_active_run(conn, item["task_id"]):
            raise store.Invalid(BUSY_AGENT)
        person = actors.task_human(conn, store.get_task(conn, item["task_id"]))
        if person is not None:
            raise store.Invalid(actors.human_note(person))
        run = conn.execute("SELECT branch FROM runs WHERE id = ?", (item["run_id"],)).fetchone()
        run_id = _queue_agent(conn, item["task_id"], "merge_return",
                              _return_message(item, (run["branch"] if run else None) or "your branch"))
        if run_id is None:
            raise store.Invalid(BUSY_AGENT)
        conn.execute("UPDATE merge_queue SET status = 'cancelled', finished_at = ?, "
                     "reason = 'returned to the agent' WHERE id = ?", (db.now(), item_id))
        _note(conn, item["task_id"], f"Merge failed ({item['reason']}). Returned to the agent (run {run_id}).")
    return run_id


def revert(conn, task_id: int) -> dict:
    """Put a revert of the task's merge in the queue."""
    with db.tx(conn):
        store.get_task(conn, task_id)
        if active_item(conn, task_id) is not None:
            raise store.Invalid("This task is in the merge queue already.")
        done = conn.execute(
            "SELECT * FROM merge_queue WHERE task_id = ? AND kind = 'merge' AND status = 'merged' "
            "AND merge_sha IS NOT NULL ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        if done is None:
            raise store.Invalid("There is no merge of this task to revert.")
        if agents.field(done, "target"):
            raise store.Invalid("This task landed in its epic's branch: take it back there, or leave it out of "
                                "the epic's pull request.")
        item_id = _insert(conn, task_id, done["run_id"], "manual", "revert", done["id"])
        return {"id": item_id, "position": position(conn, get_item(conn, item_id)), "new": True}


def cancel(conn, item_id: int) -> None:
    """Take a waiting item out of the queue (its merge worktree goes with the
    next housekeeping, see `prune_worktrees`)."""
    with db.tx(conn):
        item = get_item(conn, item_id)
        if item["status"] != "queued":
            raise store.Invalid("Only an item that is still waiting can be removed from the queue.")
        conn.execute("UPDATE merge_queue SET status = 'cancelled', finished_at = ?, reason = 'removed from the queue' "
                     "WHERE id = ?", (db.now(), item_id))


# ------------------------------------------------------------ small helpers


def tail(text: str | None, limit: int = OUTPUT_TAIL) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "[...] " + text[-limit:]


def _note(conn, task_id: int, body: str) -> None:
    system = actors.system_id(conn)
    conn.execute("INSERT INTO comments (task_id, actor_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
                 (task_id, system, actors.SYSTEM_NAME, body[:store.COMMENT_MAX * 2], db.now()))


def _set(conn, item_id: int, **fields) -> None:
    names = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE merge_queue SET {names} WHERE id = ?", (*fields.values(), item_id))


def _queue_agent(conn, task_id: int, purpose: str, message: str) -> int | None:
    """A run of the task's agent that continues its session: in the merge
    worktree for a conflict or a failed check, else in its own worktree
    (see `runner.queue_worktree`). None when the task has a run already."""
    task = store.get_task(conn, task_id)
    if store.has_active_run(conn, task_id):
        return None
    session = conn.execute(
        "SELECT session_id FROM runs WHERE task_id = ? AND session_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task_id,)).fetchone()
    run_id = db.queue_run(conn, task_id, "manual", agent_id=store.agent_id_for(conn, task),
                          resume_session=session["session_id"] if session else None,
                          message=message[:MESSAGE_LIMIT], purpose=purpose)
    if run_id is not None:
        store.set_status(conn, task_id, "in_progress")
    return run_id


def _identity(top) -> tuple:
    return () if worktree.has_identity(top) else worktree.IDENTITY


def _git(folder, *args, **kwargs):
    return worktree.run_git(folder, *args, **kwargs)


def _short(files: list[str], limit: int = 8) -> str:
    return ", ".join(files[:limit]) + (f" and {len(files) - limit} more" if len(files) > limit else "")


def repo_path(conn, task_id: int) -> str | None:
    """The folder the task's runs start in (`store.task_repo_path`)."""
    return store.task_repo_path(conn, task_id)


def merge_place(conn, task_id: int) -> tuple[Path, str]:
    """The merge worktree of a task and its branch (see the module's docstring)."""
    ref = store.ref_of(conn, task_id)
    return worktree.merge_dir(ref), worktree.merge_branch_name(ref)


def drop_merge_worktree(top, root: Path, branch: str) -> None:
    """Remove a merge worktree and its branch; best effort."""
    try:
        if worktree.is_worktree_of(root, top) or root.exists():
            worktree.remove(root, repo=top, branch=branch)
        elif worktree.branch_exists(top, branch):
            with worktree.repo_lock(top):
                _git(top, "branch", "-D", branch, check=False)
    except (worktree.WorktreeError, OSError):
        pass


# ------------------------------------------------------------- the worker


class Context:
    """What one pass over an item works with."""

    def __init__(self, conn, item, stopping: threading.Event) -> None:
        self.conn, self.item, self.stopping = conn, item, stopping
        self.task = store.get_task(conn, item["task_id"])
        self.project = project_of(conn, item["task_id"])
        self.ref = store.ref_of(conn, self.task["id"])
        self.dirty = agents.field(item, "dirty") or "commit"
        self.top: Path | None = None
        self.root: Path | None = None  # the run's worktree
        self.prefix = ""
        self.mroot, self.mbranch = worktree.merge_dir(self.ref), worktree.merge_branch_name(self.ref)
        self.building = False  # a merge of ours is open in the merge worktree
        # the branch the item merges into instead of the working copy's (an epic's, see delivery.py)
        self.target = agents.field(item, "target")

    def step(self, name: str) -> None:
        if self.stopping.is_set():
            raise Interrupted()
        _set(self.conn, self.item["id"], step=name)

    def locate_repo(self) -> Path:
        folder = repo_path(self.conn, self.task["id"])
        place = worktree.locate(folder) if folder and Path(folder).is_dir() else None
        if place is None:
            raise Fail(f"The repository of this task is not there any more ({folder or 'no folder set'}).")
        self.top, self.prefix = place.top, place.prefix
        return place.top

    def locate(self, run) -> tuple[Path, Path, str]:
        """(repository top, the run's worktree root, its branch)."""
        top = self.locate_repo()
        branch = run["branch"] or ""
        if not branch.startswith(BRANCH_PREFIX):
            raise Fail(f"Run {run['id']} has an unexpected branch name, so it is left alone: {branch!r}.")
        root = Path(run["worktree"]) if run["worktree"] else worktree.run_dir(run["id"])
        if root.resolve().parent != paths.worktrees_dir().resolve():
            raise Fail(f"The worktree of run {run['id']} is outside VibeTrack's data folder, so it is left alone.")
        self.root = root
        return top, root, branch


def busy_overlaps(conn) -> dict[int, str]:
    """Task id -> the ref of a task that is being merged (merging, or its agent
    settles a conflict or fixes checks) and whose branch changes some of the
    same files. Such a task waits: merging it first would move main from under
    the other one and start the chase again."""
    busy = {row["task_id"] for row in conn.execute(
        "SELECT task_id FROM merge_queue WHERE status IN ('merging', 'resolving')")}
    if not busy:
        return {}
    from vibetrack import runchanges  # runchanges builds on this module
    out = {}
    for task_id, others in runchanges.overlaps(conn).items():
        if task_id in busy:
            continue
        holder = next((o["ref"] for o in others if o["task_id"] in busy), None)
        if holder:
            out[task_id] = holder
    return out


def next_item(conn):
    """The first queued item that may go now (nothing works in that folder in
    place, and no item being merged changes the same files)."""
    queued = conn.execute("SELECT * FROM merge_queue WHERE status = 'queued' ORDER BY id").fetchall()
    held = busy_overlaps(conn) if queued else {}
    for item in queued:
        if store.has_active_run(conn, item["task_id"]):
            continue  # the agent is at work on it (a reply, a new run): wait
        if agents.field(item, "target") and _unit_busy(conn, item["task_id"]):
            continue  # the epic's own agent works on the branch the item merges into: wait
        if item["task_id"] in held:
            note = f"waiting for {held[item['task_id']]}, which changes the same files and is being merged"
            if item["reason"] != note:
                _set(conn, item["id"], reason=note)
            continue
        folder = repo_path(conn, item["task_id"])
        try:
            place = worktree.locate(folder) if folder and Path(folder).is_dir() else None
        except worktree.WorktreeError:
            place = None
        holder = repolock.direct_holder(conn, place.top) if place else None
        if holder is not None:
            note = (f"waiting for {holder.ref}, which works in the folder itself")
            if item["reason"] != note:
                _set(conn, item["id"], reason=note)
            continue
        return item
    return None


def _unit_busy(conn, task_id: int) -> bool:
    """The task's epic (its delivery unit) has a queued or running run: that run
    works in the epic's worktree, on the branch a subtask would move under it."""
    from vibetrack import delivery  # delivery builds on this module
    unit = delivery.unit_of(conn, store.get_task(conn, task_id))
    return unit["id"] != task_id and store.has_active_run(conn, unit["id"])


def has_work(conn) -> bool:
    return conn.execute("SELECT 1 FROM merge_queue WHERE status IN ('queued', 'resolving') LIMIT 1").fetchone() is not None


def process_next(conn, stopping: threading.Event) -> int | None:
    """Merge the first waiting item, start to end (or until an agent has to
    help). Returns its id, or None when nothing was ready."""
    item = next_item(conn)
    if item is None:
        return None
    claimed = conn.execute(
        "UPDATE merge_queue SET status = 'merging', started_at = COALESCE(started_at, ?), reason = NULL "
        "WHERE id = ? AND status = 'queued'", (db.now(), item["id"])).rowcount
    if not claimed:
        return None
    run_item(conn, item["id"], stopping)
    return item["id"]


def run_item(conn, item_id: int, stopping: threading.Event) -> str:
    """One pass over an item that is `merging`; leaves it merged, failed,
    resolving (an agent run was queued) or queued again (the daemon stops).
    Returns the new status."""
    item = get_item(conn, item_id)
    ctx = Context(conn, item, stopping)
    try:
        if item["kind"] == "revert":
            _revert(ctx)
        else:
            _merge(ctx)
        raise Fail("The merge ended without a result.")  # not reached: both end in Done
    except Done as done:
        _finish_merged(ctx, done)
        return "merged"
    except Resolving:
        return "resolving"
    except Defer:
        _rollback(ctx)
        _set(conn, item_id, status="queued", step=None)
        return "queued"
    except Interrupted:
        _rollback(ctx)
        _set(conn, item_id, status="queued", step=None, reason="the daemon was stopped; it continues after the start")
        return "queued"
    except Fail as fail:
        _fail(conn, ctx, fail)
        if fail.agent:
            _hand_back(conn, ctx, fail.agent)
        return "failed"
    except (worktree.WorktreeError, store.Invalid, OSError) as exc:
        _fail(conn, ctx, Fail("Git could not do a step of the merge. Nothing was merged. Try again; if it fails "
                              "again, return it to the agent.", str(exc)))
        return "failed"
    except Exception as exc:  # noqa: BLE001 - an item left `merging` can be neither retried nor removed
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        name = type(exc).__name__  # only the kind of error: its text may quote anything
        print(f"merge queue: entry {item_id} failed with {name}", flush=True)
        _fail(conn, ctx, Fail(f"VibeTrack hit an unexpected error ({name}) while merging. Press Retry; if it keeps "
                              "failing, return it to the agent."))
        return "failed"


def _rollback(ctx: Context) -> None:
    """Take back a merge this pass started in the merge worktree and did not finish."""
    try:
        if ctx.building and ctx.mroot.is_dir():
            worktree.abort_merge(ctx.mroot)
    except worktree.WorktreeError:
        pass
    ctx.building = False


def _fail(conn, ctx: Context, fail: Fail) -> None:
    _rollback(ctx)
    if ctx.top is not None:
        drop_merge_worktree(ctx.top, ctx.mroot, ctx.mbranch)  # main never saw any of it
    files = json.dumps({"files": fail.files[:worktree.STATUS_LINES * 2], "total": fail.total}) if fail.files else None
    with db.tx(conn):
        _set(conn, ctx.item["id"], status="failed", step=None, reason=fail.reason[:1000], detail=tail(fail.detail),
             problem=fail.problem, files=files, finished_at=db.now())
        conn.execute("UPDATE runs SET worktree = NULL WHERE task_id = ? AND worktree = ? AND branch IS NULL",
                     (ctx.task["id"], str(ctx.mroot)))
        _note(conn, ctx.task["id"], f"{'Revert' if ctx.item['kind'] == 'revert' else 'Merge'} failed: {fail.reason}")


def _hand_back(conn, ctx: Context, message: str) -> None:
    """A failed item the agent can fix by itself (a migration that does not apply to the live
    database): the task goes back to its agent right away, as when the person presses
    "Return to the agent". The item stays `failed`, so the reason is shown; a task of a
    person is not handed to anyone."""
    with db.tx(conn):
        person = actors.task_human(conn, store.get_task(conn, ctx.task["id"]))
        run_id = None if person is not None else _queue_agent(conn, ctx.task["id"], "merge_return", message)
        _note(conn, ctx.task["id"], (f"The agent was asked to fix it (run {run_id})." if run_id is not None else
                                     "No agent was asked: the task is assigned to a person." if person is not None
                                     else "The agent is busy: return the task to it when it has finished."))


def own_code_prefix(top) -> str | None:
    """Where VibeTrack's own package is inside the repository `top`, when the
    daemon runs from that repository (its package folder is in it); else None."""
    try:
        place = worktree.locate(restart.package_dir())
    except worktree.WorktreeError:
        return None
    if place is None or os.path.realpath(place.top) != os.path.realpath(top):
        return None
    return place.prefix or "."


def changes_own_code(top, before: str | None, after: str | None) -> bool:
    """The commits between `before` and `after` change VibeTrack's own code in
    the repository the daemon runs from: it must restart to run that code."""
    prefix = own_code_prefix(top) if before and after else None
    if prefix is None:
        return False
    done = _git(top, "diff", "--name-only", before, after, "--", prefix, check=False)
    return done.returncode == 0 and bool(done.stdout.strip())


def _finish_merged(ctx: Context, done: Done) -> None:
    conn, item = ctx.conn, ctx.item
    sha, revert_item = done.sha, item["kind"] == "revert"
    into = ctx.target or (worktree.current_branch(ctx.top) if ctx.top else None)
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (item["run_id"],)).fetchone()
    leftover = ""
    if ctx.top is not None:
        drop_merge_worktree(ctx.top, ctx.mroot, ctx.mbranch)
    # a server the agent left running from the folder keeps it: housekeeping removes it once that is gone
    if not revert_item and ctx.root is not None and ctx.top is not None and not worktree.processes_in(ctx.root):
        try:
            worktree.remove(ctx.root, repo=ctx.top)  # the branch stays for worktree_days
        except worktree.WorktreeError as exc:
            leftover = f" The worktree folder could not be removed ({exc}); delete it by hand."
    branch = run["branch"] if run else ""
    if revert_item:
        body = f"Reverted the merge of this task in `{into or 'main'}` as `{(sha or '')[:12]}`."
    elif sha:
        body = f"Merged `{branch}` into `{into or 'main'}` as `{sha[:12]}`."
    else:
        body = f"`{branch}` had nothing that `{into or 'main'}` lacks, so nothing was merged."
    if done.note:
        body += f" {done.note}"
    if ctx.target:
        body += " It reaches main with the pull request of its epic."
    restarting = (sha is not None and ctx.top is not None and not ctx.target
                  and changes_own_code(ctx.top, done.base, sha))
    with db.tx(conn):
        _set(conn, item["id"], status="merged", step=None, merge_sha=sha, base_sha=done.base, into_branch=into,
             finished_at=db.now(), reason=None)
        if revert_item and item["revert_of"]:
            _set(conn, item["revert_of"], status="reverted")
        if not revert_item and run is not None:
            conn.execute("UPDATE runs SET worktree = NULL WHERE task_id = ? AND worktree IN (?, ?)",
                         (run["task_id"], run["worktree"] or str(ctx.root), str(ctx.mroot)))
        if restarting:
            restart.request_soft(conn, f"merge {ctx.ref} (VibeTrack's own code changed)")
            body += (" It changed VibeTrack's own code, so the daemon restarts on it once the agents that "
                     "work now have finished (restart --wait).")
        _note(conn, ctx.task["id"], body + leftover)
        if (not revert_item and (item["source"] != "auto" or ctx.target) and not store.has_active_run(conn, ctx.task["id"])
                and store.get_task(conn, ctx.task["id"])["status"] in ("review", "in_progress")):
            store.set_status(conn, ctx.task["id"], "done")  # a subtask in its epic's branch is done for the board
        if ctx.target and not revert_item:
            from vibetrack import delivery  # delivery builds on this module
            delivery.landed(conn, ctx.task["id"])


# --------------------------------------------------------------- the steps


def _preflight(ctx: Context, branch: str | None = None) -> str:
    """The main working copy can move forward: returns the branch it is on."""
    top = ctx.top
    if (pending := worktree.operation_in_progress(top)):
        raise Fail(f"There is an unfinished {pending} in your working copy ({top}). Finish or abort it, then press "
                   "Retry. Nothing was merged.")
    here = worktree.current_branch(top)
    if here is None:
        raise Fail(f"Your working copy ({top}) has no branch checked out (detached HEAD). Check out your main "
                   "branch, then press Retry. Nothing was merged.")
    if branch and here == branch:
        raise Fail(f"Your working copy is on the run's own branch {branch}. Check out your main branch, then "
                   "press Retry. Nothing was merged.")
    return here


def _save_dirty(ctx: Context) -> bool:
    """Step a, commit mode: uncommitted changes of the main working copy become
    the local commit "WIP before merging KEY-N" (`worktree.park`). True when
    a commit was made. A hook that refuses fails the item, main untouched.
    The caller holds the repository's lock."""
    try:
        parked = worktree.park(ctx.top, "commit", f"WIP before merging {ctx.ref}", _identity(ctx.top))
    except worktree.MergeBlocked as exc:
        raise Fail(f"Your commit hook refused the automatic save of your uncommitted changes (\"WIP before merging "
                   f"{ctx.ref}\"), so nothing was merged and your working copy is untouched. Fix what the hook "
                   "complains about or commit the changes yourself, then press Retry, or let them be stashed "
                   "for the merge and put back.", exc.detail, "dirty", exc.files, exc.total) from None
    return parked is not None


def _move_main(ctx: Context, tip: str, branch: str | None = None) -> Done:
    """Step e: the main working copy moves forward to `tip`, fast-forward
    only. Uncommitted changes are saved first (a WIP commit) or stashed and
    put back. Raises MainMoved when main has a commit `tip` lacks (the WIP
    commit is one): the merge is built again on top of it."""
    top = ctx.top
    with worktree.repo_lock(top):
        _preflight(ctx, branch)
        parked = None
        if ctx.dirty == "stash":
            parked = worktree.park(top, "stash", "", _identity(top), tag=f"{worktree.STASH_TAG}q{ctx.item['id']}-"
                                                                       f"{time.time_ns()}")
        else:
            _save_dirty(ctx)
        before, cleared = None, {}
        try:
            before = worktree.head_commit(top)
            if not worktree.is_ancestor(top, before, tip):
                if parked is not None:
                    parked.restore()
                raise MainMoved()
            cleared = _clear_same_strays(top, before, tip)
            moved = _git(top, "merge", "--ff-only", "--quiet", tip, check=False, timeout=worktree.ADD_TIMEOUT)
        except (worktree.WorktreeError, OSError) as exc:
            _stopped_halfway(top, tip, parked, cleared, exc)  # returns only when main did move
            moved = None
        if moved is not None and moved.returncode != 0:
            _put_back(top, cleared)
            note = parked.restore() if parked is not None else ""
            raise Fail(f"Git refused to move {worktree.current_branch(top) or 'your branch'} forward to the merged "
                       "commit. Nothing was merged; your working copy is as it was. Check for files of yours that are "
                       "in the way (untracked files with the names of the agent's new files), then press Retry."
                       + (f" {note}" if note else ""), moved.stderr or moved.stdout)
        note = parked.finish() if parked is not None else ""
        if parked is not None and not note:
            note = "Your uncommitted changes were stashed for the merge and put back."
    return Done(None if before == tip else tip, note, before)


def _stopped_halfway(top, tip: str, parked, cleared: dict[Path, bytes], exc: Exception) -> None:
    """Git did not end while main moved (most often a `post-merge` hook that
    runs too long). When main is at `tip` the merge is done and the caller goes
    on; else the user's stashed changes are put back before the item fails, and
    a stash entry that cannot be put back is named."""
    if _git(top, "rev-parse", "--verify", "--quiet", "HEAD", check=False).stdout.strip() == tip:
        return
    _put_back(top, cleared)
    note = parked.restore() if parked is not None else ""
    raise Fail("Git did not finish moving your branch forward to the merged commit. Nothing was merged. Look at "
               f"`git status` in {top}, then press Retry." + (f" {note}" if note else ""), str(exc)) from None


STRAY_MAX = 5 * 1024 * 1024  # bytes of untracked files kept in memory to put back


def _clear_same_strays(top, before: str, tip: str) -> dict[Path, bytes]:
    """Untracked files of the working copy that stand where `tip` adds a file
    with exactly the same bytes (a copy left by an earlier merge, a stash, the
    owner copying the agent's work): git refuses to overwrite them, and the
    merge would fail on every Retry although nothing of the owner's would be
    lost. They are taken away; returns them (path -> bytes) so that a failed
    move can put them back. A file that differs stays, and git names it."""
    added = _git(top, "diff", "--name-only", "--diff-filter=A", "-z", before, tip, check=False)
    if added.returncode != 0:
        return {}
    root = Path(top)
    cleared: dict[Path, bytes] = {}
    total = 0
    for name in filter(None, added.stdout.split("\0")):
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        if _git(top, "ls-files", "--", name, check=False).stdout.strip():
            continue  # tracked: not a stray
        size = path.stat().st_size
        if total + size > STRAY_MAX:
            break
        mine = _git(top, "hash-object", "--no-filters", "--", name, check=False).stdout.strip()
        theirs = _git(top, "rev-parse", "--verify", "--quiet", f"{tip}:{name}", check=False).stdout.strip()
        if not mine or mine != theirs:
            continue
        data = path.read_bytes()
        try:
            path.unlink()
        except OSError:
            continue  # it stays, and git names it
        cleared[path] = data
        total += size
    return cleared


def _put_back(top, cleared: dict[Path, bytes]) -> None:
    for path, data in cleared.items():
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


def checked_out_at(top, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if one has."""
    listing = _git(top, "worktree", "list", "--porcelain", check=False).stdout
    folder = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            folder = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}" and folder is not None:
            return folder
    return None


def _move_target(ctx: Context, tip: str, head: str) -> Done:
    """Step e for an item with a target branch (an epic's): the branch moves
    to `tip`. Where it is checked out (the epic's own worktree) that worktree
    moves `--ff-only`, its uncommitted changes committed first; elsewhere the
    ref moves only if it is still at `head`. MainMoved when it moved on."""
    top = ctx.top
    if _unit_busy(ctx.conn, ctx.task["id"]):
        raise Defer()  # a run of the epic started meanwhile: the item waits in the queue (see next_item)
    with worktree.repo_lock(top):
        place = checked_out_at(top, ctx.target)
        if place is not None:
            worktree.save_changes(place, f"VibeTrack: work on {ctx.target} before merging {ctx.ref}")
        now = _git(top, "rev-parse", "--verify", f"refs/heads/{ctx.target}").stdout.strip()
        if now != head and not worktree.is_ancestor(top, now, tip):
            raise MainMoved()
        if place is not None:
            moved = _git(place, "merge", "--ff-only", "--quiet", tip, check=False, timeout=worktree.ADD_TIMEOUT)
        else:
            moved = _git(top, "update-ref", f"refs/heads/{ctx.target}", tip, now, check=False)
        if moved.returncode != 0:
            raise Fail(f"Git refused to move {ctx.target} forward to the merged commit. Nothing was merged.",
                       moved.stderr or moved.stdout)
    return Done(None if now == tip else tip, "", now)


def _what_came_in(ctx: Context, base: str, into: str) -> str:
    """The commits that reached main since the run's base commit, and the
    tasks the queue merged there (their goal matters, not only their text)."""
    conn, top = ctx.conn, ctx.top
    log = _git(top, "log", "--format=%h %s", "--max-count=25", f"{base}..{into}", check=False).stdout.strip()
    lines = [f"- {line}" for line in log.splitlines()]
    merged = []
    rows = conn.execute(
        "SELECT q.merge_sha, q.task_id, t.title, t.number, p.key FROM merge_queue q JOIN tasks t ON t.id = q.task_id "
        "JOIN projects p ON p.id = t.project_id WHERE q.kind = 'merge' AND q.status = 'merged' "
        "AND q.merge_sha IS NOT NULL AND q.task_id != ? ORDER BY q.id DESC LIMIT 30", (ctx.task["id"],)).fetchall()
    for row in rows:
        sha = row["merge_sha"]
        if worktree.is_ancestor(top, sha, into) and not worktree.is_ancestor(top, sha, base):
            merged.append(f"- {store.ref_text(row['key'], row['number'])}: {' '.join(row['title'].split())[:100]} "
                          f"(merged as {sha[:7]})")
    out = ""
    if merged:
        out += "Tasks merged into main since you started (their goal matters as much as their text):\n"
        out += "\n".join(merged[:10]) + "\n\n"
    if lines:
        out += "Commits that came into main since you started:\n" + "\n".join(lines) + "\n"
    return out or "(nothing is listed: main moved, but the commits cannot be read)\n"


def _conflict_message(ctx: Context, files: list[str], base: str, into: str, branch: str) -> str:
    check = (ctx.project["check_command"] or "").strip()
    listing = "\n".join(f"- {name}" for name in files[:30])
    text = (
        f"[merge-queue] Your changes ({ctx.ref}, branch `{branch}`) are being merged into `{into}`. The merge is "
        f"built in a separate worktree, the folder you are in now (branch `{ctx.mbranch}`, made from the latest "
        f"`{into}`), and it is in the middle of `git merge {branch}`: `{into}` moved on since you started, and "
        f"the merge gave conflicts.\n\nConflicting files:\n{listing}\n\n{_what_came_in(ctx, base, into)}\n"
        "Resolve every conflict here so that the intent of BOTH sides survives, not only the text: keep what the "
        "other tasks added AND what you added, and adjust your code to theirs where they changed the same "
        "thing. Then `git add` the files and finish the merge with `git commit --no-edit`. Do not abort the "
        "merge, do not rebase, do not push, do not switch branches."
    )
    if check:
        text += f"\nThen run the project's check and make it pass: `{check}`."
    return text + "\nEnd with the RESULT line as before."


def _fix_message(ctx: Context, check: str, output: str, attempt: int) -> str:
    return (
        f"[merge-queue] The project's check failed on your changes ({ctx.ref}) combined with the latest "
        f"`{ctx.item['into_branch'] or 'main'}`. The merge is built in a separate worktree, the folder you are in "
        f"now (branch `{ctx.mbranch}`). Command: `{check}` (fix attempt {attempt} of {MAX_FIXES}).\n\n"
        f"Output (the end of it):\n{tail(output, 2500)}\n\n"
        "Find the cause (your change may contradict something that came into main) and fix it here. "
        "Run the check again until it passes, commit, and end with the RESULT line as before."
    )


def run_check(command: str, cwd: str, stopping: threading.Event, log_path: Path,
              timeout: float | None = None, env: dict | None = None) -> tuple[bool, str]:
    """Run the project's check in `cwd`. Returns (passed, the end of its output).
    Raises Interrupted when the daemon stops (the process is killed). `env` adds to the environment."""
    from vibetrack import runner

    timeout = CHECK_TIMEOUT_SEC if timeout is None else timeout
    env = {**{k: v for k, v in os.environ.items() if k not in worktree.GIT_ENV_DROP}, **(env or {})}
    if stopping.is_set():
        raise Interrupted()
    with paths.open_private(log_path, "w") as out:
        try:
            proc = subprocess.Popen(["/bin/sh", "-c", command], cwd=cwd, env=env, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            return False, f"the check could not be started: {exc}"
        deadline = time.monotonic() + timeout
        timed_out = False
        while True:
            try:
                code = proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                pass
            if stopping.is_set():
                runner.kill_group(proc.pid)
                proc.wait()
                raise Interrupted()
            if time.monotonic() >= deadline:
                timed_out = True
                runner.kill_group(proc.pid)
                code = proc.wait()
                break
    try:
        output = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        output = ""
    if timed_out:
        output = f"{tail(output, OUTPUT_TAIL)}\n[the check was stopped after {int(timeout // 60) or 1} minutes]"
    return code == 0 and not timed_out, tail(output)


def _merge(ctx: Context) -> None:
    conn, item = ctx.conn, ctx.item
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (item["run_id"],)).fetchone()
    if run is None or not run["branch"]:
        raise Fail("The run's branch is gone (it was discarded), so there is nothing to merge.")
    top, root, branch = ctx.locate(run)
    check = (ctx.project["check_command"] or "").strip()
    ctx.step("prepare")
    if not worktree.branch_exists(top, branch):
        raise Fail("The branch of this run is gone, so there is nothing to merge. Return it to the agent to do "
                   "the task again.")
    if worktree.is_worktree_of(root, top):  # what the agent left uncommitted goes with the branch
        worktree.save_changes(root, f"VibeTrack: changes of run {run['id']} ({ctx.ref})")
    if not _git(top, "rev-list", "--max-count=1", f"{run['base_commit']}..{branch}").stdout.strip():
        raise Done(None)  # the run changed nothing: there is nothing to merge
    if ctx.target and not worktree.branch_exists(top, ctx.target):
        _restart_unit(ctx, top)

    for _ in range(MAX_LOOPS):
        ctx.step("prepare")
        with worktree.repo_lock(top):
            if ctx.target:  # the epic's branch: the working copy is not involved
                if not worktree.branch_exists(top, ctx.target):
                    raise Fail(f"The epic's branch {ctx.target} is gone, so the subtask cannot land in it.")
                into = ctx.target
                head = _git(top, "rev-parse", "--verify", f"refs/heads/{ctx.target}").stdout.strip()
            else:
                into = _preflight(ctx, branch)
                if ctx.dirty == "commit":
                    _save_dirty(ctx)  # step a
                head = worktree.head_commit(top)
        _set(conn, item["id"], into_branch=into)
        ctx.item = item = get_item(conn, item["id"])
        _build(ctx, run, branch, head, into)  # steps b and c
        tip = worktree.head_commit(ctx.mroot)
        if tip == head:
            raise Done(None)  # main has all of it already
        check_data(ctx, branch, head, tip, into)  # step c2
        if check:  # step d
            ctx.step("check")
            ok, output = run_check(check, str(worktree.cwd_in(ctx.mroot, ctx.prefix)), ctx.stopping,
                                   paths.logs_dir() / f"merge-{item['id']}.log")
            if not ok:
                _next_fix(ctx, check, output)
        if not ctx.target:  # the epic's branch reaches main only through its pull request
            check_migrations(ctx, head, tip)  # step d2
        ctx.step("integrate")  # step e
        try:
            raise _move_target(ctx, tip, head) if ctx.target else _move_main(ctx, tip, branch)
        except MainMoved:
            _set(conn, item["id"], loops=item["loops"] + 1)
            continue
    raise Fail(f"{into} kept changing while the merge was prepared ({MAX_LOOPS} rounds). Press Retry when "
               "things are quieter.")


def check_data(ctx: Context, branch: str, head: str, tip: str, into: str) -> None:
    """Step c2: what the merge adds to `into` holds none of the owner's data
    (datacheck.py): no attached file, no new data file, no value from the
    task's attachments. Raises Fail, and the task goes back to its agent to
    take the data out; nothing is merged."""
    try:
        findings = datacheck.scan(ctx.top, head, tip, datacheck.task_attachments(ctx.conn, ctx.task["id"]))
    except datacheck.Unreadable as exc:
        raise Fail(f"The changes could not be checked for the owner's data, so nothing was merged into {into} "
                   f"({exc}). Press Retry.") from None
    if not findings:
        return
    listed = "; ".join(findings)
    raise Fail(f"The changes hold the owner's data, so nothing was merged into {into}: {listed}", "\n".join(findings),
               "data", agent=datacheck.fix_message(f"[merge-queue] Merging your branch `{branch}` into `{into}` "
                                                   "was stopped", findings))


def _restart_unit(ctx: Context, top: Path) -> None:
    """The epic's branch is gone because its pull request ended (nothing had
    landed, or it was merged) before this subtask's changes came: a subtask
    closed by hand and accepted later. The branch starts again from the fresh
    base with a new `collecting` row, so the work gets a pull request. A branch
    missing under a live pull request is not remade here, and neither is the
    branch of an epic whose pull request was merged: what the subtask did
    before that merge is either shipped already (a squash leaves git no way
    to tell) or belongs in a new task, never in a second pull request built
    on the old branch."""
    from vibetrack import delivery  # delivery builds on this module
    unit = delivery.unit_of(ctx.conn, ctx.task)
    last = delivery.latest(ctx.conn, unit["id"])
    if last is not None and last["state"] == "merged":
        raise Fail(f"The pull request of the epic {store.ref_of(ctx.conn, unit['id'])} was merged already, so "
                   "the epic is not opened again for this subtask. If some of its work is missing from main, "
                   "make a new task for it.")
    live = delivery.current(ctx.conn, unit["id"])
    if live is not None and live["state"] in delivery.LIVE:
        raise Fail(f"The epic's branch {ctx.target} is gone, so the subtask cannot land in it.")
    delivery.ensure_integration(ctx.conn, unit, top)


def changes_migrations(ctx: Context, head: str, tip: str) -> bool:
    """Does the merge change the file with the migrations (in any folder of the
    repository), and does that file have `MIGRATIONS` (a project of another kind
    may have a file of that name)?"""
    names = _git(ctx.mroot, "diff", "--name-only", head, tip).stdout.splitlines()
    for name in names:
        if name == MIGRATION_FILE or name.endswith("/" + MIGRATION_FILE):
            shown = _git(ctx.mroot, "show", f"{tip}:{name}", check=False)
            if shown.returncode == 0 and "MIGRATIONS" in shown.stdout:
                return True
    return False


def copy_database(source: Path, target: Path) -> None:
    """A consistent copy of a database in use (SQLite's online backup)."""
    reader = sqlite3.connect(source, timeout=15)
    try:
        writer = sqlite3.connect(target)
        try:
            reader.backup(writer)
        finally:
            writer.close()
    finally:
        reader.close()


def describe_existing(found: list[dict]) -> str:
    kinds = {"table": "table", "index": "index", "trigger": "trigger", "view": "view", "column": "column"}
    return ", ".join(f"{kinds.get(f['kind'], f['kind'])} `{f['name']}` (migration {f['migration']})" for f in found)


def migration_message(ctx: Context, branch: str, number, error: str, existing: list[dict]) -> str:
    which = f"migration {number}" if number else "a migration"
    text = (f"[merge-queue] Merging your branch `{branch}` was stopped: {which} does not apply to the live "
            f"VibeTrack database. The merged code was run on a copy of it and failed with: {error}\n")
    if existing:
        text += (f"\nThe live database already has what the new migration creates: {describe_existing(existing)}. "
                 "Code of a branch ran on it before it was merged. Make the migration idempotent: "
                 "`CREATE TABLE/INDEX IF NOT EXISTS`, `db.add_column_if_missing(conn, table, column, ddl)` (a "
                 "migration may be a function `fn(conn)`), and statements that can run twice without harm.\n")
    else:
        text += ("\nThe migration must apply to the database as it is now, not only to an empty one: make it "
                 "idempotent (`IF NOT EXISTS`, `db.add_column_if_missing`) and check what in the live data it "
                 "does not expect.\n")
    return text + ("\nFix it in your worktree, commit, and end with the RESULT line as before. The user will accept "
                   "the changes again afterwards. Nothing was merged.")


def check_migrations(ctx: Context, head: str, tip: str) -> None:
    """Step d2: when the merge changes the migrations, connect to a copy of the
    live database with the merged code, as the daemon will. Raises Fail (with
    the text for the agent) when that fails; the live database is only read."""
    if not changes_migrations(ctx, head, tip):
        return
    live = paths.db_path()
    if not live.exists():
        return  # no installation here: nothing to protect
    ctx.step("migrations")
    cwd = worktree.cwd_in(ctx.mroot, ctx.prefix)
    with tempfile.TemporaryDirectory(prefix="vibetrack-migrate-") as folder:
        try:
            copy_database(live, Path(folder) / live.name)
        except (sqlite3.Error, OSError) as exc:
            raise Fail("The live database could not be copied to check the migrations on it. Nothing was merged. "
                       "Press Retry.", str(exc)) from exc
        command = shlex.join([*MIGRATION_PYTHON, "-c", MIGRATION_SCRIPT])
        # the merged sources, not the daemon's, and a home that is the copy
        env = {"VIBETRACK_HOME": folder, "PYTHONPATH": str(Path(cwd) / "src"), db.AGENT_RUN_ENV: ""}
        ok, output = run_check(command, str(cwd), ctx.stopping, paths.logs_dir() / f"merge-{ctx.item['id']}-migrations.log",
                               MIGRATION_TIMEOUT_SEC, env)
    if ok:
        return
    result = next((json.loads(line[len(RESULT_MARK):]) for line in reversed(output.splitlines())
                   if line.startswith(RESULT_MARK)), None)
    if result is None:  # it did not get as far as the migrations: not the agent's doing
        raise Fail("The migrations could not be checked on a copy of the live database (the check did not run). "
                   "Nothing was merged. Look at the output below, then press Retry.", output, "migration")
    number, error, existing = result.get("number"), str(result.get("error") or "unknown error"), result.get("existing") or []
    reason = f"migration {number} does not apply to your database: {error}" if number else (
        f"the merged code cannot open your database: {error}")
    if existing:
        reason += f". The live database already has {describe_existing(existing)}: make the migration idempotent"
    run = ctx.conn.execute("SELECT branch FROM runs WHERE id = ?", (ctx.item["run_id"],)).fetchone()
    raise Fail(reason + ". Nothing was merged.", output, "migration",
               agent=migration_message(ctx, (run and run["branch"]) or "your branch", number, error, existing))


def _build(ctx: Context, run, branch: str, head: str, into: str) -> None:
    """Steps b and c: the merge worktree holds the run's branch merged into
    main as of `head`. What the agent did there (a resolved conflict, fixes
    for the check) is kept: a merge already built on `head` is used as it is,
    one built on an older main is merged again on top of the new one."""
    conn, top, mroot, mbranch = ctx.conn, ctx.top, ctx.mroot, ctx.mbranch
    tip_of_branch = _git(top, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
    source = branch
    if worktree.is_worktree_of(mroot, top) and worktree.current_branch(mroot) == mbranch:
        if worktree.in_merge(mroot):  # the agent was asked to settle a conflict here
            left = worktree.conflicted_files(mroot)
            if left:
                _next_round(ctx, left, run["base_commit"], into, branch, "The agent left conflicts in " + _short(left))
            _git(mroot, *_identity(top), "add", "--all")
            done = _git(mroot, *_identity(top), "commit", "--quiet", "--no-edit", check=False,
                        timeout=worktree.ADD_TIMEOUT)
            if done.returncode != 0:
                raise Fail("The merge the agent resolved could not be committed (a commit hook?). Nothing was "
                           "merged.", done.stderr or done.stdout)
        worktree.save_changes(mroot, f"VibeTrack: fixes for merging {ctx.ref}")
        built = worktree.head_commit(mroot)
        if worktree.is_ancestor(top, tip_of_branch, built):
            if worktree.is_ancestor(top, head, built):
                return  # built on the current main: on to the check
            fresh = get_item(conn, ctx.item["id"])
            if (fresh["rounds"] or fresh["fixes"]) and not worktree.is_ancestor(top, built, head):
                source = built  # keep the agent's resolution and fixes
    ctx.step("update")
    worktree.fresh_worktree(top, mroot, mbranch, head)
    ctx.building = True
    title = " ".join(ctx.task["title"].split())[:72]
    merged = _git(mroot, *_identity(top), "merge", "--no-ff", "--no-edit", "-m",
                  f"Merge {ctx.ref} (run {run['id']}): {title}", source, check=False, timeout=worktree.ADD_TIMEOUT)
    if merged.returncode != 0:
        files = worktree.conflicted_files(mroot)
        if not files:
            raise Fail("Git could not merge the branch into the latest main. Nothing was merged.",
                       merged.stderr or merged.stdout)
        ctx.building = False  # the merge stays open in the merge worktree: the agent settles it
        _next_round(ctx, files, run["base_commit"], into, branch, None)
    ctx.building = False


def _person_note(ctx: Context) -> str | None:
    """Why no agent is woken: the task is assigned to a person (see actors.py)."""
    person = actors.task_human(ctx.conn, store.get_task(ctx.conn, ctx.task["id"]))
    return None if person is None else f"This task is assigned to {person['name']}, a person: no agent works on it."


def _next_round(ctx: Context, files: list[str], base: str, into: str, branch: str, why: str | None) -> None:
    """A conflict: wake the agent in the merge worktree. Raises Resolving, or Fail past the limit
    (or at once for a task assigned to a person)."""
    conn, item = ctx.conn, ctx.item
    person = _person_note(ctx)
    if person:
        raise Fail(f"{person} Merging hit conflicts in {_short(files)}; resolve them from the branch "
                   f"{branch} yourself, or assign the task to an agent and return it.",
                   "\n".join(files), "conflict", files)
    fresh = get_item(conn, item["id"])
    if fresh["rounds"] >= MAX_ROUNDS:
        raise Fail(f"The agent could not settle the merge conflicts in {_short(files)} after {MAX_ROUNDS} tries. "
                   "Return the task to the agent with your own hints, or resolve it from the branch "
                   f"{branch} yourself.", "\n".join(files), "conflict", files)
    message = _conflict_message(ctx, files, base, into, branch)
    with db.tx(conn):
        run_id = _queue_agent(conn, ctx.task["id"], "merge_conflict", message)
        if run_id is not None:
            _set(conn, item["id"], status="resolving", step="conflict", rounds=fresh["rounds"] + 1)
            _note(conn, ctx.task["id"], (why + ". " if why else "") +
                  f"Merging into `{into}` hit conflicts in {_short(files)}. The agent was asked to resolve them "
                  f"in the merge worktree (run {run_id}); the merge continues after that. Your working copy "
                  "is not touched.")
    if run_id is None:  # the task has a run again: leave the merge worktree clean and wait
        ctx.building = True
        raise Defer()
    raise Resolving()


def _next_fix(ctx: Context, check: str, output: str) -> None:
    """The check failed: wake the agent in the merge worktree with the output, or give up
    (at once for a task assigned to a person)."""
    conn, item = ctx.conn, ctx.item
    person = _person_note(ctx)
    if person:
        raise Fail(f"{person} The project's check (`{check}`) fails on the changes combined with the latest "
                   "main; nothing was merged. Fix it yourself, or assign the task to an agent and return it.",
                   output, "check")
    fresh = get_item(conn, item["id"])
    if fresh["fixes"] >= MAX_FIXES:
        raise Fail(f"The project's check (`{check}`) still fails after the agent tried to fix it {MAX_FIXES} "
                   "times. Nothing was merged into main. Return it to the agent with your own hints, or look at "
                   "the output below.", output, "check")
    message = _fix_message(ctx, check, output, fresh["fixes"] + 1)
    with db.tx(conn):
        run_id = _queue_agent(conn, ctx.task["id"], "merge_checks", message)
        if run_id is None:
            raise Defer()
        _set(conn, item["id"], status="resolving", step="check", fixes=fresh["fixes"] + 1)
        _note(conn, ctx.task["id"], f"The check `{check}` failed on the changes combined with the latest main. "
                                    f"The agent was asked to fix it (run {run_id}, attempt {fresh['fixes'] + 1} of "
                                    f"{MAX_FIXES}).")
    raise Resolving()


def _revert(ctx: Context) -> None:
    """Take back what a merge brought (`base_sha`..`merge_sha`) as one commit,
    made in the merge worktree on top of the current main; then main moves
    forward to it, as for a merge."""
    conn, item = ctx.conn, ctx.item
    original = get_item(conn, item["revert_of"]) if item["revert_of"] else None
    if original is None or not original["merge_sha"]:
        raise Fail("The merge to revert is not known any more.")
    top = ctx.locate_repo()
    sha = original["merge_sha"]
    base = original["base_sha"] or f"{sha}^1"
    title = " ".join(ctx.task["title"].split())[:72]
    patch_file = paths.logs_dir() / f"revert-{item['id']}.patch"
    for _ in range(MAX_LOOPS):
        ctx.step("revert")
        with worktree.repo_lock(top):
            _preflight(ctx)
            if ctx.dirty == "commit":
                _save_dirty(ctx)
            head = worktree.head_commit(top)
        if not worktree.is_ancestor(top, sha, head):
            raise Fail("That merge is not in your branch any more (the history was changed), so there is "
                       "nothing to revert.")
        worktree.fresh_worktree(top, ctx.mroot, ctx.mbranch, head)
        try:
            # git writes the patch itself: read as text, other encodings and CRLF line ends would not come back
            paths.open_private(patch_file, "w").close()
            _git(top, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--src-prefix=a/", "--dst-prefix=b/", f"--output={patch_file}", sha, base,
                 timeout=worktree.ADD_TIMEOUT)
            if not patch_file.stat().st_size:
                raise Fail("The merge brought no changes, so there is nothing to revert.")
            applied = _git(ctx.mroot, "apply", "--3way", "--index", str(patch_file), check=False,
                           timeout=worktree.ADD_TIMEOUT)
        finally:
            patch_file.unlink(missing_ok=True)
        if applied.returncode != 0:
            raise Fail("Later changes in main touch the same lines, so the merge cannot be reverted by itself. "
                       "Ask the agent to undo it (reply on the task), or revert it by hand.",
                       applied.stderr or applied.stdout)
        _git(ctx.mroot, *_identity(top), "commit", "--quiet", "--no-verify", "-m", f"Revert {ctx.ref}: {title}",
             "-m", f"This takes back what the merge {sha[:12]} brought (from {base[:12]}).",
             timeout=worktree.ADD_TIMEOUT)
        ctx.step("integrate")
        try:
            raise _move_main(ctx, worktree.head_commit(ctx.mroot))
        except MainMoved:
            continue
    raise Fail(f"Main kept changing while the revert was prepared ({MAX_LOOPS} rounds). Press Retry when "
               "things are quieter.")


# --------------------------------------------------- agent runs and recovery


def settle(conn) -> int:
    """Items waiting for an agent: when the agent's run has ended, the item
    goes back in line (the run worked) or fails (it did not). Returns how
    many items moved."""
    moved = 0
    for item in conn.execute("SELECT * FROM merge_queue WHERE status = 'resolving' ORDER BY id").fetchall():
        if store.has_active_run(conn, item["task_id"]):
            continue
        last = conn.execute("SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                            (item["task_id"],)).fetchone()
        what = "check" if item["step"] == "check" else "merge conflict"
        if last is None or not is_merge_run(last):
            reason = f"The agent's run for the {what} is gone, so the merge cannot go on."
        elif last["status"] == "ok" and last["outcome"] != "blocked":
            _set(conn, item["id"], status="queued", step=None, reason=None)
            moved += 1
            continue
        elif last["status"] == "ok":
            reason = (f"The agent says it could not settle the {what}: "
                      f"{tail(last['summary'], 400) or 'no explanation given'}")
        elif last["status"] == "cancelled":
            reason = f"The run that was to settle the {what} was stopped."
        else:
            reason = (f"The agent's run for the {what} ended with {last['status']}: "
                      f"{tail(last['error'], 400) or 'no error recorded'}")
        _abandon(conn, item, reason + " Nothing was merged.", "check" if item["step"] == "check" else "conflict")
        moved += 1
    return moved


def _abandon(conn, item, reason: str, problem: str) -> None:
    """The item fails while it waits for an agent: the merge worktree goes."""
    ctx = Context(conn, item, threading.Event())
    files: list[str] = []
    try:
        ctx.locate_repo()
        if ctx.mroot.is_dir() and worktree.in_merge(ctx.mroot):
            files = worktree.conflicted_files(ctx.mroot)
    except (Fail, worktree.WorktreeError, OSError):
        pass
    _fail(conn, ctx, Fail(reason, "", problem, files))


def recover(conn) -> int:
    """At the start of the daemon: an item a stopped daemon was merging is
    taken back (no merge stays open in the merge worktree; changes it had
    stashed from the working copy are put back) and goes to the queue again.
    Main itself is never in the middle of a merge of ours. Returns how many."""
    stale = conn.execute("SELECT * FROM merge_queue WHERE status = 'merging'").fetchall()
    for item in stale:
        try:
            ctx = Context(conn, item, threading.Event())
            top = ctx.locate_repo()
            if ctx.mroot.is_dir() and worktree.is_worktree_of(ctx.mroot, top):
                worktree.abort_merge(ctx.mroot)
            mine = f"{worktree.STASH_TAG}q{item['id']}-"
            for sha, subject in worktree.stash_entries(top):
                if mine in subject:
                    worktree.Parked(top, "stash", _identity(top), "", tag=subject, sha=sha).restore()
        except (Fail, worktree.WorktreeError, store.Invalid, OSError) as exc:
            print(f"merge queue: could not take back entry {item['id']}: {exc}", flush=True)
        _set(conn, item["id"], status="queued", step=None,
             reason="the daemon was stopped during the merge; it is tried again")
    return len(stale)


def prune_worktrees(conn) -> int:
    """Housekeeping: merge worktrees (`merge-*`) of tasks with no open item
    are removed, with their branches. Returns how many."""
    try:
        entries = [e for e in os.scandir(paths.worktrees_dir()) if e.name.startswith("merge-") and e.is_dir()]
    except OSError:
        return 0
    if not entries:
        return 0
    wanted = {worktree.merge_dir(store.ref_of(conn, row["task_id"])).name for row in conn.execute(
        "SELECT task_id FROM merge_queue WHERE status IN ('queued', 'merging', 'resolving')")}
    removed = 0
    for entry in entries:
        if entry.name in wanted:
            continue
        place = worktree.locate(entry.path)
        if place is None or not worktree.is_worktree_root(entry.path):
            continue  # not a worktree: not ours to delete
        branch = worktree.current_branch(entry.path)
        main = worktree.common_dir(entry.path)
        try:
            worktree.remove(entry.path, branch=branch if branch and branch.startswith("merge/") else None)
            removed += 1
        except worktree.WorktreeError as exc:
            print(f"housekeeping: merge worktree {entry.name} ({main}): {exc}", flush=True)
    return removed
