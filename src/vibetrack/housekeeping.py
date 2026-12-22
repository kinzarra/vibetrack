"""Keeps the data folder from growing without bound.

Four things grow by themselves (and so do expired login sessions, which are
deleted: see `session.prune`): the log of every run (`logs/run-<id>.jsonl`,
the whole `claude` stream), `daemon.log` (what launchd collects from the
daemon's stdout and stderr), attachments and the git worktrees of runs. The daemon calls `run` at start
and then about once an hour.

How long things are kept comes from `settings.py` (`settings.json`, or the
`VIBETRACK_LOG_DAYS` / `VIBETRACK_ATTACH_DAYS` environment variables).

Logs: nothing in the database is touched; a run whose log file is gone keeps
its status, summary and error, and its page says the log is missing.
Attachments: the originals of tasks closed long ago are deleted and their
rows marked archived, with a small preview kept (see `attachments.py`).
Worktrees: a run's worktree (`worktrees/<run id>`, see `worktree.py`) that no
run uses and that was not touched for `worktree_days` days is removed. What
was not committed in it is committed to its branch first, and the branch
stays, so nothing the agent did is lost; a later run that continues its
session checks the worktree out again from the branch.
"""

import os
import re
import sys
import time
from pathlib import Path

from vibetrack import attachments, db, paths, session, settings, siderepos, worktree

LOG_DAYS_ENV = settings.SETTINGS["log_days"].env
DEFAULT_LOG_DAYS = settings.SETTINGS["log_days"].default
ATTACH_DAYS_ENV = settings.SETTINGS["attach_days"].env
INTERVAL_SEC = 3600
DAEMON_LOG_MAX = 5 * 1024 * 1024
# a run's log, the output of a merge check, or the settings of a run too long for its command line
RUN_LOG = re.compile(r"(run-\d+\.jsonl|merge-\d+\.log|settings-[a-z0-9-]+\.json)")
RUN_WORKTREE = re.compile(r"\d+(-[A-Za-z0-9._-]+)?")  # a run's, or one of its other repositories (siderepos.py)


def log_days() -> int:
    """How many days a run's log is kept; 0 keeps them forever."""
    return settings.days("log_days")


def attach_days() -> int:
    """How many days after a task closed its attachments' originals are kept; 0 keeps them."""
    return settings.days("attach_days")


def worktree_days() -> int:
    """How many days an unused worktree is kept; 0 keeps them forever."""
    return settings.days("worktree_days")


def prune_run_logs(conn, now: float | None = None, days: int | None = None) -> int:
    """Delete run logs not written to for `days` days. A run that is queued or
    running keeps its log whatever its age. Returns how many files were removed."""
    days = log_days() if days is None else days
    if days <= 0:
        return 0
    cutoff = (time.time() if now is None else now) - days * 86400
    active = {
        row["log_path"]
        for row in conn.execute(
            "SELECT log_path FROM runs WHERE status IN ('queued', 'running') AND log_path IS NOT NULL"
        )
    }
    removed = 0
    try:
        entries = list(os.scandir(paths.logs_dir()))
    except OSError:
        return 0
    for entry in entries:
        if not RUN_LOG.fullmatch(entry.name) or entry.path in active:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def prune_sessions(conn, now: float | None = None) -> int:
    """Delete the login sessions that expired (they no longer log anyone in).
    Returns how many were removed."""
    return session.prune(conn, None if now is None else int(now))


def prune_worktrees(conn, now: float | None = None, days: int | None = None) -> int:
    """Remove the worktrees nobody uses: no queued or running run works in
    one or is about to continue the session of one, and either every task
    that ran in it is closed (Done or Canceled) or nothing touched them (the
    folder, or a run in it) for `days` days. A closed task's worktree goes
    at the next housekeeping: each one holds its own `.venv`, and macOS scans
    every new file in them. The branch stays, so a reopened task checks it
    out again. Returns how many were removed."""
    days = worktree_days() if days is None else days
    if days <= 0:
        return 0
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    in_use = set()
    for row in conn.execute(
        "SELECT worktree FROM runs WHERE status IN ('queued', 'running') AND worktree IS NOT NULL "
        "UNION SELECT w.worktree FROM runs q JOIN runs w ON w.session_id = q.resume_session "
        # running too: a run is claimed a moment before it records the worktree it takes up
        "WHERE q.status IN ('queued', 'running') AND w.worktree IS NOT NULL "
        "UNION SELECT r.worktree FROM merge_queue m JOIN runs r ON r.task_id = m.task_id "
        "WHERE m.status IN ('queued', 'merging', 'resolving') AND r.worktree IS NOT NULL"
    ):
        in_use.add(os.path.realpath(row["worktree"]))
    last_run = {
        os.path.realpath(row["worktree"]): row["last"]
        for row in conn.execute(
            "SELECT worktree, max(coalesce(finished_at, started_at, queued_at)) AS last FROM runs "
            "WHERE worktree IS NOT NULL GROUP BY worktree"
        )
    }
    closed = {
        os.path.realpath(row["worktree"])
        for row in conn.execute(
            "SELECT r.worktree FROM runs r JOIN tasks t ON t.id = r.task_id WHERE r.worktree IS NOT NULL "
            "GROUP BY r.worktree HAVING min(t.status IN ('done', 'canceled')) = 1"
        )
    }
    # the worktrees of the other repositories (siderepos.py) go with their run's
    for row in conn.execute(
        "SELECT r.side_worktrees, r.status, coalesce(r.finished_at, r.started_at, r.queued_at) AS last, "
        "t.status IN ('done', 'canceled') AS shut FROM runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.side_worktrees IS NOT NULL"
    ):
        for side in siderepos.recorded(row):
            real = os.path.realpath(side["root"])
            if row["status"] in ("queued", "running"):
                in_use.add(real)
            last_run[real] = max(last_run.get(real) or 0, row["last"] or 0)
            if row["shut"]:
                closed.add(real)
    try:
        entries = list(os.scandir(paths.worktrees_dir()))
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        try:
            if not RUN_WORKTREE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
                continue
            real = os.path.realpath(entry.path)
            if real in in_use:
                continue
            if real not in closed and max(entry.stat().st_mtime, last_run.get(real) or 0) >= cutoff:
                continue
            if not worktree.is_worktree_root(entry.path):
                continue  # not a worktree (any more): not ours to delete
            if worktree.processes_in(entry.path):
                continue  # a server the agent left running lives there: next time
            try:
                worktree.save_changes(entry.path, f"VibeTrack: unsaved changes of run {entry.name}, kept before cleanup")
            except worktree.WorktreeError as exc:
                # not saved, so not removed: the changes are all there is
                print(f"housekeeping: worktree {entry.name} kept: {exc}", flush=True)
                continue
            worktree.remove(entry.path)
            removed += 1
        except (OSError, worktree.WorktreeError) as exc:
            print(f"housekeeping: worktree {entry.name}: {exc}", flush=True)
    return removed


def prune_merged_branches(conn, now: float | None = None, days: int | None = None) -> int:
    """The branch of a run the merge queue merged stays for `days` days (the
    worktree went at once), then it is deleted. Returns how many were deleted.
    Only a branch of ours (`vibetrack/...`) that is in the history of the
    branch it was merged into is touched."""
    days = worktree_days() if days is None else days
    if days <= 0:
        return 0
    now = time.time() if now is None else now
    cutoff = int(now - days * 86400)
    removed = 0
    rows = conn.execute(
        "SELECT q.id, q.task_id, q.merge_sha, r.id AS run_id, r.branch FROM merge_queue q JOIN runs r ON r.id = q.run_id "
        "WHERE q.kind = 'merge' AND q.status IN ('merged', 'reverted') AND q.merge_sha IS NOT NULL "
        "AND q.finished_at < ? AND r.branch IS NOT NULL AND r.worktree IS NULL", (cutoff,)).fetchall()
    for row in rows:
        try:
            if not row["branch"].startswith("vibetrack/"):
                continue
            folder = conn.execute(
                "SELECT r.path FROM tasks t JOIN repos r ON r.project_id = t.project_id WHERE t.id = ? "
                "ORDER BY (r.id = t.repo_id) DESC, r.id LIMIT 1", (row["task_id"],)).fetchone()
            place = worktree.locate(folder["path"]) if folder and Path(folder["path"]).is_dir() else None
            if place is None:
                continue
            with worktree.repo_lock(place.top):
                if worktree.branch_exists(place.top, row["branch"]):
                    worktree.run_git(place.top, "branch", "-D", row["branch"], check=False)
            # the run no longer shows a branch that is gone
            conn.execute("UPDATE runs SET branch = NULL WHERE id = ? AND worktree IS NULL", (row["run_id"],))
            removed += 1
        except (OSError, worktree.WorktreeError) as exc:
            print(f"housekeeping: branch {row['branch']}: {exc}", flush=True)
    return removed


def rotate_daemon_log(max_bytes: int = DAEMON_LOG_MAX) -> bool:
    """When `daemon.log` is over `max_bytes` and this process is the one
    writing to it (launchd points stdout and stderr there), move it to
    `daemon.log.1` (replacing the previous one) and carry on in a fresh file.
    At most about twice `max_bytes` stays on disk. Returns True if it rotated."""
    path = paths.daemon_log_path()
    try:
        info = path.stat()
        if info.st_size <= max_bytes:
            return False
        if any(os.fstat(fd).st_ino != info.st_ino or os.fstat(fd).st_dev != info.st_dev for fd in (1, 2)):
            return False  # started from a terminal: the log is not ours to rotate
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
        os.replace(path, path.with_name(path.name + ".1"))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, paths.PRIVATE_FILE)
        try:
            os.dup2(fd, 1)
            os.dup2(fd, 2)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def clean_attachments(conn, everything: bool = False, now: int | None = None) -> dict:
    """Move old-layout files, archive the attachments of tasks closed longer
    than the setting allows (`everything`: of every closed task, the "Clean up
    now" button) and delete files no row refers to."""
    days = None if everything else attach_days()
    out = {"moved": 0, "archived": 0, "freed": 0}
    out["moved"] = attachments.migrate_files(conn)["moved"]
    archived = attachments.archive_closed(conn, days, now)
    out["archived"] = archived["archived"]
    out["freed"] = archived["freed"] + attachments.sweep_orphans(conn)
    return out


def storage(conn) -> dict:
    """Bytes on disk, for `vibetrack status` and the Home page."""
    files = attachments.usage(conn)
    return {"attachments": files["total"], "attachments_closed": files["closed"],
            "logs": attachments.folder_size(paths.logs_dir())}


VACUUM_KEY = "last_vacuum"
VACUUM_EVERY_SEC = 7 * 24 * 3600
VACUUM_FREE_SHARE = 0.2  # rewrite the file when a fifth of it is free pages


def vacuum_if_worth_it(conn, now: float | None = None) -> bool:
    """Compact the database file at most once a week, when enough of it is
    free pages and no run is working (VACUUM takes the write lock for a moment)."""
    now = time.time() if now is None else now
    last = float(db.get_meta(conn, VACUUM_KEY) or 0)
    if now - last < VACUUM_EVERY_SEC:
        return False
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    busy = conn.execute("SELECT 1 FROM runs WHERE status IN ('queued', 'running') LIMIT 1").fetchone()
    if busy or not pages or free / pages < VACUUM_FREE_SHARE:
        db.set_meta(conn, VACUUM_KEY, str(int(now)))  # look again next week
        return False
    conn.execute("VACUUM")
    db.set_meta(conn, VACUUM_KEY, str(int(now)))
    return True


BACKUP_KEY = "last_backup"
BACKUP_EVERY_SEC = 24 * 3600
BACKUP_RETRY_SEC = 3600  # a backup that failed (a full disk) is tried again after this, not a day later


def daily_backup(conn, now: float | None = None) -> bool:
    """A copy of the database once a day, in `~/.vibetrack/backups` (the last
    seven are kept, see db.backup). Restore: stop the daemon, copy one over
    vibetrack.db, start it again."""
    now = time.time() if now is None else now
    if now - float(db.get_meta(conn, BACKUP_KEY) or 0) < BACKUP_EVERY_SEC:
        return False
    made = db.backup(conn, paths.db_path(), "daily-" + time.strftime("%Y%m%d-%H%M", time.localtime(now)))
    done_at = now if made is not None else now - BACKUP_EVERY_SEC + BACKUP_RETRY_SEC
    db.set_meta(conn, BACKUP_KEY, str(int(done_at)))
    return made is not None


def run(conn) -> dict:
    """One round of cleanup; never raises (a full disk must not stop the scheduler)."""
    out = {"logs_removed": 0, "daemon_log_rotated": False, "attachments": None, "worktrees_removed": 0,
           "sessions_removed": 0}
    try:
        db.ensure_indexes(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: indexes: {exc!r}", flush=True)
    try:
        out["backed_up"] = daily_backup(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: backup: {exc!r}", flush=True)
    try:
        out["vacuumed"] = vacuum_if_worth_it(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: vacuum: {exc!r}", flush=True)
    try:
        out["sessions_removed"] = prune_sessions(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: sessions: {exc!r}", flush=True)
    try:
        out["logs_removed"] = prune_run_logs(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: run logs: {exc!r}", flush=True)
    try:
        out["worktrees_removed"] = prune_worktrees(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: worktrees: {exc!r}", flush=True)
    try:
        from vibetrack import mergequeue  # imports runner, which imports this module's neighbours

        out["merge_worktrees_removed"] = mergequeue.prune_worktrees(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: merge worktrees: {exc!r}", flush=True)
    try:
        out["branches_removed"] = prune_merged_branches(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: merged branches: {exc!r}", flush=True)
    try:
        out["attachments"] = clean_attachments(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: attachments: {exc!r}", flush=True)
    try:
        out["daemon_log_rotated"] = rotate_daemon_log()
    except Exception as exc:  # noqa: BLE001
        print(f"housekeeping: daemon log: {exc!r}", flush=True)
    return out
