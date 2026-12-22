"""The project's other repositories, isolated for a run like its first one.

A run used to get a worktree of its first repository only; the others were
the user's own folders, given with `--add-dir` and writable. A fix that
belonged to the frontend, in a task set to the backend, was then made in the
user's working copy: VibeTrack never saw it, no merge request carried it,
and another run could switch that copy to its own branch under it.

Now a run that changes files gets a worktree of every other git repository
of the project too, beside its own: `<run dir>-<label>` on the branch
`<run branch>-<label>`, made from the same start as the first one (the
freshly fetched base in a `pr` project, the user's HEAD otherwise). The
agent is given those folders instead of the user's, and may not edit the
user's. They are recorded on the run (`runs.side_worktrees`, a JSON list of
{"repo_id", "label", "top", "root", "cwd", "branch", "base"}); a run that
continues a session takes up the same ones.

When the run ends (`settle`), what it left in each is committed. A side
worktree with no change goes, with its branch. One with changes stays: in a
`pr` project its branch becomes a merge request task under the task
(repomrs.py: pushed, opened and followed like an epic's), and the task waits
in Review instead of closing; in a local project the branch stays for
Review, and an epic's final report opens its merge request (plans.unmerged).

A run that only reads (a plan, a review, a check after a deploy), a run of
the merge queue and a run of a merge request task get no side worktrees:
the other folders are read only for them (`runner.SCOPE_NOTE`).
"""

import json
import re
from pathlib import Path

from vibetrack import actors, agents, db, delivery, store, worktree

LABEL_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def slug(label: str | None, path: str) -> str:
    text = LABEL_SAFE.sub("-", (label or Path(path).name).strip()).strip("-.").lower()
    return text[:40] or "repo"


def recorded(run) -> list[dict]:
    raw = agents.field(run, "side_worktrees") if run is not None else None
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [i for i in items if isinstance(i, dict) and i.get("root") and i.get("branch")]


def start_for(conn, task, top) -> str | None:
    """Where a side worktree starts: the fetched base of a `pr` project, else the user's HEAD."""
    if task["kind"] != "once" or not delivery.is_pr_task(conn, task) or delivery.origin_url(top) is None:
        return None
    project = store.get_project(conn, task["project_id"])
    return delivery.fetched_base(project, top)[1]


def prepare(conn, run, task, others, created, earlier=None) -> list[dict]:
    """Worktrees of the `others` (repository rows after the first, as
    (path, label, id)) for the run whose first worktree is `created`.
    `earlier`: the run whose side worktrees a continued session takes up.
    A folder that is not in git, or is inside the first repository (taken
    from its worktree already), is left out. Raises WorktreeError when one
    cannot be made: the run must not fall back to the user's folders."""
    if created is None:
        return []
    first_top = worktree.locate(created.root)
    first_common = worktree.common_dir(created.root) if first_top is not None else None
    kept = {i["repo_id"]: i for i in recorded(earlier)}
    used, sides = set(), []
    for path, label, repo_id in others:
        if not Path(path).is_dir():
            continue
        place = worktree.locate(path)
        if place is None or worktree.common_dir(place.top) == first_common:
            continue
        name = slug(label, path)
        while name in used:
            name += "-x"
        used.add(name)
        item = kept.get(repo_id)
        if item is not None:
            try:
                worktree.restore(place.top, Path(item["root"]), item["branch"])
                sides.append({**item, "top": str(place.top), "fresh": False})
                continue
            except worktree.WorktreeError:
                pass  # its branch is gone: a new one
        root = Path(f"{created.root}-{name}")
        branch = f"{created.branch}-{name}"
        if root.exists() or worktree.branch_exists(place.top, branch):
            root, branch = Path(f"{root}-{run['id']}"), f"{branch}-r{run['id']}"
        try:
            made = worktree.create(place.top, root, branch, start_for(conn, task, place.top))
        except worktree.WorktreeError:
            drop_fresh(sides)  # the run fails: the worktrees made for it so far would only be left behind
            raise
        sides.append({"repo_id": repo_id, "label": label or Path(path).name, "top": str(place.top),
                      "root": str(made.root), "cwd": str(worktree.cwd_in(made.root, place.prefix)),
                      "branch": made.branch, "base": made.base, "fresh": True})
    conn.execute("UPDATE runs SET side_worktrees = ? WHERE id = ?",
                 (json.dumps([{k: v for k, v in s.items() if k != "fresh"} for s in sides]) if sides else None,
                  run["id"]))
    return sides


def drop_fresh(sides) -> None:
    """Remove the side worktrees made just now, with their branches (nothing was done in them)."""
    for side in sides:
        if side.get("fresh"):
            try:
                worktree.remove(side["root"], side["top"], side["branch"])
            except worktree.WorktreeError:
                pass  # housekeeping takes the folder later


def note(sides) -> str | None:
    if not sides:
        return None
    lines = ["The project's other repositories are isolated for you as well, each in a git worktree of its own "
             "on its own branch. Make every change of those repositories there, never in the user's folders:"]
    for side in sides:
        lines.append(f"- {json.dumps(side['label'], ensure_ascii=False)}: {json.dumps(side['cwd'])}, "
                     f"branch {json.dumps(side['branch'])}")
    lines.append("Stay on those branches (do not switch or push). VibeTrack commits what you leave there and "
                 "opens a merge request for each repository you changed.")
    return "\n".join(lines)


def deny_user_folders(paths) -> list[str]:
    """Edits of the user's own folders of the other repositories are refused
    (a shell command can still write: the note above is the agent's rule)."""
    rules = []
    for path in paths:
        rules += [f"Edit(/{Path(path)})", f"Edit(/{Path(path)}/**)"]
    return rules


def discard(conn, run_id: int, sides) -> None:
    """A run that did not start, or only read: its new side worktrees go, with their branches."""
    for side in sides:
        if side.get("fresh", True):
            try:
                worktree.remove(side["root"], repo=side["top"], branch=side["branch"])
            except worktree.WorktreeError:
                pass
    conn.execute("UPDATE runs SET side_worktrees = NULL WHERE id = ?", (run_id,))


def settle(conn, run_id: int) -> list[int]:
    """After a run: commit what each side worktree holds, drop the empty ones,
    and in a `pr` project give each changed one a merge request task (or ask
    the live one to push again). Returns the new tasks' ids."""
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    sides = recorded(run)
    if not sides:
        return []
    task = store.get_task(conn, run["task_id"])
    ref = store.ref_of(conn, task["id"])
    changed, unsaved = [], []
    for side in sides:
        root = Path(side["root"])
        try:
            if root.is_dir():
                worktree.save_changes(root, f"{ref}: the changes of run {run_id} in {side['label']}")
            ahead = worktree.run_git(side["top"], "rev-list", "--count",
                                     f"{side['base']}..{side['branch']}").stdout.strip()
        except worktree.WorktreeError as exc:
            print(f"run {run_id}: side worktree {root}: {exc}", flush=True)
            changed.append(side)  # cannot tell: kept
            unsaved.append(side)
            with db.tx(conn):
                store.add_comment(conn, task["id"], f"The changes in {side['label']} could not be saved on the branch "
                                  f"`{side['branch']}`, so they are only in the folder `{root}`, which is kept: {exc}. "
                                  "Reply to the agent to put it right.", actors.system_id(conn))
            continue
        if ahead == "0" and not worktree.processes_in(root):
            try:
                worktree.remove(root, repo=side["top"], branch=side["branch"])
            except worktree.WorktreeError:
                pass
            continue
        changed.append(side)
    conn.execute("UPDATE runs SET side_worktrees = ? WHERE id = ?",
                 (json.dumps(changed) if changed else None, run_id))
    changed = [side for side in changed if side not in unsaved]
    if not changed or run["status"] != "ok":
        return []
    if not delivery.is_pr_task(conn, task):
        with db.tx(conn):
            store.add_comment(conn, task["id"], "Changes in the project's other repositories are on branches of "
                              "their own: " + ", ".join(f"`{s['branch']}` in {s['label']}" for s in changed) + ".",
                              actors.system_id(conn))
        return []
    from vibetrack import repomrs  # repomrs builds on delivery, which this module is used from

    made = []
    for side in changed:
        made += repomrs.open_for_side(conn, task, side)
    return made
