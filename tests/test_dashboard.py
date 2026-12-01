"""The Home dashboard: its numbers, the attention rules, the chart, and the page."""

import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from conftest import logged_in

from vibetrack import db, store, usage
from vibetrack.web import dashboard
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
EVIL = "<script>alert(1)</script>"
ALIVE = {"alive": True, "heartbeat": None}


@pytest.fixture
def berlin():
    """Local time is Europe/Berlin for the test (day boundaries are local)."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.fixture
def home(tmp_path, monkeypatch, berlin):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def app(home):
    return create_app(PORT)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


@pytest.fixture
def project(conn, home):
    repo = home / "repo"
    repo.mkdir()
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def local(*parts) -> int:
    return int(datetime(*parts).timestamp())


# Friday 20 November 2026, 15:00 local time.
NOW = local(2026, 11, 20, 15, 0)


def alive(conn):
    db.set_meta(conn, "daemon_heartbeat", str(db.now()))


def add_run(conn, task_id, status, finished=None, duration=60, outcome=None, summary=None,
            error=None, queued=None, agent_id=None, session_id=None):
    started = finished - duration if finished else None
    queued = queued if queued is not None else (started or NOW) - 5
    return conn.execute(
        "INSERT INTO runs (task_id, trigger, status, queued_at, started_at, finished_at, outcome, "
        "summary, error, agent_id, session_id) VALUES (?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, status, queued, started, finished, outcome, summary, error, agent_id, session_id),
    ).lastrowid


def once(conn, project, title="Task", status="todo", updated=NOW):
    task = store.create_task(conn, project, title, "do it")
    conn.execute("UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?", (status, updated, task))
    return task


def recurring(conn, project, title="Check", enabled=True):
    task = store.create_task(conn, project, title, "check", schedule="daily 09:00")
    if not enabled:
        store.set_enabled(conn, task, False)
    return task


def kinds(attention) -> dict:
    return {item.get("task_id", item["kind"]): item["kind"] for item in attention["rows"]}


# ------------------------------------------------------------------ empty


def test_empty_database_renders_calm_empty_states(client, conn):
    alive(conn)
    data = dashboard.home(conn, NOW, ALIVE)
    assert data["attention"]["count"] == 0
    assert data["kpi"]["rate"] is None and data["kpi"]["time"] == "0m" and data["kpi"]["done"] == 0
    assert data["chart"]["total"] == 0 and len(data["chart"]["days"]) == 14
    page = client.get("/").text
    for text in ("All clear", "No agents working", "Nothing finished yet",
                 "No projects yet", "Create a project", ">–<", "No agents working · Nothing needs you · 0 done this week"):
        assert text in page, text
    assert "Needs your attention" in page  # as the heading for screen readers
    assert 'id="next-h"' not in page  # an empty Up next takes no room
    assert "Show all" not in page


def test_home_is_the_root_and_first_in_the_nav(client, conn):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 200
    nav = re.search(r'<nav class="tabs"[^>]*>(.*?)</nav>', response.text, re.S).group(1)
    links = re.findall(r'<a href="([^"]+)"', nav)
    assert links[0] == "/" and links[1:3] == ["/recurring", "/tasks"]
    assert '<a href="/" aria-current="page">Home</a>' in nav
    assert 'aria-current' not in client.get("/tasks").text.split('<a href="/"', 1)[1].split("</a>", 1)[0]


def test_page_has_no_inline_code_and_no_external_urls(client, conn, project):
    task = once(conn, project, "Footer")
    add_run(conn, task, "ok", NOW - 60, summary="**Done**: fixed it")
    for url in ("/", "/partials/home/attention", "/partials/home/working"):
        text = client.get(url).text
        assert re.findall(r"<script(?![^>]*\bsrc=\"/static/)", text) == [], url
        assert "<style" not in text and " style=" not in text and " on" + "click=" not in text, url
        assert re.findall(r"(?:src|href)=\"(?:https?:)?//", text) == [], url


# ------------------------------------------------------------------- KPIs


def test_kpi_numbers_with_a_pinned_now(conn, project):
    for updated in (NOW - 86400, NOW - 6 * 86400, NOW - 10 * 86400):
        once(conn, project, "Done one", "done", updated)
    once(conn, project, "Still open", "todo", NOW - 86400)
    task = recurring(conn, project)
    add_run(conn, task, "ok", NOW - 2 * 86400, duration=600)
    add_run(conn, task, "ok", NOW - 3 * 86400, duration=300, outcome="blocked")
    add_run(conn, task, "failed", NOW - 4 * 86400, duration=120)
    add_run(conn, task, "ok", NOW - 3600, duration=3600, queued=NOW - 7300)  # queued today, 13:01
    add_run(conn, task, "ok", NOW - 9 * 86400, duration=60)  # the week before
    add_run(conn, task, "ok", NOW - 30 * 86400, duration=60)  # outside the window
    data = dashboard.home(conn, NOW, ALIVE)
    k = data["kpi"]
    assert k["done"] == 2 and k["done_delta"]["text"].startswith("+1") and k["done_delta"]["dir"] == "up"
    assert k["finished"] == 4 and k["rate"] == 50
    assert k["rate_delta"]["text"].startswith("−50 pts") and k["rate_delta"]["dir"] == "down"
    assert k["time"] == "1h 17m"  # 600 + 300 + 120 + 3600 seconds
    assert k["runs_today"] == 1
    assert k["runs_daily"][-1] == 1 and len(k["runs_daily"]) == 14
    assert dashboard.hours_minutes(3 * 3600 + 12 * 60) == "3h 12m"


# -------------------------------------------------------------- attention


def test_attention_kinds_and_a_later_success_clears(conn, project, home):
    failed = once(conn, project, "Broken build")
    add_run(conn, failed, "failed", NOW - 600, error="exit 1\nmore detail")
    timed = once(conn, project, "Slow one")
    add_run(conn, timed, "timeout", NOW - 700, error="killed after 1800s")
    blocked = once(conn, project, "Needs a key")
    add_run(conn, blocked, "ok", NOW - 800, outcome="blocked", summary="I need the API key.\nRESULT: BLOCKED")
    fixed = once(conn, project, "Fixed later")
    add_run(conn, fixed, "failed", NOW - 900)
    add_run(conn, fixed, "ok", NOW - 300)
    streak = recurring(conn, project, "Nightly")
    for minutes in (50, 40, 30):
        add_run(conn, streak, "failed", NOW - minutes * 60, error="boom")
    two = recurring(conn, project, "Two failures")
    add_run(conn, two, "ok", NOW - 5000)
    add_run(conn, two, "failed", NOW - 4000)
    add_run(conn, two, "failed", NOW - 3000)
    off = recurring(conn, project, "Paused job", enabled=False)
    closed = once(conn, project, "Given up", "canceled")
    add_run(conn, closed, "failed", NOW - 100)
    again = once(conn, project, "Already rerunning")
    add_run(conn, again, "failed", NOW - 100)
    add_run(conn, again, "running", queued=NOW - 50)
    gone = home / "gone"
    gone.mkdir()
    store.add_repo(conn, project, str(gone), "docs")
    gone.rmdir()

    attention = dashboard.attention(conn, NOW, {"alive": False, "heartbeat": NOW - 500})
    found = kinds(attention)
    assert found[failed] == "failed" and found[timed] == "failed" and found[blocked] == "blocked"
    assert found[streak] == "streak" and found[two] == "failed" and found[off] == "paused"
    assert fixed not in found and closed not in found and again not in found
    assert found["scheduler"] == "scheduler" and found["repo"] == "repo"
    order = [item["kind"] for item in attention["rows"]]
    assert order == sorted(order, key=dashboard.SEVERITY.index)
    by_task = {item.get("task_id"): item for item in attention["rows"]}
    assert by_task[failed]["reason"] == "Failed: exit 1" and by_task[failed]["action"] == "run"
    assert by_task[timed]["reason"].startswith("Timed out")
    assert by_task[blocked]["reason"] == "I need the API key." and by_task[blocked]["action"] == "open"
    assert "scheduler" not in kinds(dashboard.attention(conn, NOW, ALIVE))


def test_in_progress_without_an_agent_for_30_minutes(conn, project):
    stale = once(conn, project, "Forgotten", "in_progress", NOW - 31 * 60)
    fresh = once(conn, project, "Just moved", "in_progress", NOW - 29 * 60)
    busy = once(conn, project, "Has a run", "in_progress", NOW - 2 * 3600)
    add_run(conn, busy, "running", queued=NOW - 3600)
    held = once(conn, project, "Held by a session", "in_progress", NOW - 2 * 3600)
    conn.execute("UPDATE tasks SET claimed_session = 'interactive', claimed_at = ? WHERE id = ?", (NOW - 7200, held))
    ended = once(conn, project, "Run ended", "in_progress", NOW - 2 * 3600)
    add_run(conn, ended, "interrupted", NOW - 7200, session_id="sess-1")
    conn.execute("UPDATE tasks SET claimed_session = 'sess-1', claimed_at = ? WHERE id = ?", (NOW - 7300, ended))
    found = kinds(dashboard.attention(conn, NOW, ALIVE))
    assert found.get(stale) == "stale" and found.get(ended) == "stale"
    assert fresh not in found and busy not in found and held not in found
    item = next(i for i in dashboard.attention(conn, NOW, ALIVE)["rows"] if i.get("task_id") == stale)
    # Run starts its agent now: the queue only takes To do
    assert item["action"] == "start" and item["reason"] == "In progress, but nobody is working on it."


def test_home_offers_run_for_a_task_nobody_works_on(client, conn, project, token):
    alive(conn)
    stuck = once(conn, project, "Stuck in progress", "in_progress", db.now() - 2 * 3600)
    page = client.get("/").text
    row = page.split("Stuck in progress", 1)[1].split("</li>", 1)[0]
    assert "In progress, but nobody is working on it." in row
    assert f'action="/tasks/{stuck}/run"' in row and ">Run</button>" in row
    response = client.post(f"/tasks/{stuck}/run", data={"_token": token, "ctx": "home"},
                           headers={"HX-Request": "true"})
    assert response.status_code == 200 and "Queued" in response.text
    assert store.has_active_run(conn, stuck)


def test_attention_opens_all_rows_in_a_dialog(client, conn, project):
    alive(conn)
    for n in range(11):
        task = once(conn, project, f"Broken {n}")
        add_run(conn, task, "failed", db.now() - 100 - n)
    attention = dashboard.attention(conn, NOW, ALIVE)
    assert attention["count"] == 11 and len(attention["shown"]) == 8 and len(attention["rest"]) == 3
    page = client.get("/").text
    assert 'data-attention-open>Show more · 8 more' in page
    assert 'class="attention-dialog"' in page and page.count("Run again") == 14
    assert "11 need you" in page


# ------------------------------------------------------------------ chart


def test_chart_days_are_local_and_empty_days_are_kept(conn, project):
    now = local(2026, 3, 30, 10, 0)  # the day after the switch to summer time
    task = once(conn, project)
    add_run(conn, task, "ok", local(2026, 3, 30, 0, 30))  # 22:30 UTC the day before
    add_run(conn, task, "failed", local(2026, 3, 29, 23, 30))
    add_run(conn, task, "ok", local(2026, 3, 29, 1, 0), outcome="blocked")
    add_run(conn, task, "interrupted", local(2026, 3, 20, 12, 0))
    add_run(conn, task, "timeout", local(2026, 3, 17, 23, 59))  # the oldest day of the window
    add_run(conn, task, "ok", local(2026, 3, 17, 0, 0) - 1)  # just before it
    starts = dashboard.day_starts(now)
    assert len(starts) == 15 and starts[-1] == local(2026, 3, 31) and starts[0] == local(2026, 3, 17)
    assert starts[-2] - starts[-3] == 23 * 3600  # 29 March is one hour short
    data = dashboard.home(conn, now, ALIVE)["chart"]
    days = {d["iso"]: d for d in data["days"]}
    assert len(days) == 14 and data["days"][-1]["today"] and data["days"][-1]["axis"] == "Today"
    assert days["2026-03-30"]["done"] == 1 and days["2026-03-30"]["total"] == 1
    assert days["2026-03-29"]["failed"] == 1 and days["2026-03-29"]["blocked"] == 1
    assert days["2026-03-20"]["interrupted"] == 1
    assert days["2026-03-17"]["failed"] == 1 and days["2026-03-17"]["done"] == 0 and "2026-03-16" not in days
    assert days["2026-03-25"]["total"] == 0 and days["2026-03-25"]["segments"] == []
    assert data["total"] == 5 and data["top"] == 2
    assert "5 finished" in data["summary"]


def test_chart_renders_accessibly(client, conn, project):
    task = once(conn, project)
    add_run(conn, task, "ok", db.now() - 60)
    page = client.get("/").text
    assert re.search(r'class="chart" role="img" aria-label="Runs per day over the last 14 days: 1 finished', page)
    assert page.count('<svg class="chart-day') == 14 and 'chart-day is-today' in page
    assert "<caption>Finished runs per day, last 14 days</caption>" in page
    assert re.search(r"<title>[^<]*: 1 finished run \(1 done\)</title>", page)


# ---------------------------------------------------------------- up next


def test_up_next_orders_runs_and_retries(conn, project):
    later = recurring(conn, project, "Three hours")
    soon = recurring(conn, project, "One hour")
    retrying = recurring(conn, project, "Retrying")
    off = recurring(conn, project, "Off", enabled=False)
    for task, at in ((later, NOW + 3 * 3600), (soon, NOW + 3600), (retrying, NOW + 5 * 3600), (off, NOW + 60)):
        conn.execute("UPDATE tasks SET next_run_at = ? WHERE id = ?", (at, task))
    conn.execute("UPDATE tasks SET retry_at = ?, retry_attempt = 2 WHERE id = ?", (NOW + 1800, retrying))
    items = dashboard.up_next(conn)
    assert [(i["task"]["id"], i["retry"]) for i in items] == [
        (retrying, "retry 2/3"), (soon, None), (later, None), (retrying, None)]
    assert items[0]["face"]["name"] == "Claude"


# --------------------------------------------------------- working now


def test_working_now_and_usage(client, conn, project):
    alive(conn)
    page = client.get("/").text
    assert "No agents working" in page and "Weekly limit" not in page
    running = once(conn, project, "Busy task")
    queued = once(conn, project, "Waiting task")
    add_run(conn, running, "running", queued=db.now() - 400, session_id="0f0e0d0c-1111-4222-8333-444455556666")
    conn.execute("UPDATE runs SET started_at = ? WHERE task_id = ?", (db.now() - 330, running))
    add_run(conn, queued, "queued", queued=db.now() - 20)
    usage.save(conn, {"windows": {"five_hour": {"utilization": 0.42}, "seven_day": {"utilization": 0.9}}})
    text = client.get("/partials/home/working").text
    assert "Busy task" in text and "Waiting task" in text and "1 running · 1 queued" in text
    assert "5m" in text and "is-queued" in text
    assert "5-hour limit" in text and 'value="42"' in text and "Weekly limit" in text and 'value="90"' in text
    assert "1 agent working" in client.get("/").text


# ------------------------------------------------------------ escaping


def test_titles_and_summaries_are_escaped(client, conn, project):
    alive(conn)
    conn.execute("UPDATE projects SET name = ?", (EVIL,))
    done = once(conn, project, EVIL)
    add_run(conn, done, "ok", db.now() - 60, summary=EVIL + "\n**bold** " + EVIL)
    broken = once(conn, project, EVIL)
    add_run(conn, broken, "failed", db.now() - 60, error=EVIL)
    live = once(conn, project, EVIL)
    add_run(conn, live, "running", queued=db.now() - 10)
    task = recurring(conn, project, EVIL)
    conn.execute("UPDATE tasks SET next_run_at = ? WHERE id = ?", (db.now() + 600, task))
    for url in ("/", "/partials/home/attention", "/partials/home/working"):
        text = client.get(url).text
        assert "<script>alert" not in text, url
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text, url
    assert "<strong>bold</strong>" in client.get("/").text


# --------------------------------------------------------------- polling


def test_polling_partials_answer_204_when_unchanged(client, conn, project):
    alive(conn)
    task = once(conn, project, "Broken")
    add_run(conn, task, "failed", db.now() - 60)
    page = client.get("/").text
    for name in ("attention", "working"):
        version = re.search(rf'/partials/home/{name}\?v=([0-9a-f]+)', page).group(1)
        assert client.get(f"/partials/home/{name}?v={version}").status_code == 204, name
        assert client.get(f"/partials/home/{name}?v=stale").status_code == 200, name
    add_run(conn, once(conn, project, "New"), "queued", queued=db.now())
    version = re.search(r'/partials/home/working\?v=([0-9a-f]+)', page).group(1)
    assert client.get(f"/partials/home/working?v={version}").status_code == 200


def test_get_never_changes_data(client, conn, project):
    task = once(conn, project, "Broken")
    add_run(conn, task, "failed", db.now() - 60)
    tables = ("projects", "repos", "tasks", "runs", "comments", "meta")

    def snapshot():
        return [[tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables]

    client.get("/")  # the first page view records nothing, but make sure of it below
    before = snapshot()
    for url in ("/", "/partials/home/attention", "/partials/home/working", f"/tasks/{task}/run"):
        client.get(url)
    assert snapshot() == before


# ---------------------------------------------------------------- Run again


def test_run_again_goes_through_the_guarded_route(client, conn, token, project):
    alive(conn)
    task = recurring(conn, project, "Nightly")
    add_run(conn, task, "failed", db.now() - 60, error="boom")
    assert 'hx-post="/tasks/%d/run"' % task in client.get("/").text
    form = {"_token": token, "ctx": "home", "next": "/"}
    refused = client.post(f"/tasks/{task}/run", data={"ctx": "home"}, headers={"HX-Request": "true"})
    assert refused.status_code == 403
    response = client.post(f"/tasks/{task}/run", data=form, headers={"HX-Request": "true"})
    assert response.status_code == 200 and "Queued" in response.text
    run = conn.execute("SELECT * FROM runs WHERE task_id = ? AND status = 'queued'", (task,)).fetchone()
    assert run is not None and f'href="/runs/{run["id"]}"' in response.text
    again = client.post(f"/tasks/{task}/run", data=form, headers={"HX-Request": "true"})
    assert again.status_code == 422 and "already has an active run" in again.text
    assert task not in kinds(dashboard.attention(conn, db.now(), ALIVE))
    plain = client.post(f"/tasks/{task}/run", data=form, follow_redirects=False)
    assert plain.status_code in (303, 422)


# ---------------------------------------------------------- recently done


def test_recently_done_lists_successes_only(client, conn, project):
    task = once(conn, project, "Shipped")
    add_run(conn, task, "ok", NOW - 60, duration=125, summary="Fixed the footer.\nRESULT: DONE")
    add_run(conn, task, "ok", NOW - 50, outcome="blocked", summary="stuck")
    add_run(conn, task, "failed", NOW - 40)
    items = dashboard.recently_done(conn)
    assert len(items) == 1 and items[0]["summary"] == "Fixed the footer." and items[0]["duration"] == "2m 5s"


def test_project_and_agent_rows(conn, project):
    task = once(conn, project, "Shipped", "done", NOW - 3600)
    agent = conn.execute("SELECT id FROM agents WHERE is_default = 1").fetchone()[0]
    add_run(conn, task, "ok", NOW - 3600, duration=600, agent_id=agent)
    add_run(conn, task, "failed", NOW - 1800, duration=200, agent_id=agent)
    data = dashboard.home(conn, NOW, ALIVE)
    row = data["projects"][0]
    assert row["done_week"] == 1 and row["runs"] == 2 and row["last"]["status"] == "failed"
    claude = data["agents"][0]
    assert claude["runs"] == 2 and claude["rate"] == 50 and claude["avg"] == "6m 40s" and claude["working"] == 0


# ------------------------------------------------------------ performance


def test_dashboard_data_is_fast_with_thousands_of_runs(conn, home):
    projects = []
    for n in range(5):
        repo = home / f"repo{n}"
        repo.mkdir()
        projects.append(store.create_project(conn, f"Project {n}", f"P{n}", [str(repo)]))
    tasks = [once(conn, projects[n % 5], f"Task {n}") for n in range(30)]
    tasks += [recurring(conn, projects[n % 5], f"Job {n}") for n in range(10)]
    statuses = ("ok", "ok", "ok", "failed", "timeout", "interrupted")
    rows = []
    for n in range(3000):
        finished = NOW - (n * 397) % (14 * 86400)
        rows.append((tasks[n % len(tasks)], statuses[n % len(statuses)], finished - 300, finished - 240,
                     finished, "blocked" if n % 17 == 0 else None, "summary " * 20))
    with db.tx(conn):
        conn.executemany(
            "INSERT INTO runs (task_id, trigger, status, queued_at, started_at, finished_at, outcome, summary) "
            "VALUES (?, 'schedule', ?, ?, ?, ?, ?, ?)", rows)
    started = time.perf_counter()
    data = dashboard.home(conn, NOW, ALIVE)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, elapsed
    assert data["chart"]["total"] > 2500 and len(data["recent"]) == 6 and len(data["projects"]) == 5


# ----------------------------------------------------------------- Blocked


def blocked_task(conn, project, title="Stuck", reason="Need the staging API key.", updated=NOW, agent=None):
    task = once(conn, project, title, "blocked", updated)
    conn.execute("UPDATE tasks SET blocked_reason = ? WHERE id = ?", (reason, task))
    if agent is not None:
        store.set_task_agent(conn, task, agent)
    add_run(conn, task, "ok", NOW - 60, outcome="blocked", summary=reason, agent_id=agent)
    return task


def test_blocked_tasks_are_a_group_of_their_own_first_in_the_list(conn, project):
    owner = store.create_agent(conn, "Writer")
    review = once(conn, project, "Waits for review", "review", NOW)
    add_run(conn, review, "failed", NOW - 60, error="boom")
    stuck = blocked_task(conn, project, agent=owner)
    old = blocked_task(conn, project, "Older", "Which database?", updated=NOW - 3600)
    attention = dashboard.attention(conn, NOW, ALIVE)
    assert dashboard.SEVERITY.index("blocked") < dashboard.SEVERITY.index("review")
    assert [i["kind"] for i in attention["rows"]][:3] == ["blocked", "blocked", "review"]
    assert attention["blocked"] == 2 and attention["rows"][0]["task_id"] == stuck
    first = attention["rows"][0]
    assert first["reason"] == "Need the staging API key." and first["state"] == "blocked"
    assert first["action"] == "answer" and first["href"] == f"/tasks/{stuck}" and first["who"]["name"] == "Writer"
    assert {r["task_id"] for r in attention["rows"] if "escalate" in r} == {stuck, old}
    # a blocked task is listed once, whatever else its last run says
    assert [r["task_id"] for r in attention["rows"]].count(stuck) == 1


def test_a_blocked_task_names_who_it_is_escalated_to(conn, project):
    ann = store.create_person(conn, "Ann")
    helper = store.create_agent(conn, "Helper")
    writer = store.create_agent(conn, "Writer")
    task = blocked_task(conn, project, agent=writer)

    def escalate():
        return next(r for r in dashboard.attention(conn, NOW, ALIVE)["rows"] if r["task_id"] == task)["escalate"]

    assert (escalate()["name"], escalate()["kind"]) == ("You", "human")  # the owner by default
    store.set_project_escalation(conn, project, ann)
    assert escalate()["name"] == "Ann" and escalate()["face"]["human"]
    store.update_agent(conn, writer, escalate_to=conn.execute("SELECT actor_id FROM agents WHERE id = ?", (helper,)).fetchone()[0])
    assert (escalate()["name"], escalate()["kind"]) == ("Helper", "agent")


def test_home_shows_the_blocked_group_with_the_reason_and_the_name(client, conn, project):
    alive(conn)
    ann = store.create_person(conn, "Ann")
    store.set_project_escalation(conn, project, ann)
    task = blocked_task(conn, project, reason="Need the <i>staging</i> key.")
    once(conn, project, "Plain failure", "todo")
    add_run(conn, store.create_task(conn, project, "Broken", "p"), "failed", db.now() - 100)
    page = client.get("/").text
    section = page.split('id="attention"', 1)[1].split("</section>", 1)[0]
    assert "Blocked: waiting for an answer" in section and "Everything else" in section
    assert section.index("Blocked: waiting for an answer") < section.index("Everything else")
    row = section.split(f'href="/tasks/{task}"', 1)[1].split("</li>", 1)[0]
    assert "Need the &lt;i&gt;staging&lt;/i&gt; key." in row and "<i>staging</i>" not in row
    assert "Escalated to" in row and "Ann" in row and ">Answer</a>" in row
    assert "Run again" not in row
    assert dashboard.home(conn, db.now(), {"alive": True, "heartbeat": db.now()})["kpi"]["attention"] >= 2


def test_a_task_that_left_blocked_leaves_the_list(conn, project):
    task = blocked_task(conn, project)
    assert task in [r.get("task_id") for r in dashboard.attention(conn, NOW, ALIVE)["rows"]]
    store.set_status(conn, task, "in_progress")
    # In progress with a blocked run behind it is "nobody works on it", not Blocked
    rows = [r for r in dashboard.attention(conn, NOW, ALIVE)["rows"] if r.get("task_id") == task]
    assert all("escalate" not in r for r in rows)
