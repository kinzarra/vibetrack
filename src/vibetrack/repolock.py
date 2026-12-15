"""Folder locks: two runs never change the same files in place at once.

One model for every way a run starts (the To do queue, a recurring schedule,
Run, a reply to the agent, a continuation after a restart): the To do queue
(taskqueue.py) uses it to decide what to start, the scheduler to decide what
to hand a worker, and the runner checks it again when it claims a run.

What a run holds (a `Layout`), as lock keys (real paths, `Path.resolve()`:
`~`, symlinks and `..` taken out):

  * isolated: the project's first repository (the task's own one) when it is
    in a git repository. The run works in a git worktree of it (see
    worktree.py), so it never changes the user's folder. Both the folder and
    the top of its repository are named: the worktree is made from the top.
    Every other repository of the project in git (`--add-dir`) is isolated
    too: a run that changes files gets a worktree of each (siderepos.py), and
    one that only reads leaves the user's folder as it is.
  * exclusive: the folders the agent changes in place: a repository that is
    not in git (a project that allows runs without git). A folder inside the
    first one's repository (a monorepo: `backend` and `web` of one
    repository) is used from the run's worktree, so it is not held. A task
    limited to its own folder (`tasks.repo_only`) changes nothing else: its
    other folders are read, and not held either.

Two runs collide when an exclusive key of one equals or nests with (`/code/mono`
and `/code/mono/web`) any key of the other. Isolated keys never collide with
each other: runs in worktrees of one repository go side by side, and their
overlaps are shown at merge (`runchanges.overlaps`). A folder changed in place
also keeps out runs whose worktree is made from it, and the other way round.

How it is enforced:

  * `runner.execute` claims a run (queued -> running) in one write
    transaction (`BEGIN IMMEDIATE`, so no other process claims at the same
    moment) that first checks `blocker`. A run that collides stays queued,
    is not marked failed, and is taken again on a later tick. The layout it
    claimed is written to `runs.repo_keys`, so editing the project's
    repositories while it runs does not move its lock.
  * The order is first come, first served (`queued_at`, then id): a queued
    run waits for an older queued run it collides with, not only for a
    running one, so a run cannot be overtaken forever. A run that continues
    an interrupted one keeps that run's place in the line.
  * The scheduler asks `ready` before it hands runs to workers, so a worker
    never sits waiting for a folder; the To do queue does not even start a
    task that would collide (`holds`, `Layout.collides`).
  * The merge queue (mergequeue.py) moves the user's own working copy forward
    to a merged commit, so an item waits while another run works in that
    folder in place (`direct_holder`). A run in a worktree of it is no obstacle.

Why a check in the claim's transaction and not a unique index: a run holds
several folders, a folder can sit inside another one, and the two kinds of
hold collide differently, which a unique index on one key cannot express;
SQLite has one writer at a time, so the check and the claim cannot interleave
with another claim.

`runs.repo_keys` is a JSON object {"isolated": [...], "exclusive": [...]}.
Runs claimed by the version before (a JSON list, first the working directory)
are read as well: the first key is isolated when the run has a worktree.

Interactive Claude Code sessions that took a task through the MCP server
(`start_task`) run outside VibeTrack and are not locked.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from vibetrack import store, worktree

ACTIVE_RUNS_SQL = (
    "SELECT r.id, r.status, r.queued_at, r.repo_keys, r.worktree, t.id AS task_id, "
    "t.number, t.project_id, t.repo_id, t.repo_only, p.key FROM runs r JOIN tasks t ON t.id = r.task_id "
    "JOIN projects p ON p.id = t.project_id WHERE r.status IN ('queued', 'running')"
)


def key(path) -> str:
    """The lock key of a folder: its real, absolute path."""
    return str(Path(path).expanduser().resolve())


def keys(paths) -> tuple[str, ...]:
    out: list[str] = []
    for path in paths:
        k = key(path)
        if k not in out:
            out.append(k)
    return tuple(out)


def inside(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def overlap(a, b) -> bool:
    return any(inside(x, y) or inside(y, x) for x in a for y in b)


@dataclass(frozen=True)
class Layout:
    """Where a run works: `isolated` keys (a worktree is made from them) and
    `exclusive` keys (changed in place)."""
    isolated: tuple[str, ...] = ()
    exclusive: tuple[str, ...] = ()

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.isolated + self.exclusive))

    def collides(self, other: "Layout") -> bool:
        """In-place work collides with everything; worktrees only with in-place work."""
        return overlap(self.exclusive, other.keys) or overlap(self.isolated, other.exclusive)

    def dumps(self) -> str:
        return json.dumps({"isolated": list(self.isolated), "exclusive": list(self.exclusive)})


def arrange(paths, top, only: bool = False, cache: dict | None = None) -> Layout:
    """The layout of a run that starts in `paths` (the working directory
    first, then the `--add-dir` folders); `top` is the top of the git
    repository the first one is in, None when it is not in one. `only`: the
    run changes its first folder alone (`tasks.repo_only`)."""
    found = keys(paths)
    if not found:
        return Layout()
    if top is None:
        return Layout((), found[:1] if only else found)
    if only:
        return Layout(keys([found[0], top]), ())
    # another git repository gets a worktree of its own (siderepos.py): isolated like the first
    isolated, exclusive = list(keys([found[0], top])), []
    for k in found[1:]:
        if same_repository(k, top, cache):
            continue
        other = git_top(k, cache)
        if other is not None:
            isolated += [x for x in keys([k, other]) if x not in isolated]
        else:
            exclusive.append(k)
    return Layout(tuple(isolated), tuple(exclusive))


def same_repository(path, top, cache: dict | None = None) -> bool:
    """`path` is part of the work tree of the repository whose top is `top`
    (a monorepo's folder), so a run takes it from its worktree. A folder
    below `top` that is a repository of its own (a submodule, a nested
    clone) is not: it is used, and held, where it is."""
    whole, real = key(top), key(path)
    if not inside(real, whole):
        return False
    found = git_top(real, cache)
    return found is not None and key(found) == whole


def git_top(path, cache: dict | None = None) -> str | None:
    """The top folder of the git repository `path` is in, else None. The
    runner decides the same way when it makes the run's worktree."""
    cache = {} if cache is None else cache
    cache_key = ("top", str(path))
    if cache_key not in cache:
        top = None
        try:
            place = worktree.locate(path) if Path(path).is_dir() else None
            top = str(place.top) if place is not None else None
        except (OSError, worktree.WorktreeError):
            pass  # cannot tell: treat the folder as changed in place, the safe side
        cache[cache_key] = top
    return cache[cache_key]


def project_keys(conn, project_id: int, repo_id: int | None = None) -> tuple[str, ...]:
    """Keys of a project's repositories, in the order a run uses them: the
    task's repository first (the working directory), then by id."""
    rows = conn.execute(
        "SELECT path FROM repos WHERE project_id = ? ORDER BY (id = ?) DESC, id",
        (project_id, repo_id if repo_id is not None else -1),
    ).fetchall()
    return keys(r["path"] for r in rows)


def project_layout(conn, project_id: int, repo_id: int | None = None, cache: dict | None = None,
                   only: bool = False) -> Layout:
    """The layout a run of a task of the project would claim now."""
    cache = {} if cache is None else cache
    cache_key = ("layout", project_id, repo_id, bool(only))
    if cache_key not in cache:
        found = project_keys(conn, project_id, repo_id)
        cache[cache_key] = arrange(found, git_top(found[0], cache) if found else None, bool(only), cache)
    return cache[cache_key]


def stored_layout(raw, has_worktree: bool) -> Layout | None:
    """The layout recorded on a running run, None when there is none."""
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    if isinstance(value, dict):
        isolated, exclusive = value.get("isolated"), value.get("exclusive")
        if all(isinstance(part, list) and all(isinstance(k, str) for k in part) for part in (isolated, exclusive)):
            return Layout(tuple(isolated), tuple(exclusive))
        return None
    if isinstance(value, list) and all(isinstance(k, str) for k in value):
        # the format before runs in worktrees went side by side: the first key
        # is the working directory, a worktree when the run recorded one
        found = tuple(value)
        return Layout(found[:1], found[1:]) if has_worktree and found else Layout((), found)
    return None


@dataclass(frozen=True)
class Hold:
    """What an active (queued or running) run holds or will hold."""
    run_id: int
    ref: str  # the task, as KEY-N
    status: str
    order: tuple[int, int]  # (queued_at, id): the place in the line
    layout: Layout

    @property
    def keys(self) -> tuple[str, ...]:
        return self.layout.keys

    @property
    def direct(self) -> tuple[str, ...]:
        """The folders the run changes in place (not through a worktree)."""
        return self.layout.exclusive


def holds(conn, cache: dict | None = None) -> list[Hold]:
    """Every queued and running run with its layout, in line order. A running
    run holds what it claimed; a queued one (or a run claimed before layouts
    were recorded) what its project's repositories give now."""
    cache = {} if cache is None else cache
    out = []
    for row in conn.execute(ACTIVE_RUNS_SQL).fetchall():
        held = stored_layout(row["repo_keys"], bool(row["worktree"])) if row["status"] == "running" else None
        if held is None:
            held = project_layout(conn, row["project_id"], row["repo_id"], cache, bool(row["repo_only"]))
        out.append(Hold(
            run_id=row["id"], ref=store.ref_text(row["key"], row["number"]), status=row["status"],
            order=(row["queued_at"], row["id"]), layout=held,
        ))
    out.sort(key=lambda h: h.order)
    return out


def blocker(run_id: int, order: tuple[int, int], wanted: Layout, active: list[Hold]) -> Hold | None:
    """The run that `run_id` (with its place `order` and layout `wanted`)
    must wait for: a running run it collides with, else an older queued one."""
    ahead = None
    for other in active:
        if other.run_id == run_id or not wanted.collides(other.layout):
            continue
        if other.status == "running":
            return other
        if ahead is None and other.order < order:
            ahead = other
    return ahead


def collision(wanted: Layout, taken) -> str | None:
    """The ref of the first of `taken` (Holds, or (layout, ref) pairs) that
    `wanted` collides with, else None."""
    for item in taken:
        lay, ref = (item.layout, item.ref) if isinstance(item, Hold) else item
        if wanted.collides(lay):
            return ref
    return None


def ready(conn, run_ids) -> list[int]:
    """Of the queued runs `run_ids`, those whose folders are free now, in
    line order. Nothing is written."""
    wanted = set(run_ids)
    if not wanted:
        return []
    active = holds(conn)
    return [h.run_id for h in active
            if h.run_id in wanted and h.status == "queued" and blocker(h.run_id, h.order, h.layout, active) is None]


def waiting(conn) -> dict[int, Hold]:
    """Queued run id -> the run it waits for, for every queued run that waits
    for a folder."""
    active = holds(conn)
    out = {}
    for hold in active:
        if hold.status == "queued":
            found = blocker(hold.run_id, hold.order, hold.layout, active)
            if found is not None:
                out[hold.run_id] = found
    return out


def describe(found: Hold | None) -> str | None:
    """The line the dashboard shows on a run that waits for a folder."""
    if found is None:
        return None
    if found.status == "running":
        return f"Waits: repository busy with {found.ref}"
    return f"Waits: repository busy, {found.ref} goes first"


def direct_holder(conn, folder) -> Hold | None:
    """A running run that changes `folder` (or a folder inside it, or one
    that contains it) in place: a merge into that folder must wait for it."""
    target = (key(folder),)
    for hold in holds(conn):
        if hold.status == "running" and overlap(target, hold.direct):
            return hold
    return None
