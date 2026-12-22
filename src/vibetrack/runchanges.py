"""What a run changed in its git worktree, and what a person does about it:
accept it (put the run's branch in the merge queue, see mergequeue.py, which
merges it into the branch of their own working copy) or discard it.

The git work is in `worktree.py`; this module ties it to tasks and runs: which
run and repository, who may do what, the status and the comment that follow.
Both actions refuse while the agent has a queued or running run on the task
(and discard while the merge queue works on it); they fail with
`store.Invalid` (a message fit to show) leaving the repository as it was.
Accepting runs no git at all: it writes a row, the daemon merges.
"""

import time
from pathlib import Path

from vibetrack import actors, db, mergequeue, paths, store, worktree

BRANCH_PREFIX = "vibetrack/"
# Overlaps are worked out when a page asks, from the file names of each branch
# (`worktree.changed_files`), and remembered for a few seconds: a board and its
# refreshes ask again and again. At most OVERLAP_RUNS branches are compared.
OVERLAP_RUNS = 40
OVERLAP_TTL_SEC = 15
OVERLAP_FILES_SHOWN = 5
_files: dict[tuple, tuple[float, frozenset]] = {}
BUSY = "The agent is running this task. Wait for the run to finish before accepting or discarding its changes."


def latest_run(conn, task_id: int):
    """The newest run of the task that worked in a worktree (and still has one on record)."""
    return conn.execute(
        "SELECT * FROM runs WHERE task_id = ? AND branch IS NOT NULL AND base_commit IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()


def repo_top(conn, task_id: int) -> Path:
    """The top folder of the git repository the task's runs work from."""
    folder = store.task_repo_path(conn, task_id)
    if folder is None or not Path(folder).is_dir():
        raise store.Invalid(f"the repository of this task is not there: {folder or 'none set'}")
    place = worktree.locate(folder)
    if place is None:
        raise store.Invalid(f"{folder} is not a git repository, so there is no run branch to merge")
    return place.top


def _check_run(run) -> tuple[Path, str]:
    """The worktree folder and branch of a run, checked to be ours before git
    or the file system is asked to remove anything."""
    root, branch = Path(run["worktree"] or ""), run["branch"] or ""
    if not branch.startswith(BRANCH_PREFIX):
        raise store.Invalid(f"run {run['id']} has an unexpected branch name, so it is left alone: {branch!r}")
    if run["worktree"] and root.resolve().parent != paths.worktrees_dir().resolve():
        raise store.Invalid(f"run {run['id']} has its worktree outside VibeTrack's data folder, so it is left alone")
    return root, branch


def inspect(conn, run) -> dict:
    """The changes of a run for the Review panel and the CLI. Never raises:
    `error` says why they cannot be shown. `behind` is how many commits the
    branch of the user's working copy has that the run's base lacks (main
    moved on while the agent worked), `into` the name of that branch."""
    out = {"run": run, "branch": run["branch"], "root": run["worktree"], "changes": None,
           "error": None, "base": run["base_commit"], "behind": 0, "into": None}
    try:
        top = repo_top(conn, run["task_id"])
        root = Path(run["worktree"]) if run["worktree"] else None
        out["changes"] = worktree.changes(top, run["base_commit"], run["branch"], root)
        out["behind"] = worktree.commits_behind(top, run["base_commit"])
        out["into"] = worktree.current_branch(top)
    except (store.Invalid, worktree.WorktreeError) as exc:
        out["error"] = str(exc)
    return out


def _target(conn, task_id: int, closed_ok: bool = False):
    """The task and its latest run, for an action of the Review panel. `closed_ok`:
    a Done task whose changes were never merged shows the panel too (`stranded`)."""
    task = store.get_task(conn, task_id)
    if task["kind"] != "once":
        raise store.Invalid("only a one-off task has changes to accept")
    if store.has_active_run(conn, task_id):
        raise store.Invalid(BUSY)
    if task["status"] != "review" and not (closed_ok and task["status"] == "done"):
        raise store.Invalid("This task is not in Review any more. Reload the page.")
    run = latest_run(conn, task_id)
    if run is None:
        raise store.Invalid("This task has no run with changes to accept or discard.")
    return task, run


def _forget(conn, run) -> None:
    """The worktree and branch are gone: no run of the task shows them any more."""
    conn.execute("UPDATE runs SET worktree = NULL, branch = NULL WHERE task_id = ? AND branch = ?",
                 (run["task_id"], run["branch"]))


def accept(conn, task_id: int) -> dict:
    """Accept the task's changes: put them in the merge queue. Returns
    {"id", "position", "new"}; the daemon merges them in turn, settling
    conflicts and failing checks with the agent (see mergequeue.py)."""
    return mergequeue.enqueue(conn, task_id)


def discard(conn, task_id: int) -> None:
    """Throw the run's changes away: remove its worktree and branch. The
    user's working copy is not touched. The task stays in Review, so the
    person can still reply to the agent or close it: moving it to To do would
    queue the agent again by itself, which a discard must not do. A Done task
    whose changes were never merged stays Done."""
    task, run = _target(conn, task_id, closed_ok=True)
    if mergequeue.active_item(conn, task_id) is not None:
        raise store.Invalid("The merge queue is working on these changes. Wait for it, or remove them from the queue first.")
    root, branch = _check_run(run)
    top = repo_top(conn, task_id)
    try:
        worktree.remove(root, repo=top, branch=branch)
        if worktree.branch_exists(top, branch):
            raise worktree.WorktreeError(f"branch {branch} could not be deleted")
    except worktree.WorktreeError as exc:
        raise store.Invalid(f"could not discard the changes: {exc}") from None
    with db.tx(conn):
        store.add_comment(
            conn, task_id,
            f"Discarded the changes of run {run['id']}: removed the worktree and the branch `{branch}`. "
            "Your working copy was not touched.", actors.system_id(conn))
        _forget(conn, run)


# ------------------------------------------------------------- overlaps


def unmerged_runs(conn) -> list:
    """The latest run with a branch of every task still being worked on (To do,
    In progress, Blocked, Review) whose branch is not merged or discarded yet: newest first."""
    return conn.execute(
        # from the open tasks to their latest run with a branch (`runs_by_task`),
        # not through every run that has one
        "SELECT r.*, p.key, t.id AS tid, t.number AS tnum FROM tasks t JOIN projects p ON p.id = t.project_id "
        "JOIN runs r ON r.id = (SELECT max(id) FROM runs WHERE task_id = t.id "
        "AND branch IS NOT NULL AND base_commit IS NOT NULL) "
        "WHERE t.kind = 'once' AND t.status IN ('todo', 'in_progress', 'blocked', 'review') "
        "AND NOT EXISTS (SELECT 1 FROM merge_queue q WHERE q.run_id = r.id AND q.kind = 'merge' "
        "AND q.status IN ('merged', 'reverted')) "
        "ORDER BY r.id DESC LIMIT ?", (OVERLAP_RUNS,),
    ).fetchall()


def run_files(top: Path, run) -> frozenset[str] | None:
    """The files a run's branch changes, or None when git cannot tell."""
    key = (str(top), run["id"], run["branch"], run["base_commit"])
    seen = _files.get(key)
    if seen is not None and time.monotonic() - seen[0] < OVERLAP_TTL_SEC:
        return seen[1]
    try:
        root = Path(run["worktree"]) if run["worktree"] else None
        files = worktree.changed_files(top, run["base_commit"], run["branch"], root)
    except worktree.WorktreeError:
        return None
    if len(_files) > 4 * OVERLAP_RUNS:
        _files.clear()
    _files[key] = (time.monotonic(), files)
    return files


def overlaps(conn) -> dict[int, list[dict]]:
    """Task id -> the other tasks whose unmerged branches change some of the
    same files, in the same repository: [{"ref", "task_id", "files"}] (a few
    shared file names). Parallel runs do not block each other; this only tells
    the person where the merge will have to settle a conflict."""
    runs = unmerged_runs(conn)
    if len(runs) < 2:
        return {}
    tops: dict[str, Path | None] = {}
    by_repo: dict[str, list] = {}
    for run in runs:
        folder = store.task_repo_path(conn, run["task_id"])
        if folder is None:
            continue
        if folder not in tops:
            try:
                place = worktree.locate(folder) if Path(folder).is_dir() else None
            except worktree.WorktreeError:
                place = None
            tops[folder] = place.top if place else None
        top = tops[folder]
        if top is None:
            continue
        files = run_files(top, run)
        if files:
            by_repo.setdefault(str(top), []).append((run, files))
    found: dict[int, list[dict]] = {}
    for group in by_repo.values():
        for run, files in group:
            for other, theirs in group:
                shared = sorted(files & theirs)
                if other["task_id"] != run["task_id"] and shared:
                    found.setdefault(run["task_id"], []).append({
                        "ref": store.ref_text(other["key"], other["tnum"]), "task_id": other["task_id"],
                        "files": shared[:OVERLAP_FILES_SHOWN], "more": max(0, len(shared) - OVERLAP_FILES_SHOWN),
                    })
    for items in found.values():
        items.sort(key=lambda item: item["task_id"])
    return found


def is_empty(conn, run) -> bool:
    """The run changed nothing since its base commit (no commits, nothing uncommitted)."""
    found = inspect(conn, run)
    return found["changes"] is not None and found["changes"].empty


def close_empty(conn, task_id: int) -> None:
    """Close a task whose run changed nothing: the worktree and the branch go
    (they hold nothing), the task moves to Done. Refused if the run did change something."""
    task, run = _target(conn, task_id)
    root, branch = _check_run(run)
    if not is_empty(conn, run):
        raise store.Invalid("The agent changed files in this run, so it cannot be closed as empty. Reload the page.")
    top = repo_top(conn, task_id)
    try:
        worktree.remove(root, repo=top, branch=branch)
    except worktree.WorktreeError as exc:
        raise store.Invalid(f"could not remove the empty worktree: {exc}") from None
    with db.tx(conn):
        store.set_status(conn, task_id, "done")
        store.add_comment(conn, task_id, f"Closed: run {run['id']} changed nothing. "
                          f"The worktree and the branch `{branch}` are removed.", actors.system_id(conn))
        _forget(conn, run)


def keep(conn, task_id: int) -> None:
    """Close the task without merging what its run changed: the person's
    choice, when the result is not the branch (a rendered file, an answer, an
    experiment). The task moves to Done; the branch stays as it is, with
    everything on it, and is not reported as work left behind (`stranded`).
    Accept and Discard stay on the task's page for a change of mind."""
    task, run = _target(conn, task_id)
    if mergequeue.active_item(conn, task_id) is not None:
        raise store.Invalid("The merge queue is working on these changes. Wait for it, or remove them from the "
                            "queue first.")
    _, branch = _check_run(run)
    with db.tx(conn):
        conn.execute("UPDATE runs SET kept_at = ? WHERE task_id = ? AND branch = ?", (db.now(), task_id, branch))
        store.set_status(conn, task_id, "done")
        store.add_comment(conn, task_id, f"Closed without merging: nothing was merged, and the changes of run "
                          f"{run['id']} stay on the branch `{branch}`.", actors.system_id(conn))


EMPTY_REPLY = ("Your last run finished without changing any file. Do the task and make the changes, "
               "or say exactly what blocks you and end with `RESULT: BLOCKED`.")


def send_back(conn, task_id: int, reason: str) -> int:
    """Send the task back to its agent with a note that says why: `empty`
    (the run changed nothing). The agent continues its session in its
    worktree. Returns the run. (A merge that fails goes back to the agent
    from the merge queue, see `mergequeue.return_to_agent`.)"""
    task, run = _target(conn, task_id)
    if reason != "empty":
        raise store.Invalid("unknown reason to send the task back")
    if not is_empty(conn, run):
        raise store.Invalid("The agent changed files in this run. Reload the page.")
    return store.send_to_agent(conn, task_id, EMPTY_REPLY)


# ------------------------------------------------ closed, but never merged

# Whether a run's branch holds changes is asked of git only for the few tasks
# the database cannot clear (Done, latest run with a branch, no merge of that
# run recorded), and remembered for a minute: the epic page, the board's chips,
# the delivery worker and the task queue ask again and again.
CHANGES_TTL_SEC = 60
_changed: dict[tuple, tuple[float, bool]] = {}


def has_changes(conn, run) -> bool:
    """The run's branch (or its worktree) holds something its base lacks. False
    when git cannot tell: an unreadable repository never blocks anything. But
    a worktree git reads and cannot save (`worktree.changes`) holds changes."""
    found = inspect(conn, run)
    if found["changes"] is None:
        return _dirty(run)
    if found["changes"].empty:
        return False
    return not landed_by_another_way(conn, run)


def _dirty(run) -> bool:
    """The run's worktree is there and has something uncommitted in it."""
    root = Path(run["worktree"]) if run["worktree"] else None
    try:
        return (root is not None and worktree.is_worktree_root(root)
                and bool(worktree.run_git(root, "status", "--porcelain").stdout.strip()))
    except worktree.WorktreeError:
        return False


def landed_by_another_way(conn, run) -> bool:
    """The commits of the run's branch are already in the branch its work is
    meant for, though no merge of this run is recorded: another task's branch
    was built on top of it and merged (agents of an epic do that when the
    epic's branch lacks what they need), or the person merged it by hand.
    A subtask whose epic's pull request was merged counts as landed: the
    epic's branch is gone, and Accept could not land the work anywhere
    (`delivery.unit_merged`). The run's own branch is never the target: a
    working copy that has it checked out does not make its work merged."""
    from vibetrack import delivery  # delivery builds on this module

    try:
        task = store.get_task(conn, run["task_id"])
        if delivery.unit_merged(conn, task):
            return True
        top = repo_top(conn, run["task_id"])
        target = (delivery.integration_branch(conn, delivery.unit_of(conn, task))
                  if delivery.is_subtask_of_unit(conn, task) else worktree.current_branch(top))
        if not target or target == run["branch"]:
            return False
        if not worktree.branch_exists(top, run["branch"]) or not worktree.branch_exists(top, target):
            return False
        root = Path(run["worktree"]) if run["worktree"] else None
        if root is not None and root.is_dir() and worktree.run_git(root, "status", "--porcelain").stdout.strip():
            return False  # something the agent left uncommitted is in no branch at all
        tip = worktree.run_git(top, "rev-parse", run["branch"]).stdout.strip()
        if tip == run["base_commit"]:
            return False  # no commit of its own: the changes are only in the worktree
        return worktree.is_ancestor(top, run["branch"], target)
    except (store.Invalid, store.NotFound, worktree.WorktreeError):
        return False


def _has_changes_cached(conn, run) -> bool:
    key = (store.task_repo_path(conn, run["task_id"]), run["id"], run["branch"], run["base_commit"], run["worktree"])
    seen = _changed.get(key)
    if seen is not None and time.monotonic() - seen[0] < CHANGES_TTL_SEC:
        return seen[1]
    answer = has_changes(conn, run)
    if len(_changed) > 500:
        _changed.clear()
    _changed[key] = (time.monotonic(), answer)
    return answer


def unmerged_run(conn, task_id: int):
    """The task's latest run with a branch when no merge of it is recorded
    (merged, or merged and reverted), else None. Database only; a merge that
    is still queued does not count as merged. A discarded branch is cleared
    from its runs (`_forget`), and so is a merged one after `worktree_days`."""
    run = latest_run(conn, task_id)
    if run is None or conn.execute(
            "SELECT 1 FROM merge_queue WHERE run_id = ? AND kind = 'merge' AND status IN ('merged', 'reverted')",
            (run["id"],)).fetchone() is not None:
        return None
    return run


def stranded(conn, task_ids) -> dict[int, dict]:
    """Done tasks among `task_ids` whose latest run has changes that never
    reached their branch (a person closed them by hand without Accept), as
    task id -> {"id", "ref", "title", "queued"} (`queued`: Accept was pressed
    since, the merge queue has it). One query; git only for the tasks it
    cannot clear, see `_has_changes_cached`."""
    ids = list(task_ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT r.*, t.title AS task_title, t.number AS tnum, p.key FROM tasks t "
        "JOIN projects p ON p.id = t.project_id "
        "JOIN runs r ON r.id = (SELECT max(id) FROM runs WHERE task_id = t.id "
        "AND branch IS NOT NULL AND base_commit IS NOT NULL) "
        f"WHERE t.id IN ({marks}) AND t.kind = 'once' AND t.status = 'done' "
        "AND r.kept_at IS NULL "  # closed without merging on purpose (`keep`): not left behind
        "AND NOT EXISTS (SELECT 1 FROM merge_queue q WHERE q.run_id = r.id AND q.kind = 'merge' "
        "AND q.status IN ('merged', 'reverted')) ORDER BY t.id", ids).fetchall()
    out = {}
    for run in rows:
        if _has_changes_cached(conn, run):
            out[run["task_id"]] = {"id": run["task_id"], "ref": store.ref_text(run["key"], run["tnum"]),
                                   "title": run["task_title"],
                                   "queued": mergequeue.active_item(conn, run["task_id"]) is not None}
    return out


def carried_by_pull_request(conn, task) -> bool:
    """The task's work leaves by a pull request of its own, which exists: it
    is not stranded on its branch, and the merge on the host closes the task."""
    from vibetrack import delivery  # delivery builds on this module
    return (delivery.is_pr_task(conn, task) and not delivery.is_subtask_of_unit(conn, task)
            and delivery.latest(conn, task["id"]) is not None)


def must_accept(conn, task_id: int) -> bool:
    """Approve alone would be refused by `before_done`: the task waits in
    Review with changes on its run's branch that nothing carries anywhere
    (no merge queue entry, no pull request, not an epic's subtask). The
    Review panel then offers Accept in place of Approve. Reads git; changes
    nothing."""
    from vibetrack import delivery  # delivery builds on this module

    task = store.get_task(conn, task_id)
    if task is None or task["kind"] != "once" or task["status"] != "review" or store.has_active_run(conn, task_id):
        return False
    run = unmerged_run(conn, task_id)
    if run is None or mergequeue.active_item(conn, task_id) is not None:
        return False
    if delivery.is_subtask_of_unit(conn, task) or carried_by_pull_request(conn, task):
        return False
    return has_changes(conn, run)


def before_done(conn, task_id: int) -> str | None:
    """A person closes a task (Done) whose latest run has changes that are
    neither merged nor discarded. Called by `store` before it changes the
    status, outside any transaction (git is read here, for this one task).

    * A subtask of an epic that becomes one pull request: closing it is
      taken as Accept. Its changes go to the merge queue (into the epic's
      branch) and the task stays in Review until they land, as after Accept.
      Returns the sentence that says so.
    * Any other task whose changes would be left on their branch (a `local`
      project, or a task of a `pr` project with no pull request of its own):
      refused with `store.Invalid`, the status stays. Merging by surprise is
      not done; the person chooses Accept or Discard.
    * Otherwise None: close as before (nothing changed, the changes are
      merged or in the merge queue already, or a pull request carries them)."""
    from vibetrack import delivery  # delivery builds on this module

    task = store.get_task(conn, task_id)
    if task["kind"] != "once" or task["status"] in store.CLOSED_STATUSES or store.has_active_run(conn, task_id):
        return None  # nothing new to say; `store` refuses a busy task by itself
    run = unmerged_run(conn, task_id)
    if run is None or mergequeue.active_item(conn, task_id) is not None:
        return None
    subtask = delivery.is_subtask_of_unit(conn, task)
    if not subtask and carried_by_pull_request(conn, task):
        return None
    if not has_changes(conn, run):
        return None
    ref = store.ref_of(conn, task_id)
    if subtask and task["status"] == "review":
        mergequeue.enqueue(conn, task_id)
        into = delivery.merge_target(conn, task_id)
        said = (f"{ref} has changes that are not merged yet: they were put in the merge queue. The task "
                f"closes by itself once they land in `{into}`.")
        with db.tx(conn):
            store.add_comment(conn, task_id, f"Moved to Done by hand. {said}", actors.system_id(conn))
        return said
    raise store.Invalid(
        f"{ref} has changes that are not merged yet, so it was not closed. In its Review panel choose Accept "
        "(they go to the merge queue and the task closes once they are merged) or Discard (they are thrown "
        "away; then close it)." + ("" if task["status"] == "review" else " Move it to Review first."))
