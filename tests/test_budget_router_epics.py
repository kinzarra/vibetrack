"""Usage settings, the auto model and epics planned by a Product Owner."""

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest

from vibetrack import agents, db, plans, router, runner, scheduler, settings, store, taskqueue, usage


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    for key in settings.SETTINGS.values():
        monkeypatch.delenv(key.env, raising=False)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def project(conn, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def agent(conn, name, role="", model=None):
    return store.create_agent(conn, name=name, role=role, model=model)


def task(conn, project, title, prompt="do it", **kw):
    return store.get_task(conn, store.create_task(conn, project, title, prompt, **kw))


def ran(conn, task_id, model, status="ok", outcome="done", at=None):
    run_id = db.queue_run(conn, task_id, "manual", queued_at=at)
    conn.execute("UPDATE runs SET status = ?, outcome = ?, model = ?, finished_at = ? WHERE id = ?",
                 (status, outcome, model, db.now(), run_id))
    return run_id


# ---------------------------------------------------------------- router


def test_auto_picks_sonnet_for_ordinary_work(conn, project):
    model, reason = router.choose(conn, task(conn, project, "Add a button to the task page"))
    assert model == "sonnet" and "ordinary" in reason


def test_auto_picks_opus_for_risky_work_and_says_why(conn, project):
    model, reason = router.choose(conn, task(conn, project, "Add a database migration for the plans table"))
    assert model == "opus" and reason.startswith("risky work (")
    model, _ = router.choose(conn, task(conn, project, "\u041f\u0435\u0440\u0435\u0434\u0435\u043b\u0430\u0442\u044c \u0430\u0440\u0445\u0438\u0442\u0435\u043a\u0442\u0443\u0440\u0443 \u043e\u0447\u0435\u0440\u0435\u0434\u0438"))
    assert model == "opus"


def test_auto_picks_haiku_for_text_only_work(conn, project):
    model, reason = router.choose(conn, task(conn, project, "Fix typos in the README", "Wording only."))
    assert model == "haiku" and "text" in reason
    # text work that names code stays on sonnet
    assert router.choose(conn, task(conn, project, "Update the docs and the API tests"))[0] == "sonnet"


def test_planning_always_uses_opus(conn, project):
    assert router.choose(conn, task(conn, project, "Fix typos"), purpose="plan")[0] == "opus"


def test_two_failures_step_one_model_up(conn, project):
    t = task(conn, project, "Add a button")
    ran(conn, t["id"], "sonnet", status="failed", outcome=None)
    assert router.choose(conn, t)[0] == "sonnet"  # one failure is not enough
    ran(conn, t["id"], "sonnet", outcome="blocked")
    model, reason = router.choose(conn, t)
    assert model == "opus" and "2 earlier runs" in reason


def test_the_opus_quota_keeps_risky_work_on_sonnet(conn, project, monkeypatch):
    monkeypatch.setenv("VIBETRACK_OPUS_SHARE", "50")
    other = task(conn, project, "Old work")
    for model in ("opus", "opus", "sonnet"):
        ran(conn, other["id"], model)
    model, reason = router.choose(conn, task(conn, project, "Database migration"))
    assert model == "sonnet" and "67%" in reason and "limit 50%" in reason
    monkeypatch.setenv("VIBETRACK_OPUS_SHARE", "100")
    assert router.choose(conn, task(conn, project, "Database migration"))[0] == "opus"


def test_a_run_records_the_model_it_used_and_why(conn, project):
    bot = agent(conn, "Bot", model="auto")
    t = task(conn, project, "Schema change for users", agent_id=bot)
    settings_, model, reason = runner.pick_model(conn, t, None, agents.resolve(conn, t), planning=False)
    assert settings_["model"] == model == "opus" and "schema" in reason
    fixed = task(conn, project, "Anything", agent_id=agent(conn, "Fixed", model="haiku"))
    assert runner.pick_model(conn, fixed, None, agents.resolve(conn, fixed), planning=False)[1:] == (
        "haiku", "the agent's model")
    # "auto" never reaches the command line
    cmd = runner.build_command("claude", t, "s", [], settings=settings_)
    assert "--model=opus" in cmd and "--model=auto" not in cmd


# ---------------------------------------------------------------- settings and the queue


def test_profiles_write_their_values_and_are_recognised(home):
    assert settings.current_profile() is None or settings.current_profile() in settings.PROFILES
    settings.apply_profile("economy")
    assert settings.current_profile() == "economy"
    assert settings.workers() == 2 and settings.value("opus_share") == 15
    settings.save("workers", 5)
    assert settings.current_profile() is None  # a custom mix


def test_the_weekly_pause_stops_the_queue(conn, project, monkeypatch):
    bot = agent(conn, "Bot")
    task(conn, project, "Queued work", agent_id=bot)
    usage.save(conn, {"windows": {"seven_day": {"utilization": 0.9, "resets_at": db.now() + 3600}}})
    assert taskqueue.plan(conn, 3)["entries"][0]["take"]
    monkeypatch.setenv("VIBETRACK_PAUSE_AT_WEEK", "85")
    planned = taskqueue.plan(conn, 3)
    assert planned["week"] == {"percent": 90, "cap": 85}
    entry = planned["entries"][0]
    assert not entry["take"] and "90% of the week" in taskqueue.describe(entry)
    assert taskqueue.claim(conn, 3) == []


def test_forecast_tells_when_the_window_runs_out(conn):
    now = 1_000_000
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.5, "resets_at": now + 3 * 3600}}})
    # 2 hours into a 5-hour window, half used: it runs out 4 hours after it began
    assert usage.forecast(conn, now=now) == now - 2 * 3600 + 4 * 3600


# ---------------------------------------------------------------- epics


PLAN = {
    "summary": "Two parts.",
    "subtasks": [
        {"key": "s1", "title": "API for plans", "prompt": "Add the API.", "acceptance": ["tests pass"],
         "agent": "backend", "model": "sonnet", "model_reason": "plain API", "size": "M",
         "areas": ["src/api"], "depends_on": []},
        {"key": "s2", "title": "Plans page", "prompt": "Add the page.", "agent": "Frontend",
         "model": "auto", "areas": ["src/web"], "depends_on": ["s1"]},
        {"key": "s3", "title": "API docs", "prompt": "Document it.", "agent": "Nobody",
         "model": "weird", "areas": ["src/api/README.md"], "depends_on": []},
    ],
}


def answer(plan=PLAN) -> str:
    return f"Here is the plan.\n\n```json\n{json.dumps(plan)}\n```\n\nRESULT: DONE"


def test_an_epic_is_planned_by_the_product_owner(conn, project):
    agent(conn, "Backend", role="Backend engineer")
    po = agent(conn, "Pat", role="Product Owner", model="opus")
    epic = task(conn, project, "Plans feature")
    plans.set_epic(conn, epic["id"], True)
    epic = store.get_task(conn, epic["id"])
    assert store.run_args(conn, epic) == {"purpose": "plan", "agent_id": po}
    run_id = store.run_now(conn, epic["id"])
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    settings_, model, reason = runner.pick_model(conn, epic, run, agents.resolve(conn, epic, po), planning=True)
    assert settings_["permission_mode"] == "default" and settings_["allowed_tools"] == plans.PO_TOOLS
    assert model == "opus" and reason == "the Product Owner's model"
    text = runner.run_input(conn, run, epic, resume=False, files_note="")
    assert "Plan the epic below" in text and "Plans feature" in text
    assert "Backend: Backend engineer" in text and "Pat:" not in text  # the PO does not assign itself


def test_a_plan_is_checked_and_kept_as_a_draft(conn, project):
    agent(conn, "Backend")
    agent(conn, "Frontend")
    epic = task(conn, project, "Plans feature")
    outcome, summary = plans.ingest(conn, epic, None, answer())
    assert outcome == "done" and "3 subtasks" in summary
    plan = plans.load(plans.draft(conn, epic["id"]))
    by_key = {i["key"]: i for i in plan["subtasks"]}
    assert by_key["s1"]["agent"] == "Backend"  # names match whatever the case
    assert by_key["s3"]["agent"] is None and by_key["s3"]["model"] == "auto"
    # s3 changes a file inside s1's area: it waits for s1
    assert by_key["s3"]["depends_on"] == ["s1"] and by_key["s3"]["auto_deps"] == ["s1"]
    assert plans.parallel_waves(plan["subtasks"]) == [["s1"], ["s2", "s3"]]


@pytest.mark.parametrize("text, why", [
    ("no json here", "no ```json block"),
    ("```json\n{nope}\n```", "does not parse"),
    ("```json\n{\"subtasks\": []}\n```", "no subtasks"),
    ("```json\n" + json.dumps({"subtasks": [{"key": "a", "title": "t", "prompt": "p", "depends_on": ["b"]}]})
     + "\n```", "unknown keys"),
    ("```json\n" + json.dumps({"subtasks": [
        {"key": "a", "title": "t", "prompt": "p", "depends_on": ["b"]},
        {"key": "b", "title": "t", "prompt": "p", "depends_on": ["a"]}]}) + "\n```", "cycle"),
])
def test_a_broken_plan_blocks_with_the_reason(conn, project, text, why):
    outcome, summary = plans.ingest(conn, task(conn, project, "Epic"), None, text)
    assert outcome == "blocked" and why in summary


def test_approving_a_plan_creates_ordered_subtasks(conn, project):
    backend = agent(conn, "Backend")
    frontend = agent(conn, "Frontend")
    epic = task(conn, project, "Plans feature")
    plans.set_epic(conn, epic["id"], True)
    plans.ingest(conn, epic, None, answer())
    ids = plans.approve(conn, epic["id"], keep=["s1", "s2"], overrides={"s2": {"model": "opus"}})
    assert len(ids) == 2
    subs = {t["title"]: t for t in conn.execute("SELECT * FROM tasks WHERE parent_id = ?", (epic["id"],))}
    assert set(subs) == {"API for plans", "Plans page"}
    assert subs["API for plans"]["agent_id"] == backend and subs["Plans page"]["agent_id"] == frontend
    assert subs["Plans page"]["model"] == "opus"
    assert "Done when:\n- tests pass" in subs["API for plans"]["prompt"]
    deps = conn.execute("SELECT task_id, depends_on_id FROM task_deps").fetchall()
    assert [tuple(d) for d in deps] == [(subs["Plans page"]["id"], subs["API for plans"]["id"])]
    assert store.get_task(conn, epic["id"])["status"] == "in_progress"
    assert plans.latest(conn, epic["id"])["status"] == "approved"
    with pytest.raises(store.Invalid):
        plans.approve(conn, epic["id"])  # nothing waits for approval any more


def test_an_epic_comes_back_when_its_subtasks_are_closed(conn, project):
    agent(conn, "Backend")
    agent(conn, "Frontend")
    epic = task(conn, project, "Plans feature")
    plans.set_epic(conn, epic["id"], True)
    plans.ingest(conn, epic, None, answer())
    ids = plans.approve(conn, epic["id"])
    assert plans.settle_epics(conn) == []
    for sub in ids:
        store.set_status(conn, sub, "done")
    assert plans.settle_epics(conn) == [epic["id"]]
    assert store.get_task(conn, epic["id"])["status"] == "review"


def finished_epic(conn, project, title="Plans feature"):
    """An epic In progress whose only subtask is closed."""
    epic = store.create_task(conn, project, title, "big", status="in_progress")
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (epic,))
    sub = store.create_task(conn, project, "Part", "p", parent_id=epic)
    store.set_status(conn, sub, "done")
    return epic


def wait_for(what, seconds=10):
    deadline = time.monotonic() + seconds
    while not what() and time.monotonic() < deadline:
        time.sleep(0.02)
    return what()


def test_a_host_that_does_not_answer_holds_up_only_the_epics(conn, project, monkeypatch):
    """The tick asked it itself: no run started and no schedule fired meanwhile."""
    epic = finished_epic(conn, project)
    asked, answer_now = threading.Event(), threading.Event()
    monkeypatch.setattr(plans, "unmerged", lambda c, e: asked.set() or answer_now.wait(20) and [])
    daemon = scheduler.Daemon(workers=1)
    started = []
    monkeypatch.setattr(daemon, "dispatch", started.append)
    try:
        daemon.tick(conn)
        assert asked.wait(10) and daemon.settling
        waiting = task(conn, project, "Next", status="todo")
        daemon.tick(conn)  # goes on while the host is silent
        assert len(started) >= 1 and store.has_active_run(conn, waiting["id"])
        conn.execute("UPDATE runs SET status = 'cancelled', finished_at = ?", (db.now(),))
        daemon.drain(conn, {"requested_by": "test"})
        assert daemon.stop_reason is None  # a restart waits for the pass
        answer_now.set()
        assert wait_for(lambda: not daemon.settling)
        assert store.get_task(conn, epic)["status"] == "review"
    finally:
        answer_now.set()
        daemon.stop()


def test_an_epic_changed_while_the_host_answered_is_left_alone(conn, project, monkeypatch):
    canceled, grown = finished_epic(conn, project, "One"), finished_epic(conn, project, "Two")

    def meanwhile(c, epic_id):
        if epic_id == canceled:
            store.set_status(conn, canceled, "canceled")
        else:
            store.create_task(conn, project, "One more", "p", parent_id=grown)
        return [{"repo": path, "branch": "vibetrack/SITE-2-run-1",
                 "number": 2, "label": "repo", "run": 1, "base": "main", "ahead": 1, "stat": "", "holds": []}]

    from vibetrack import delivery
    path = conn.execute("SELECT path FROM repos").fetchone()[0]
    monkeypatch.setattr(plans, "unmerged", meanwhile)
    monkeypatch.setattr(delivery, "origin_url", lambda top: "git@github.com:o/r.git")
    before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert plans.settle_epics(conn) == []
    assert store.get_task(conn, canceled)["status"] == "canceled"
    assert store.get_task(conn, grown)["status"] == "in_progress"
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before + 1  # no merge request task
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0


def test_an_epic_that_fails_holds_up_no_other_and_is_tried_again_later(conn, project, monkeypatch):
    broken, fine = finished_epic(conn, project, "Broken"), finished_epic(conn, project, "Fine")

    def unmerged(c, epic_id):
        if epic_id == broken:
            raise RuntimeError("no luck")
        return []

    monkeypatch.setattr(plans, "unmerged", unmerged)
    daemon = scheduler.Daemon(workers=1)
    try:
        daemon.dispatch_epics(conn)
        assert wait_for(lambda: not daemon.settling)
        assert [store.get_task(conn, e)["status"] for e in (broken, fine)] == ["in_progress", "review"]
        daemon.dispatch_epics(conn)
        assert not daemon.settling  # not on every tick
        monkeypatch.setattr(plans, "unmerged", lambda c, e: [])
        daemon.settle_at = 0.0
        daemon.dispatch_epics(conn)
        assert wait_for(lambda: store.get_task(conn, broken)["status"] == "review")
    finally:
        daemon.stop()


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


def commit(folder, name, text="x"):
    (Path(folder) / name).write_text(text)
    git(folder, "add", name)
    git(folder, "commit", "-qm", name)


def plans_rest(conn, epic_id, skip):
    return [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE parent_id = ?", (epic_id,)) if r["id"] not in skip]


def last_comment(conn, task_id):
    return conn.execute("SELECT body FROM comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                        (task_id,)).fetchone()["body"]


def test_the_closed_epic_reports_its_unmerged_branches_and_the_last_report(conn, tmp_path):
    backend, frontend = tmp_path / "backend", tmp_path / "frontend"
    for folder in (backend, frontend):
        folder.mkdir()
        git(folder, "init", "-q", "-b", "main")
        commit(folder, "README")
    project = store.create_project(conn, "Site", "SITE", [str(backend), str(frontend)])
    agent(conn, "Backend")
    agent(conn, "Frontend")
    epic = task(conn, project, "Plans feature")
    plans.set_epic(conn, epic["id"], True)
    plans.ingest(conn, epic, None, answer())
    first, second, *_ = plans.approve(conn, epic["id"])
    one, two = (store.ref_of(conn, i) for i in (first, second))
    # backend: the first subtask's branch, then the second one built on it
    git(backend, "checkout", "-qb", f"vibetrack/{one}-run-1-backend")
    commit(backend, "api.py")
    git(backend, "checkout", "-qb", f"vibetrack/{two}-run-2-backend")
    commit(backend, "more.py")
    # frontend: the first one merged already, the second one not; another project's branch is not ours
    git(frontend, "checkout", "-qb", f"vibetrack/{one}-run-1")
    commit(frontend, "page.ts")
    git(frontend, "checkout", "-q", "main")
    git(frontend, "merge", "-q", "--ff-only", f"vibetrack/{one}-run-1")
    git(frontend, "branch", f"vibetrack/{two}-run-2")
    git(frontend, "checkout", "-q", f"vibetrack/{two}-run-2")
    commit(frontend, "style.css")
    git(frontend, "branch", "vibetrack/OTHER-2-run-9")
    git(frontend, "checkout", "-q", "main")
    git(backend, "checkout", "-q", "main")
    for sub in plans_rest(conn, epic["id"], (first, second)):
        store.set_status(conn, sub, "done")
    long_report = "Ready to ship: merge backend, then frontend.\n\n" + "A finding of the review. " * 200
    for sub, summary in ((first, "first done"), (second, long_report)):
        run_id = ran(conn, sub, "sonnet")
        conn.execute("UPDATE runs SET summary = ? WHERE id = ?", (summary, run_id))
        store.set_status(conn, sub, "done")

    assert plans.settle_epics(conn) == [epic["id"]]
    report = last_comment(conn, epic["id"])
    assert f"`vibetrack/{two}-run-2-backend`, 2 commits ahead of `main`" in report
    assert f"It holds the work of {one}." in report
    assert f"`vibetrack/{two}-run-2`, 1 commit ahead of `main`" in report
    assert f"vibetrack/{one}-run-1`" not in report  # merged into main already
    assert f"vibetrack/{one}-run-1-backend" not in report  # inside the second one's branch
    assert "OTHER" not in report
    assert f"**Final report**, from {two}, " in report
    assert "Ready to ship: merge backend, then frontend." in report
    assert len(report) > store.COMMENT_MAX  # a long report is kept whole, not refused


def test_work_merged_into_the_local_base_only_is_still_unmerged_for_the_host(tmp_path):
    """A project that delivers locally merges its subtasks into the local
    main; the host has not seen them, so they still need a merge request."""
    host, repo = tmp_path / "host.git", tmp_path / "repo"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(host))
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, "README")
    git(repo, "remote", "add", "origin", str(host))
    git(repo, "push", "-q", "origin", "main")
    # SITE-1 (run 5) is merged into the local main; SITE-2 and SITE-3 started from there and added nothing
    git(repo, "checkout", "-qb", "vibetrack/SITE-1-run-5")
    commit(repo, "scrub.py")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge SITE-1", "vibetrack/SITE-1-run-5")
    git(repo, "branch", "vibetrack/SITE-3-run-6")
    git(repo, "branch", "vibetrack/SITE-2-run-7")
    # SITE-4 is merged locally too, and pushed: merged on the host
    git(repo, "checkout", "-qb", "vibetrack/SITE-4-run-8", "origin/main")
    commit(repo, "done.py")
    git(repo, "push", "-q", "origin", "vibetrack/SITE-4-run-8:main")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "-m", "Merge SITE-4", "vibetrack/SITE-4-run-8")
    name = re.compile(r"^vibetrack/SITE-(\d+)-")
    found = plans.repo_unmerged({"path": str(repo), "label": "service"}, "SITE", name, {1, 2, 3, 4})
    # the merge is carried by the first run that stood on it (run 6, not run 7, which only started there)
    assert [(f["branch"], f["ahead"], f["holds"]) for f in found] == [("vibetrack/SITE-3-run-6", 2, ["SITE-1"])]
    # checked out: a branch of the owner the host does not have, into which everything was merged
    git(repo, "checkout", "-qb", "fix/gone-on-the-host")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge SITE-3", "vibetrack/SITE-3-run-6")
    found = plans.repo_unmerged({"path": str(repo), "label": "service"}, "SITE", name, {1, 2, 3, 4})
    assert [(f["branch"], f["base"]) for f in found] == [("vibetrack/SITE-3-run-6", "main")]
    # a project whose pull requests go to `develop`, which holds that work already: nothing is left
    git(repo, "push", "-q", "origin", "fix/gone-on-the-host:develop")
    assert plans.repo_unmerged({"path": str(repo), "label": "service"}, "SITE", name, {1, 2, 3, 4},
                               pr_base="develop") == []
    git(repo, "checkout", "-q", "main")
    # without a host, the local main is the base, and all of it is merged
    git(repo, "remote", "remove", "origin")
    assert plans.repo_unmerged({"path": str(repo), "label": "service"}, "SITE", name, {1, 2, 3, 4}) == []


def test_an_epic_whose_work_is_merged_says_nothing_about_branches(conn, project):
    agent(conn, "Backend")
    agent(conn, "Frontend")
    epic = task(conn, project, "Plans feature")
    plans.set_epic(conn, epic["id"], True)
    plans.ingest(conn, epic, None, answer())
    for sub in plans.approve(conn, epic["id"]):
        store.set_status(conn, sub, "done")
    assert plans.settle_epics(conn) == [epic["id"]]
    report = last_comment(conn, epic["id"])
    assert "Not merged" not in report and "Final report" not in report
    assert report.endswith("Check the result and close the epic.")


def test_the_queue_plans_an_epic_instead_of_running_it(conn, project):
    po = agent(conn, "PO", role="product owner")
    epic = task(conn, project, "Big thing")
    plans.set_epic(conn, epic["id"], True)
    run_ids = taskqueue.claim(conn, 3)
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_ids[0],)).fetchone()
    assert run["purpose"] == "plan" and run["agent_id"] == po


# ---------------------------------------------------------------- web


@pytest.fixture
def app(home):
    from vibetrack.web.app import create_app
    return create_app(7878)


@pytest.fixture
def client(app):
    from conftest import logged_in
    return logged_in(app, "http://127.0.0.1:7878")


def test_the_usage_page_shows_spend_and_saves_a_profile(app, client, conn, project):
    bot = agent(conn, "Bot")
    t = task(conn, project, "Work", agent_id=bot)
    ran(conn, t["id"], "opus")
    conn.execute("UPDATE runs SET cost_usd = 1.5, agent_id = ?", (bot,))
    page = client.get("/usage").text
    assert "How hard agents work" in page and "Economy" in page and "Bot" in page and "opus" in page
    assert 'aria-current="page">Usage' in page
    response = client.post("/settings/usage", data={"_token": app.state.token, "profile": "economy"},
                           follow_redirects=False)
    assert response.status_code == 303 and settings.current_profile() == "economy"
    response = client.post("/settings/usage", data={"_token": app.state.token, "profile": "custom",
                                                     "opus_share": "300"})
    assert response.status_code == 422 and settings.value("opus_share") == 15


def test_an_epic_plan_is_approved_from_its_page(app, client, conn, project):
    backend = agent(conn, "Backend")
    agent(conn, "Frontend")
    response = client.post("/tasks", data={"_token": app.state.token, "kind": "once", "project_id": str(project),
                                           "title": "Plans feature", "prompt": "Build plans.", "is_epic": "1",
                                           "timeout_sec": "1800"}, follow_redirects=False)
    epic_id = int(response.headers["location"].rsplit("/", 1)[1])
    epic = store.get_task(conn, epic_id)
    assert epic["is_epic"] == 1
    assert "Plan with" in client.get(f"/tasks/{epic_id}").text
    plans.ingest(conn, epic, None, answer())
    page = client.get(f"/tasks/{epic_id}").text
    assert "Epic plan" in page and "API for plans" in page and "Approve: create the subtasks" in page
    response = client.post(f"/tasks/{epic_id}/plan/approve", data={
        "_token": app.state.token, "keep_s1": "1", "agent_s1": str(backend), "model_s1": "haiku",
    }, follow_redirects=False)
    assert response.status_code == 303
    subs = conn.execute("SELECT title, agent_id, model FROM tasks WHERE parent_id = ?", (epic_id,)).fetchall()
    assert [tuple(s) for s in subs] == [("API for plans", backend, "haiku")]
    page = client.get(f"/tasks/{epic_id}").text
    assert "Plan approved" in page and "0 of 1 closed" in page and "waits for your review" not in page
    sub = conn.execute("SELECT id FROM tasks WHERE parent_id = ?", (epic_id,)).fetchone()["id"]
    store.set_status(conn, sub, "review")  # the page says who the epic is waiting for
    page = client.get(f"/tasks/{epic_id}").text
    assert "waits for your review" in page and f'href="/tasks/{sub}"' in page and "1 waiting for you" in page


def test_auto_is_a_model_choice_for_agents(client):
    assert 'value="auto"' in client.get("/agents/new?role=backend").text


def test_a_plain_task_offers_a_visible_epic_button_until_it_is_one(app, client, conn, project):
    response = client.post("/tasks", data={"_token": app.state.token, "kind": "once", "project_id": str(project),
                                           "title": "Big job", "prompt": "Build it.", "timeout_sec": "1800"},
                           follow_redirects=False)
    task_id = int(response.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/tasks/{task_id}").text
    assert 'class="epic-offer"' in page and "Turn into an epic" in page
    assert 'class="btn primary" type="submit">Turn into an epic' in page
    client.post(f"/tasks/{task_id}/epic", data={"_token": app.state.token, "on": "1"})
    assert "Turn into an epic" not in client.get(f"/tasks/{task_id}").text
