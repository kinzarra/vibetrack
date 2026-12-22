"""Merge request tasks: an epic's work in each repository goes through a
merge request of its own, carried by a task of its own.

Why: in a project of several repositories (a service, a backend, a
frontend) the agents leave their work on branches in each of them. The
subtasks were Done while their code sat on branches nobody was told about,
the epic's page had no merge request to open, and nothing on the board said
where each merge request stood.

When every subtask of an epic is closed (plans.settle_epics), each branch of
its work that is not merged yet (plans.unmerged: one per line of work, a
branch another one holds is not counted) gets a task under the epic, in that
branch's repository, with `tasks.delivers` naming the branch. Its row in
`pull_requests` is `opening` with the branch as head, so the delivery worker
(delivery.py) pushes the branch and opens the merge request (or takes up the
one that is open already), then watches it like any other: failing checks
go to the task's agent to fix in the branch's worktree, a merge closes the
task. Its status follows the merge request (`follow`): In progress while
checks run or an agent works, Blocked when checks fail and no agent is at
them, Review while it waits for your merge, Done once merged. The epic waits
for these tasks too, then comes back to Review with its final report, which
links every merge request.

A repository without a GitHub or GitLab origin gets no task: its branch is
named in the final report to merge by hand. In a project that delivers by
pull request, the first repository's work already goes in the epic's own
pull request (delivery.py), so only the other repositories get tasks.
"""

from pathlib import Path

from vibetrack import actors, agents, db, delivery, paths, store, worktree

TITLE_MAX = 200


def is_mr_task(task) -> bool:
    return bool(agents.field(task, "delivers"))


def tasks_of(conn, epic_id: int) -> list:
    """The epic's merge request tasks, oldest first."""
    return conn.execute("SELECT * FROM tasks WHERE parent_id = ? AND delivers IS NOT NULL ORDER BY id",
                        (epic_id,)).fetchall()


def below(conn, epic_id: int) -> list:
    """The merge request tasks anywhere under the epic (its own, and those of
    its subtasks' other repositories, siderepos.py)."""
    return conn.execute(
        "WITH RECURSIVE under(id) AS (SELECT id FROM tasks WHERE parent_id = ? "
        "UNION SELECT t.id FROM tasks t JOIN under u ON t.parent_id = u.id) "
        "SELECT t.* FROM tasks t JOIN under u ON u.id = t.id WHERE t.delivers IS NOT NULL ORDER BY t.id",
        (epic_id,)).fetchall()


def carried(conn, epic_id: int) -> dict[str, list[str]]:
    """{repository folder: commits} the epic's merge request tasks carry (or
    carried, when their branch is gone since the merge): a branch of the epic
    that is one of them or inside one is not work left behind."""
    found: dict[str, list[str]] = {}
    for task in below(conn, epic_id):
        for row in conn.execute("SELECT repo_top, pushed_sha, head_sha FROM pull_requests WHERE task_id = ?",
                                (task["id"],)):
            for sha in (row["pushed_sha"], row["head_sha"]):
                if row["repo_top"] and sha:
                    found.setdefault(str(Path(row["repo_top"])), []).append(sha)
    return found


def open_for_epic(conn, epic_id: int, still=None) -> list[int]:
    """A merge request task for each branch of the epic's work not merged yet
    and not carried already. Git is read here, outside any transaction; the
    push and the merge request are the delivery worker's. `still()` is asked
    before the first one is made: False (the epic changed while git answered)
    makes none. Returns the new tasks' ids."""
    from vibetrack import plans  # plans calls this module

    epic = store.get_task(conn, epic_id)
    repos = conn.execute("SELECT * FROM repos WHERE project_id = ? ORDER BY id", (epic["project_id"],)).fetchall()
    by_path = {str(Path(r["path"])): r for r in repos}
    by_pr = delivery.way(conn, epic)["way"] == "pr"
    # The repository the epic's own pull request carries (its branch, where the subtasks landed): its work goes
    # there, not in a merge request task. That is the repository of the epic's own row, which is the one its
    # subtasks worked in, not always the project's first one; with no row yet, the first one.
    own = {str(Path(r["repo_top"])) for r in conn.execute(
        "SELECT repo_top FROM pull_requests WHERE task_id = ? AND repo_top IS NOT NULL", (epic_id,))}
    carried = ({by_path[path]["id"] for path in own if path in by_path} if own
               else ({repos[0]["id"]} if repos else set()))
    taken = {(t["repo_id"], t["delivers"]) for t in tasks_of(conn, epic_id)}
    made = []
    for item in plans.unmerged(conn, epic_id):
        repo = by_path.get(str(Path(item["repo"])))
        if repo is None or (by_pr and repo["id"] in carried) or (repo["id"], item["branch"]) in taken:
            continue
        if delivery.origin_url(item["repo"]) is None:
            continue  # nowhere to push: the final report names the branch
        doer = conn.execute("SELECT agent_id FROM tasks WHERE project_id = ? AND number = ?",
                            (epic["project_id"], item["number"])).fetchone()
        label = item["label"]
        title = " ".join(f"MR {label}: {epic['title']}".split())[:TITLE_MAX]
        with db.tx(conn):
            if not made and still is not None and not still():
                return []
            task_id = store.create_task(
                conn, epic["project_id"], title, prompt(conn, epic, item), repo_id=repo["id"], parent_id=epic_id,
                priority=epic["priority"], status="in_progress",
                agent_id=(doer["agent_id"] if doer is not None else None) or agents.field(epic, "agent_id"))
            now = db.now()
            conn.execute("UPDATE tasks SET delivers = ? WHERE id = ?", (item["branch"], task_id))
            conn.execute(
                "INSERT INTO pull_requests (task_id, state, push_wanted, head_branch, repo_top, created_at, "
                "updated_at, next_poll_at) VALUES (?, 'opening', 1, ?, ?, ?, ?, ?)",
                (task_id, item["branch"], item["repo"], now, now, now))
        made.append(task_id)
    return made


def open_for_side(conn, task, side) -> list[int]:
    """The merge request task of a run's branch in another repository
    (siderepos.py), under the task: one per branch while its merge request is
    open; a later run on the same branch asks that one to push again. Once it
    was merged or closed, new work on the branch gets a new task. A subtask of an
    epic gets none: its epic opens them when it closes (`open_for_epic`).
    The task itself waits in Review while they are open, not Done."""
    if delivery.unit_of(conn, task)["id"] != task["id"]:
        return []
    if delivery.origin_url(side["top"]) is None:
        with db.tx(conn):
            store.add_comment(conn, task["id"], f"The change in {side['label']} is on the branch `{side['branch']}`: "
                              "that repository has no origin to open a merge request on, so merge it by hand.",
                              actors.system_id(conn))
        return []
    existing = conn.execute("SELECT id FROM tasks WHERE parent_id = ? AND delivers = ? AND repo_id IS ? "
                            "ORDER BY id DESC", (task["id"], side["branch"], side["repo_id"])).fetchone()
    if existing is not None and not push_again(conn, delivery.latest(conn, existing["id"]), side):
        return []
    ref = store.ref_of(conn, task["id"])
    title = " ".join(f"MR {side['label']}: {task['title']}".split())[:TITLE_MAX]
    text = "\n".join([
        f"The merge request of {ref} ({task['title']}) in the repository {side['label']}.",
        "",
        f"Branch `{side['branch']}`, made from `{str(side['base'])[:12]}`.",
        "",
        "VibeTrack pushes the branch, opens the merge request and watches it. A run of this task works on that "
        "branch only: fix what the checks or the review found, commit, and do not push.",
    ])
    with db.tx(conn):
        task_id = store.create_task(conn, task["project_id"], title, text, repo_id=side["repo_id"],
                                    parent_id=task["id"], priority=task["priority"], status="in_progress",
                                    agent_id=agents.field(task, "agent_id"))
        now = db.now()
        conn.execute("UPDATE tasks SET delivers = ? WHERE id = ?", (side["branch"], task_id))
        conn.execute(
            "INSERT INTO pull_requests (task_id, state, push_wanted, head_branch, repo_top, created_at, "
            "updated_at, next_poll_at) VALUES (?, 'opening', 1, ?, ?, ?, ?, ?)",
            (task_id, side["branch"], side["top"], now, now, now))
        store.add_comment(conn, task["id"], f"The change in {side['label']} goes in a merge request of its own, "
                          f"carried by {store.ref_of(conn, task_id)}.", actors.system_id(conn))
        if store.get_task(conn, task["id"])["status"] == "done":
            store.set_status(conn, task["id"], "review")  # not shipped yet: its merge request is open
    return [task_id]


def push_again(conn, row, side) -> bool:
    """A branch that has a merge request task already: its merge request is
    asked to push again (a failed one is tried again) while there is one.
    True when it was merged or closed and the branch holds work that came
    after it, which needs a merge request of its own."""
    if row is not None and row["state"] in delivery.CURRENT:
        with db.tx(conn):
            conn.execute("UPDATE pull_requests SET push_wanted = 1, next_poll_at = ?, error = NULL, poll_errors = 0, "
                         "state = CASE WHEN state != 'failed' THEN state WHEN number IS NULL THEN 'opening' "
                         "ELSE 'open' END WHERE id = ?", (db.now(), row["id"]))
        return False
    tip = worktree.run_git(side["top"], "rev-parse", "--verify", "--quiet", f"refs/heads/{side['branch']}",
                           check=False).stdout.strip()
    return bool(tip) and (row is None or tip not in (row["pushed_sha"], row["head_sha"]))


def prompt(conn, epic, item) -> str:
    """The text of a merge request task: what its merge request carries, and
    what a run of it (a fix of failing checks, a reply) works on."""
    holds = ", ".join(item["holds"])
    ref = store.ref_of(conn, epic["id"])
    lines = [
        f"The merge request of {ref} ({epic['title']}) in the repository {item['label']}.",
        "",
        f"Branch `{item['branch']}` into `{item['base']}`: {item['ahead']} commit{'' if item['ahead'] == 1 else 's'}"
        + (f", {item['stat']}" if item["stat"] else "") + ".",
    ]
    if holds:
        lines.append(f"It holds the work of {store.ref_text(*_key_number(conn, epic, item))}, {holds}.")
    lines += [
        "",
        "VibeTrack pushes the branch, opens the merge request and watches it. A run of this task works on that "
        "branch only: fix what the checks or the review found, commit, and do not push.",
    ]
    return "\n".join(lines)


def _key_number(conn, epic, item) -> tuple[str, int]:
    key = conn.execute("SELECT key FROM projects WHERE id = ?", (epic["project_id"],)).fetchone()["key"]
    return key, item["number"]


def worktree_for(conn, task, place) -> dict | None:
    """Where a run of a merge request task works (runner.isolate): the
    branch it carries, in the worktree of VibeTrack that has it checked out,
    else a worktree of its own (`mr-<task id>`). None when the branch is gone,
    its merge request is merged or closed, or the branch is checked out outside
    VibeTrack's worktrees (your working copy): the run would fight over it."""
    branch = agents.field(task, "delivers")
    row = delivery.current(conn, task["id"])
    if place is None or not branch or row is None:
        return None
    if not worktree.branch_exists(place.top, branch):
        return None
    ours = paths.worktrees_dir().resolve()
    held = delivery.holders(place.top, branch)
    if any(Path(root).resolve().parent != ours for root in held):
        return None
    root = Path(held[0]) if held else paths.worktrees_dir() / f"mr-{int(task['id'])}"
    head = worktree.run_git(place.top, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
    return {"root": root, "branch": branch, "base": head, "cwd": worktree.cwd_in(root, place.prefix),
            "shared": True}


def worktrees(top, branch: str) -> list[Path]:
    """VibeTrack's worktrees that have the carried branch checked out (removed after the merge)."""
    ours = paths.worktrees_dir().resolve()
    return [Path(root) for root in delivery.holders(top, branch) if Path(root).resolve().parent == ours]


def follow(conn, row) -> None:
    """The task's status follows its open merge request: In progress while
    checks run or an agent works on it, Blocked when checks fail and no agent
    is at them, Review while it waits for a merge. A merge closes it
    (delivery.merged). The caller watched the merge request just now."""
    task = store.get_task(conn, row["task_id"])
    if not is_mr_task(task) or row["state"] != "open" or task["status"] in delivery.CLOSED:
        return
    if store.has_active_run(conn, task["id"]):
        wanted, reason = "in_progress", None
    elif row["checks"] == "failing":
        number = f"!{row['number']}" if row["provider"] == "gitlab" else f"#{row['number']}"
        wanted, reason = "blocked", (f"The checks of {delivery.word(row)} {number} fail and no agent is fixing "
                                     f"them: look at them on {row['url'] or 'the host'} or reply to the agent.")
    elif row["checks"] == "pending" or row["push_wanted"]:
        wanted, reason = "in_progress", None
    else:
        wanted, reason = "review", None
    if task["status"] != wanted:
        with db.tx(conn):
            store.set_status(conn, task["id"], wanted, reason)
