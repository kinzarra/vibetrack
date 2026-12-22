"""Epics: a Product Owner agent plans a big task into subtasks for the team.

An epic is a one-off task with `is_epic` set. A run of an epic is a planning
run (`runs.purpose = 'plan'`): the Product Owner (an agent whose name or role
says so, else the epic's agent) reads the repository without changing it and
answers with a plan, a JSON block in its last message. `ingest` keeps it as a
draft in `plans`; the epic waits in Review. A person approves the plan (some
subtasks may be left out, agents and models changed) and `approve` creates
the subtasks in To do: subtasks of the epic, assigned, with their
dependencies, so the queue hands them to the agents in a safe order. Two
subtasks that change the same area never run side by side: the later one
waits for the earlier one (fewer merge conflicts). When every subtask is
closed the epic comes back to Review by itself (`settle_epics`), with its
final report (`final_report`): the branches of its subtasks that are not
merged yet, repository by repository, and what the last subtask reported.
"""

import json
import re
import threading
from pathlib import Path

from vibetrack import actors, agents, db, router, store, worktree

PURPOSE = "plan"
MAX_SUBTASKS = 20
TITLE_MAX = 200
PROMPT_MAX = 8000
SIZES = ("S", "M", "L")
MODEL_CHOICES = ("auto", "haiku", "sonnet", "opus")
# the escaped words are Russian for "product" and "owner": tasks are also written in Russian
PO_HINT = re.compile(r"product\s*owner|\bPO\b|\u043f\u0440\u043e\u0434\u0430\u043a\u0442|\u0432\u043b\u0430\u0434\u0435\u043b", re.IGNORECASE)
# Read-only: the Product Owner looks, it does not change anything.
PO_TOOLS = "Read,Glob,Grep,LS"
PO_MODE = "default"  # Locked

PO_PROMPT = """You are the Product Owner of this project. Plan the epic below into subtasks for the team.

Do not change any file: read the repository (its structure, the code the epic touches, its tests) only as much as the plan needs.

# The epic
{title}

{prompt}
{feedback}
# The team (assign each subtask to one of these agents, by exact name)
{roster}

# How to plan
- 2 to {max_subtasks} subtasks. Each one is a piece of work one agent finishes in one run (an hour or less), with its own acceptance criteria.
- Give each subtask to the agent whose role fits: design to a designer, server and data to a backend engineer, pages and styles to a frontend engineer, tests to QA, and so on. Do not give everything to one agent.
- Pick a model per subtask to save the subscription: "haiku" for text-only work, "sonnet" for ordinary implementation (the default), "opus" only for risky or hard work (migrations, architecture, security, tricky concurrency). Or "auto" to let VibeTrack decide. Say why in model_reason.
- List the areas (folders or files) each subtask changes. Subtasks that change the same area must not run at the same time: make the later one depend on the earlier one.
- Use depends_on only for a real order (an API before the page that calls it). Independent subtasks run in parallel.
- Write each prompt so an agent who has not seen the epic can do the work: what, where, why, what done looks like.
- Write the summary and every subtask's title, prompt and acceptance criteria in the language the epic is written in (a Russian epic gets a Russian plan). Names of files, code and commands stay as they are.

# Your answer
A short summary of the plan (3-6 sentences), then exactly one JSON block in a ```json fence, in this shape:

```json
{{"summary": "one paragraph",
  "subtasks": [
    {{"key": "s1", "title": "short title", "prompt": "full instructions",
      "acceptance": ["criterion", "criterion"], "agent": "Backend",
      "model": "sonnet", "model_reason": "why this model", "size": "S",
      "areas": ["src/app/api"], "depends_on": []}}
  ]}}
```

Keys are s1, s2, ... ; depends_on lists keys of this plan. Then end with the RESULT line as usual."""

JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


class PlanError(ValueError):
    """A plan that cannot be used: the message says why, for the agent and the person."""


# ------------------------------------------------------------------ agents


def po_agent(conn, task):
    """The agent that plans epics: one named or titled as a product owner,
    else the epic's own agent."""
    for agent in agents.all_agents(conn):
        if PO_HINT.search(f"{agent['name']} {agent['role']}"):
            return agent
    return agents.for_task(conn, task)


def roster(conn, task) -> str:
    """The agents a plan may assign, one line each, with what they do now."""
    lines = []
    busy = dict(conn.execute(
        "SELECT agent_id, count(*) FROM tasks WHERE status IN ('todo', 'in_progress') "
        "AND agent_id IS NOT NULL GROUP BY agent_id").fetchall())
    for agent in agents.all_agents(conn):
        if PO_HINT.search(f"{agent['name']} {agent['role']}"):
            continue
        rules = (agent["instructions"] or "").strip().splitlines()
        lines.append(
            f"- {agent['name']}: {agent['role'] or 'general'}; model {agent['model'] or 'default'}; "
            f"{busy.get(agent['id'], 0)} open tasks; at most {agents.max_parallel(agent)} at once"
            + (f"; rule: {rules[0][:160]}" if rules else "")
        )
    return "\n".join(lines) or "- (no agents: assign every subtask to \"Claude\")"


def run_settings(settings: dict) -> dict:
    """A planning run's settings: the Product Owner reads, never writes."""
    return {**settings, "model": "opus" if settings.get("model") in (None, "", router.AUTO) else settings["model"],
            "permission_mode": PO_MODE, "allowed_tools": PO_TOOLS, "use_browser": False}


def prompt(conn, task, message: str | None = None) -> str:
    feedback = ""
    last = latest(conn, task["id"])
    if message:
        feedback = f"\n# The person's notes on the previous plan (follow them)\n{message}\n"
        if last is not None:
            feedback += f"\nThe previous plan:\n```json\n{last['body']}\n```\n"
    return PO_PROMPT.format(title=task["title"], prompt=task["prompt"] or "", feedback=feedback,
                            roster=roster(conn, task), max_subtasks=MAX_SUBTASKS)


# ----------------------------------------------------------------- parsing


def extract(text: str | None) -> dict:
    """The plan in an agent's answer: the last ```json block."""
    blocks = JSON_BLOCK.findall(text or "")
    if not blocks:
        raise PlanError("the answer has no ```json block with the plan")
    try:
        data = json.loads(blocks[-1])
    except ValueError as exc:
        raise PlanError(f"the plan's JSON does not parse: {exc}") from None
    return data


def clean(conn, data: dict) -> dict:
    """Check a plan and give it one shape. Agents are matched by name (case
    does not matter); an unknown agent leaves the subtask unassigned (the
    project's agent takes it). Raises PlanError."""
    if not isinstance(data, dict) or not isinstance(data.get("subtasks"), list):
        raise PlanError("the plan must be an object with a \"subtasks\" list")
    items = data["subtasks"]
    if not items:
        raise PlanError("the plan has no subtasks")
    if len(items) > MAX_SUBTASKS:
        raise PlanError(f"the plan has {len(items)} subtasks; at most {MAX_SUBTASKS}")
    names = {a["name"].lower(): a["name"] for a in agents.all_agents(conn)}
    out, keys = [], set()
    for index, raw in enumerate(items, 1):
        if not isinstance(raw, dict):
            raise PlanError(f"subtask {index} is not an object")
        key = str(raw.get("key") or f"s{index}").strip()[:20]
        if key in keys:
            raise PlanError(f"two subtasks have the key {key}")
        keys.add(key)
        title = " ".join(str(raw.get("title") or "").split())[:TITLE_MAX]
        body = str(raw.get("prompt") or "").strip()
        if not title or not body:
            raise PlanError(f"subtask {key} needs a title and a prompt")
        acceptance = raw.get("acceptance") or []
        if isinstance(acceptance, str):
            acceptance = [acceptance]
        model = str(raw.get("model") or "auto").strip().lower()
        agent = names.get(str(raw.get("agent") or "").strip().lower())
        out.append({
            "key": key, "title": title, "prompt": body[:PROMPT_MAX],
            "acceptance": [str(a).strip()[:300] for a in acceptance if str(a).strip()][:10],
            "agent": agent,
            "model": model if model in MODEL_CHOICES else "auto",
            "model_reason": str(raw.get("model_reason") or "").strip()[:200],
            "size": size if (size := str(raw.get("size") or "M").strip().upper()[:1]) in SIZES else "M",
            "areas": [str(a).strip().rstrip("/")[:200] for a in (raw.get("areas") or []) if str(a).strip()][:12],
            "depends_on": [str(d).strip() for d in (raw.get("depends_on") or [])],
        })
    for item in out:
        unknown = [d for d in item["depends_on"] if d not in keys]
        if unknown:
            raise PlanError(f"subtask {item['key']} depends on unknown keys: {', '.join(unknown)}")
        if item["key"] in item["depends_on"]:
            raise PlanError(f"subtask {item['key']} depends on itself")
    order_overlaps(out)
    if cycle(out):
        raise PlanError("the subtasks' dependencies make a cycle")
    return {"summary": str(data.get("summary") or "").strip()[:2000], "subtasks": out}


def overlap(a: list[str], b: list[str]) -> bool:
    """Two lists of areas touch: one path is the other or inside it."""
    for x in a:
        for y in b:
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False


def reaches(items: list[dict], start: str, goal: str) -> bool:
    by_key = {i["key"]: i for i in items}
    seen, stack = set(), [start]
    while stack:
        key = stack.pop()
        if key == goal:
            return True
        if key in seen:
            continue
        seen.add(key)
        stack.extend(by_key[key]["depends_on"])
    return False


def order_overlaps(items: list[dict]) -> None:
    """Subtasks that change the same area run one after the other: when
    neither already waits for the other, the later one in the plan waits for
    the earlier one (it is marked `auto_dep`)."""
    for i, later in enumerate(items):
        for earlier in items[:i]:
            if not overlap(later["areas"], earlier["areas"]):
                continue
            if reaches(items, later["key"], earlier["key"]) or reaches(items, earlier["key"], later["key"]):
                continue
            later["depends_on"].append(earlier["key"])
            later.setdefault("auto_deps", []).append(earlier["key"])


def cycle(items: list[dict]) -> bool:
    return any(reaches(items, dep, item["key"]) for item in items for dep in item["depends_on"])


def parallel_waves(items: list[dict]) -> list[list[str]]:
    """The subtasks in waves: each wave can run at once after the waves before it."""
    done, waves, left = set(), [], list(items)
    while left:
        wave = [i["key"] for i in left if set(i["depends_on"]) <= done]
        if not wave:
            break
        waves.append(wave)
        done |= set(wave)
        left = [i for i in left if i["key"] not in done]
    return waves


# ------------------------------------------------------------------ storing


def latest(conn, task_id: int):
    return conn.execute("SELECT * FROM plans WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()


def draft(conn, task_id: int):
    row = latest(conn, task_id)
    return row if row is not None and row["status"] == "draft" else None


def load(row) -> dict:
    return json.loads(row["body"])


def ingest(conn, task, run_id: int, answer: str | None) -> tuple[str, str]:
    """Keep the plan in a planning run's answer. Returns (outcome, summary):
    ("done", "Plan ready: ...") or ("blocked", why the plan cannot be used)."""
    try:
        plan = clean(conn, extract(answer))
    except PlanError as exc:
        return "blocked", f"The Product Owner's plan cannot be used: {exc}. Send it back with a note to try again."
    with db.tx(conn):
        conn.execute("UPDATE plans SET status = 'superseded', decided_at = ? WHERE task_id = ? AND status = 'draft'",
                     (db.now(), task["id"]))
        conn.execute("INSERT INTO plans (task_id, run_id, status, summary, body, created_at) VALUES (?, ?, 'draft', ?, ?, ?)",
                     (task["id"], run_id, plan["summary"], json.dumps(plan, ensure_ascii=False), db.now()))
    count = len(plan["subtasks"])
    return "done", f"Plan ready: {count} subtasks in {len(parallel_waves(plan['subtasks']))} waves. " \
                   f"Review it on the epic's page and approve.\n\n{plan['summary']}"


def approve(conn, task_id: int, keep: list[str] | None = None, overrides: dict | None = None) -> list[int]:
    """Create the draft plan's subtasks (only `keep` keys when given;
    `overrides` = {key: {"agent_id": id or None, "model": alias}}). The epic
    goes In progress. Returns the new task ids."""
    overrides = overrides or {}
    with db.tx(conn):
        epic = store.get_task(conn, task_id)
        row = draft(conn, task_id)
        if row is None:
            raise store.Invalid("this epic has no plan waiting for approval")
        plan = load(row)
        items = [i for i in plan["subtasks"] if keep is None or i["key"] in keep]
        if not items:
            raise store.Invalid("keep at least one subtask")
        kept = {i["key"] for i in items}
        by_name = {a["name"]: a["id"] for a in agents.all_agents(conn)}
        created: dict[str, int] = {}
        for item in parallel_order(items):
            change = overrides.get(item["key"], {})
            agent_id = change["agent_id"] if "agent_id" in change else by_name.get(item["agent"])
            model = change.get("model") or item["model"]
            body = item["prompt"]
            if item["acceptance"]:
                body += "\n\nDone when:\n" + "\n".join(f"- {a}" for a in item["acceptance"])
            body += f"\n\n(Part of the epic {store.ref_of(conn, task_id)}: {epic['title']})"
            created[item["key"]] = store.create_task(
                conn, epic["project_id"], item["title"], body,
                repo_id=epic["repo_id"], repo_only=bool(epic["repo_only"]), agent_id=agent_id,
                model=model,
                parent_id=task_id, priority=epic["priority"], status="todo",
                depends_on=[created[d] for d in item["depends_on"] if d in kept],
            )
        conn.execute("UPDATE plans SET status = 'approved', decided_at = ? WHERE id = ?", (db.now(), row["id"]))
        store.set_status(conn, task_id, "in_progress")
        store.add_comment(conn, task_id, f"Plan approved: {len(created)} subtasks created.", actors.owner_id(conn))
    return list(created.values())


def parallel_order(items: list[dict]) -> list[dict]:
    """The subtasks in an order where every dependency comes first."""
    order = [key for wave in parallel_waves(items) for key in wave]
    by_key = {i["key"]: i for i in items}
    return [by_key[k] for k in order]


def reject(conn, task_id: int) -> None:
    with db.tx(conn):
        row = draft(conn, task_id)
        if row is None:
            raise store.Invalid("this epic has no plan waiting for approval")
        conn.execute("UPDATE plans SET status = 'rejected', decided_at = ? WHERE id = ?", (db.now(), row["id"]))


TO_SETTLE = (
    "SELECT t.id FROM tasks t WHERE t.is_epic = 1 AND t.status = 'in_progress' "
    "AND EXISTS (SELECT 1 FROM tasks c WHERE c.parent_id = t.id) "
    "AND NOT EXISTS (SELECT 1 FROM tasks c WHERE c.parent_id = t.id AND c.status NOT IN ('done', 'canceled')) "
    "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id = t.id AND r.status IN ('queued', 'running'))")


def epics_to_settle(conn) -> list[int]:
    """Epics In progress whose subtasks are all closed. Database only: the
    scheduler asks on every tick."""
    return [row["id"] for row in conn.execute(TO_SETTLE)]


def settle_epics(conn, stopping: threading.Event | None = None) -> list[int]:
    """Epics In progress whose subtasks are all closed go to Review with
    their final report. Returns their ids. The repositories' hosts are asked
    (git fetch), which can take minutes: the daemon calls this in a worker of
    its own. An epic that fails is left for a later pass and holds up no other."""
    done = []
    for epic_id in epics_to_settle(conn):
        if stopping is not None and stopping.is_set():
            break
        try:
            if settle_epic(conn, epic_id):
                done.append(epic_id)
        except Exception as exc:  # noqa: BLE001 - one epic must not keep the others from their owner
            print(f"epic {epic_id}: could not be settled yet: {exc!r}", flush=True)
    return done


def settle_epic(conn, epic_id: int) -> bool:
    """Open the merge requests of the epic's work, or else put it in Review
    with its final report (True). Git is read outside the transactions, and
    while it answers a person may cancel the epic, reopen a subtask or add
    one: each write first looks whether the epic is still to be settled."""
    from vibetrack import repomrs  # repomrs builds on this module

    made = repomrs.open_for_epic(conn, epic_id, still=lambda: epic_id in epics_to_settle(conn))
    if made:
        # the epic waits for its merge requests: it settles again once their tasks are closed
        with db.tx(conn):
            refs = ", ".join(store.ref_of(conn, i) for i in made)
            store.add_comment(conn, epic_id, f"All subtasks are closed. Their code is on branches that are not "
                              f"merged yet: each goes in a merge request of its own, carried by {refs}. The epic "
                              "comes back to Review with its final report once those are merged.",
                              actors.system_id(conn))
        return False
    if epic_id not in epics_to_settle(conn):
        return False  # changed meanwhile: the report would only ask the hosts once more
    report = final_report(conn, epic_id)
    with db.tx(conn):
        if epic_id not in epics_to_settle(conn):
            return False
        store.set_status(conn, epic_id, "review")
        store.add_comment(conn, epic_id, report, actors.system_id(conn), limit=REPORT_LIMIT)
    return True


REPORT_MAX = 8000  # characters of the last subtask's report quoted in the epic's final report
REPORT_LIMIT = REPORT_MAX + 6000  # the whole final report: a comment of the system, longer than a person's


def final_report(conn, epic_id: int) -> str:
    """What the epic's page says when its subtasks are all closed: what they
    cost, which of their branches are not merged yet (`unmerged`) and the
    report of the subtask closed last, which is usually the review or the
    release check of the whole epic."""
    stats = conn.execute(
        "SELECT count(*) AS n, sum(c.status = 'done') AS ok, "
        "(SELECT round(sum(coalesce(r.cost_usd, 0)), 2) FROM runs r JOIN tasks s ON s.id = r.task_id "
        " WHERE s.parent_id = ?) AS cost FROM tasks c WHERE c.parent_id = ? AND c.delivers IS NULL", (epic_id, epic_id)
    ).fetchone()
    parts = [f"All {stats['n']} subtasks are closed ({stats['ok'] or 0} done). "
             f"Runs of the subtasks cost about ${stats['cost'] or 0} at API prices."]
    requests = merge_requests(conn, epic_id)
    if requests:
        parts.append("**Merge requests:**\n" + "\n".join(requests))
    left = unmerged(conn, epic_id)
    if left:
        lines = ["**Not merged yet.** The code of the subtasks is on these branches, "
                 "not in the branch checked out in its repository:"]
        for item in left:
            holds = ", ".join(item["holds"])
            lines.append(
                f"- {item['label']} (`{item['repo']}`): `{item['branch']}`, "
                f"{item['ahead']} commit{'' if item['ahead'] == 1 else 's'} ahead of "
                f"`{item['base']}`" + (f", {item['stat']}" if item["stat"] else "")
                + (f". It holds the work of {holds}" if holds else "") + "."
            )
        lines.append("Merge them, or open merge requests from them, before you close the epic.")
        parts.append("\n".join(lines))
    last = last_report(conn, epic_id)
    if last is not None:
        text = last["summary"].strip()
        if len(text) > REPORT_MAX:
            text = text[:REPORT_MAX].rstrip() + "\n\n(cut here: the whole report is on the subtask's page)"
        parts.append(f"**Final report**, from {store.ref_of(conn, last['task_id'])}, {last['title']}:\n\n{text}")
    parts.append("Check the result and close the epic.")
    report = "\n\n".join(parts)
    return report if len(report) <= REPORT_LIMIT else report[:REPORT_LIMIT - 20].rstrip() + "\n\n(cut here)"


def merge_requests(conn, epic_id: int) -> list[str]:
    """A line per merge request task of the epic (repomrs.py): its link and where it stands."""
    from vibetrack import delivery, repomrs

    lines = []
    for task in repomrs.tasks_of(conn, epic_id):
        row = delivery.latest(conn, task["id"])
        if row is None:
            continue
        stage = delivery.STAGES.get(delivery.stage(row), "").format(word=delivery.word(row), landed=0, total=0)
        mark = f"!{row['number']}" if row["provider"] == "gitlab" else f"#{row['number']}"
        link = f"[{row['repo_slug'] or 'merge request'}{mark}]({row['url']})" if row["url"] and row["number"] else (
            f"`{task['delivers']}`")
        lines.append(f"- {link}: {stage or row['state']}, task {store.ref_of(conn, task['id'])}.")
    return lines


def last_report(conn, epic_id: int):
    """The latest summary of the epic's subtask closed last as done, or None."""
    return conn.execute(
        "SELECT r.summary, r.task_id, c.title FROM tasks c JOIN runs r ON r.task_id = c.id "
        "WHERE c.parent_id = ? AND c.status = 'done' AND r.status = 'ok' AND coalesce(r.summary, '') != '' "
        "AND c.delivers IS NULL "  # a merge request task closes last, when merged: its fix is not the report
        "ORDER BY c.closed_at DESC, r.id DESC LIMIT 1", (epic_id,)
    ).fetchone()


def unmerged(conn, epic_id: int) -> list[dict]:
    """The epic's branches that are not in the branch checked out in their
    repository, one per line of work: a branch another one already contains
    is named in its `holds`, not on its own line.

    A run's own branch is `vibetrack/KEY-N-run-R` in its first repository,
    and `vibetrack/KEY-N-run-R-<label>` in the project's other repositories
    (siderepos.py; older runs' agents made their own `vibetrack/KEY-N-...`).
    All are found by the task number, in every repository of the project. Each item: {"label", "repo", "base",
    "branch", "ahead", "stat", "holds"}."""
    epic = store.get_task(conn, epic_id)
    project = store.get_project(conn, epic["project_id"])
    key = project["key"]
    numbers = {r["number"] for r in conn.execute(
        "WITH RECURSIVE below(id) AS (SELECT id FROM tasks WHERE parent_id = ? "
        "UNION SELECT t.id FROM tasks t JOIN below b ON t.parent_id = b.id) "
        "SELECT t.number FROM tasks t JOIN below b ON b.id = t.id", (epic_id,))}
    numbers.add(epic["number"])
    name = re.compile(rf"^vibetrack/{re.escape(key)}-(\d+)-")
    from vibetrack import repomrs  # repomrs builds on this module

    taken = repomrs.carried(conn, epic_id)
    found, seen = [], set()
    for repo in conn.execute("SELECT * FROM repos WHERE project_id = ? ORDER BY id", (epic["project_id"],)):
        try:
            # a folder registered apart inside a repository of the project (`frontend` of a monorepo) has
            # the same branches: they are listed once, under the first folder of that repository
            same = worktree.common_dir(repo["path"])
            if same is not None and same in seen:
                continue
            if same is not None:
                seen.add(same)
            found += repo_unmerged(repo, key, name, numbers, taken.get(str(Path(repo["path"])), []),
                                   agents.field(project, "pr_base"))
        except worktree.WorktreeError:
            continue  # a folder that is gone or not git: nothing to say about it
    return found


def picked(top, sha: str, into: str) -> bool:
    """Every commit of `sha` that `into` lacks is there already as the same change (a cherry-pick, a rebase)."""
    marks = [line[:1] for line in worktree.run_git(top, "cherry", into, sha, check=False).stdout.splitlines()
             if line.strip()]
    return bool(marks) and "+" not in marks


RUN_IN_BRANCH = re.compile(r"-run-(\d+)")


def repo_unmerged(repo, key: str, name, numbers: set, taken=(), pr_base: str | None = None) -> list[dict]:
    """`taken`: commits merge requests already carry; a branch at or inside one of them is not listed.
    `pr_base`: the project's base branch for pull requests, when it sets one (else the host's default)."""
    top = repo["path"]
    if not worktree.run_git(top, "rev-parse", "--git-dir", check=False).returncode == 0:
        return []
    base = worktree.current_branch(top) or "HEAD"
    # merged on the host already (the owner merged its merge request): in the fetched origin/<base>, where
    # <base> is the host's default branch, not the branch checked out here: a local branch the host does not
    # have (a feature branch whose merge request was merged and deleted) holds what the merge queue put in
    # it, and against it the epic's work looked merged and got no merge request
    from vibetrack import delivery  # delivery builds on this module

    remote = None
    if delivery.origin_url(top):
        host_base, remote = None, None
        # the project's base where this repository has it (another repository may have no such branch)
        for candidate in (pr_base, delivery.remote_base(top) or delivery.local_default(top)):
            remote = delivery.fetch_base(top, candidate) if candidate else None
            if remote is not None:
                host_base = candidate
                break
        if remote is None and base != "HEAD":
            remote = delivery.fetch_base(top, base)
        elif remote is not None:
            base = host_base
    taken = [*taken, *([remote] if remote else [])]
    # With a host, merged means merged there: a project that delivers locally
    # merges its subtasks into the local base, which the host has not seen.
    against = remote or base
    listed = worktree.run_git(
        top, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short) %(objectname)",
        f"refs/heads/vibetrack/{key}-*",
    ).stdout.split()
    branches = []
    for ref, sha in zip(listed[::2], listed[1::2]):
        match = name.match(ref)
        if (match and int(match.group(1)) in numbers and not worktree.is_ancestor(top, sha, against)
                and not any(worktree.is_ancestor(top, sha, done) for done in taken)
                and not (remote and picked(top, sha, remote))):
            run = RUN_IN_BRANCH.search(ref)
            branches.append({"branch": ref, "sha": sha, "number": int(match.group(1)),
                             "order": (int(run.group(1)) if run else 0, int(match.group(1)))})
    # the tips: a branch whose commit another branch contains goes under it
    def within(inner, outer) -> bool:
        if inner["sha"] == outer["sha"]:
            # the later runs only started from that commit: the first one made it
            return inner["order"] > outer["order"]
        if worktree.is_ancestor(top, inner["sha"], outer["sha"]):
            return True
        # the same changes picked over to the other branch (a cherry-pick, a rebase)
        cherry = worktree.run_git(top, "cherry", outer["sha"], inner["sha"], against, check=False).stdout.split("\n")
        marks = [line[:1] for line in cherry if line.strip()]
        return bool(marks) and "+" not in marks

    tips = [{**b, "held": set()} for b in branches if not any(within(b, o) for o in branches if o is not b)]
    tips.sort(key=lambda t: -t["number"])
    for item in branches:
        home = next((t for t in tips if t["branch"] != item["branch"] and within(item, t)), None)
        if home is not None:
            if item["sha"] != home["sha"]:  # a branch at the very same commit added nothing of its own
                home["held"].add(item["number"])
    found = []
    for tip in tips:
        ahead = worktree.run_git(top, "rev-list", "--count", f"{against}..{tip['sha']}").stdout.strip()
        stat = worktree.run_git(top, "diff", "--shortstat", f"{against}...{tip['sha']}", check=False).stdout.strip()
        found.append({
            "label": repo["label"] or Path(top).name, "repo": top, "base": base, "branch": tip["branch"],
            "ahead": int(ahead or 0), "stat": stat, "number": tip["number"],
            "holds": [store.ref_text(key, n) for n in sorted(tip["held"] - {tip["number"]})],
        })
    return found


def set_epic(conn, task_id: int, on: bool) -> None:
    """Make a one-off task an epic (its runs plan it) or a plain task again."""
    task = store.get_task(conn, task_id)
    if on and task["kind"] != "once":
        raise store.Invalid("only a one-off task can be an epic", "is_epic")
    conn.execute("UPDATE tasks SET is_epic = ?, updated_at = ? WHERE id = ?", (1 if on else 0, db.now(), task_id))


# ------------------------------------------------------------------ for runs


def queue_args(conn, task) -> dict:
    """`purpose` and `agent_id` for a run of `task`: an epic is planned by
    the Product Owner, any other task is run by its agent."""
    if agents.field(task, "is_epic", 0):
        agent = po_agent(conn, task)
        return {"purpose": PURPOSE, "agent_id": agent["id"] if agent is not None else None}
    agent = agents.for_task(conn, task)
    return {"purpose": None, "agent_id": agent["id"] if agent is not None else None}


def view(conn, task) -> dict | None:
    """What the epic's page shows: the latest plan, shaped for the template."""
    if not agents.field(task, "is_epic", 0):
        return None
    row = latest(conn, task["id"])
    plan = load(row) if row is not None else None
    if plan is not None:
        waves = parallel_waves(plan["subtasks"])
        wave_of = {key: n for n, wave in enumerate(waves, 1) for key in wave}
        for item in plan["subtasks"]:
            item["wave"] = wave_of.get(item["key"])
        models = [i["model"] for i in plan["subtasks"]]
        plan["counts"] = {m: models.count(m) for m in MODEL_CHOICES if models.count(m)}
        plan["waves"] = len(waves)
    po = po_agent(conn, task)
    return {"row": row, "plan": plan, "po": po, "agents": agents.all_agents(conn),
            "models": MODEL_CHOICES, "progress": progress(conn, task["id"])}


def progress(conn, epic_id: int) -> dict:
    """Where the epic's subtasks stand, and which of them wait for the owner
    (in Review or Blocked): nothing after those starts until they are answered.
    `stranded` are the ones closed by hand whose changes were never merged
    (`runchanges.stranded`): closed, but their work is not in."""
    from vibetrack import runchanges  # runchanges builds on store, as this module does
    rows = conn.execute(
        "SELECT t.id, t.title, t.status, p.key || '-' || t.number AS ref FROM tasks t "
        "JOIN projects p ON p.id = t.project_id WHERE t.parent_id = ? ORDER BY t.id", (epic_id,)).fetchall()
    stranded = runchanges.stranded(conn, [r["id"] for r in rows if r["status"] == "done"])
    return {"total": len(rows),
            "closed": sum(1 for r in rows if r["status"] in ("done", "canceled")),
            "working": sum(1 for r in rows if r["status"] == "in_progress"),
            "waiting": [dict(r) for r in rows if r["status"] in ("review", "blocked")],
            "stranded": list(stranded.values())}
