"""The data layer shared by the CLI and the web UI."""

import sqlite3

import pytest

from vibetrack import actors, agents, db, paths, scheduler, settings, store


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.fixture
def project(conn, repo):
    return store.create_project(conn, "Site", "SITE", [str(repo)])


def task_row(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def test_create_project_with_repos(conn, repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    project_id = store.create_project(conn, " Landing ", "land", [str(repo), str(other), str(repo)])
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    assert (row["key"], row["name"]) == ("LAND", "Landing")
    paths = [r["path"] for r in conn.execute("SELECT path FROM repos ORDER BY id")]
    assert paths == [str(repo.resolve()), str(other.resolve())]


def test_project_path_with_tilde_is_expanded(conn, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "code").mkdir()
    store.create_project(conn, "Home", "HOME", ["~/code"])
    assert conn.execute("SELECT path FROM repos").fetchone()["path"] == str((tmp_path / "code").resolve())


@pytest.mark.parametrize(
    "name, key, paths, field",
    [
        ("", "OK", None, "name"),
        ("x" * 101, "OK", None, "name"),
        ("Site", "A", None, "key"),
        ("Site", "TOOLONGKEY", None, "key"),
        ("Site", "MY-KEY", None, "key"),
        ("Site", "ÄB", None, "key"),
        ("Site", "OK", [], "repo"),
        ("Site", "OK", ["/nonexistent/vibetrack-path"], "repo"),
    ],
)
def test_create_project_rejects_bad_input(conn, repo, name, key, paths, field):
    with pytest.raises(store.Invalid) as error:
        store.create_project(conn, name, key, [str(repo)] if paths is None else paths)
    assert error.value.field == field
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0


def test_project_key_must_be_unique(conn, repo, project):
    with pytest.raises(store.KeyTaken):
        store.create_project(conn, "Other", "site", [str(repo)])


def test_file_is_not_a_repository(conn, tmp_path):
    file = tmp_path / "file.txt"
    file.write_text("x")
    with pytest.raises(store.Invalid, match="not a directory"):
        store.create_project(conn, "Site", "SITE", [str(file)])


def test_rename_and_repos(conn, project, tmp_path):
    store.update_project(conn, project, "New name")
    assert conn.execute("SELECT name FROM projects").fetchone()["name"] == "New name"
    with pytest.raises(store.Invalid):
        store.update_project(conn, project, "  ")
    other = tmp_path / "other"
    other.mkdir()
    repo_id = store.add_repo(conn, project, str(other))
    with pytest.raises(store.Invalid, match="already"):
        store.add_repo(conn, project, str(other))
    store.remove_repo(conn, repo_id)
    (last,) = conn.execute("SELECT id FROM repos").fetchall()
    with pytest.raises(store.Invalid, match="last repository"):
        store.remove_repo(conn, last["id"])


def test_delete_project_refused_while_a_run_is_active(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    store.run_now(conn, task_id)
    with pytest.raises(store.Invalid):
        store.delete_project(conn, project)
    conn.execute("UPDATE runs SET status = 'ok'")
    store.delete_project(conn, project)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_create_tasks_of_both_kinds(conn, project):
    once = task_row(conn, store.create_task(conn, project, " Fix it ", "do"))
    assert (once["kind"], once["title"], once["status"], once["next_run_at"]) == ("once", "Fix it", "todo", None)
    before = db.now()
    recurring = task_row(conn, store.create_task(
        conn, project, "Check", "do", schedule="every 2h", model=" sonnet ",
        allowed_tools="Read", timeout_sec="600", max_budget_usd="1.5",
    ))
    assert recurring["kind"] == "recurring"
    assert before + 7200 <= recurring["next_run_at"] <= db.now() + 7200
    assert (recurring["model"], recurring["timeout_sec"], recurring["max_budget_usd"]) == ("sonnet", 600, 1.5)


@pytest.mark.parametrize(
    "fields, field",
    [
        ({"title": ""}, "title"),
        ({"title": "   "}, "title"),
        ({"title": "x" * 201}, "title"),
        ({"prompt": " \n "}, "prompt"),
        ({"prompt": "x" * (store.PROMPT_MAX + 1)}, "prompt"),
        ({"schedule": "sometimes"}, "schedule"),
        ({"schedule": "every 10s"}, "schedule"),
        ({"timeout_sec": 59}, "timeout_sec"),
        ({"timeout_sec": 14401}, "timeout_sec"),
        ({"timeout_sec": "soon"}, "timeout_sec"),
        ({"max_budget_usd": 0}, "max_budget_usd"),
        ({"max_budget_usd": "-1"}, "max_budget_usd"),
        ({"max_budget_usd": "nan"}, "max_budget_usd"),
        ({"max_budget_usd": "lots"}, "max_budget_usd"),
        ({"repo_id": 999}, "repo_id"),
    ],
)
def test_create_task_rejects_bad_fields(conn, project, fields, field):
    args = {"title": "t", "prompt": "p", **fields}
    with pytest.raises(store.Invalid) as error:
        store.create_task(conn, project, **args)
    assert error.value.field == field
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_create_task_limits_are_inclusive(conn, project):
    store.create_task(conn, project, "x" * 200, "p" * store.PROMPT_MAX, timeout_sec=60)
    store.create_task(conn, project, "t", "p", timeout_sec=14400, max_budget_usd=0.01)


def test_task_in_missing_project(conn):
    with pytest.raises(store.NotFound):
        store.create_task(conn, 42, "t", "p")


def test_schedule_change_recomputes_next_run(conn, project):
    task_id = store.create_task(conn, project, "t", "p", schedule="every 1h")
    conn.execute("UPDATE tasks SET next_run_at = 5, retry_at = 7, retry_attempt = 2, updated_at = 0 WHERE id = ?", (task_id,))
    store.update_task(conn, task_id, schedule="every 3h")
    task = task_row(conn, task_id)
    assert task["schedule"] == "every 3h"
    assert task["next_run_at"] >= db.now() + 3 * 3600 - 2
    assert task["retry_at"] is None and task["retry_attempt"] == 0
    assert task["updated_at"] > 0


def test_update_without_schedule_change_keeps_next_run(conn, project):
    task_id = store.create_task(conn, project, "t", "p", schedule="every 1h")
    conn.execute("UPDATE tasks SET next_run_at = 5 WHERE id = ?", (task_id,))
    store.update_task(conn, task_id, title="new", schedule="every 1h")
    task = task_row(conn, task_id)
    assert (task["title"], task["next_run_at"]) == ("new", 5)


def test_update_checks_fields_and_kind(conn, project):
    recurring = store.create_task(conn, project, "t", "p", schedule="every 1h")
    once = store.create_task(conn, project, "t", "p")
    with pytest.raises(store.Invalid):
        store.update_task(conn, recurring, schedule="")
    with pytest.raises(store.Invalid):
        store.update_task(conn, once, schedule="daily 09:00")
    with pytest.raises(store.Invalid):
        store.update_task(conn, once, title="")
    assert task_row(conn, once)["kind"] == "once"


def test_enabling_a_disabled_task_does_not_catch_up(conn, project):
    task_id = store.create_task(conn, project, "t", "p", schedule="every 1h")
    store.set_enabled(conn, task_id, False)
    # The task was off for a long time: its old slot is far in the past.
    conn.execute("UPDATE tasks SET next_run_at = 1000 WHERE id = ?", (task_id,))
    store.set_enabled(conn, task_id, True)
    task = task_row(conn, task_id)
    assert task["enabled"] == 1
    assert task["next_run_at"] > db.now()
    assert scheduler.claim_due(conn) == []


def test_only_recurring_tasks_are_switched_and_only_one_offs_have_status(conn, project):
    recurring = store.create_task(conn, project, "t", "p", schedule="every 1h")
    once = store.create_task(conn, project, "t", "p")
    with pytest.raises(store.Invalid):
        store.set_enabled(conn, once, False)
    with pytest.raises(store.Invalid):
        store.set_status(conn, recurring, "done")
    with pytest.raises(store.Invalid):
        store.set_status(conn, once, "finished")
    store.set_status(conn, once, "in_progress")
    assert task_row(conn, once)["status"] == "in_progress"


def test_delete_task_with_active_run_is_refused(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    run_id = store.run_now(conn, task_id)
    with pytest.raises(store.Invalid):
        store.delete_task(conn, task_id)
    conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_id,))
    with pytest.raises(store.Invalid):
        store.delete_task(conn, task_id)
    conn.execute("UPDATE runs SET status = 'failed' WHERE id = ?", (run_id,))
    store.delete_task(conn, task_id)
    assert task_row(conn, task_id) is None


def test_run_now_twice(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    run_id = store.run_now(conn, task_id)
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert (run["status"], run["trigger"]) == ("queued", "manual")
    with pytest.raises(store.Invalid, match="active run"):
        store.run_now(conn, task_id)
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_comments(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    owner = actors.owner_id(conn)
    store.add_comment(conn, task_id, "  looks good  ", owner)
    row = conn.execute("SELECT * FROM comments").fetchone()
    assert (row["body"], row["actor_id"], row["author"]) == ("looks good", owner, "You")
    for body in ("", "   ", "x" * 2001):
        with pytest.raises(store.Invalid):
            store.add_comment(conn, task_id, body, owner)
    store.add_comment(conn, task_id, "x" * 2000, owner)


def test_a_comment_is_written_by_an_actor_that_exists(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    for bad in (None, 0, 9999):
        with pytest.raises(store.Invalid, match="no author"):
            store.add_comment(conn, task_id, "hi", bad)
    assert conn.execute("SELECT count(*) FROM comments").fetchone()[0] == 0


def test_comments_are_signed_by_persons_agents_and_the_system(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    ann = store.create_person(conn, "Ann")
    agent = agents.default(conn)
    for actor_id in (ann, agent["actor_id"], actors.system_id(conn)):
        store.add_comment(conn, task_id, "hi", actor_id)
    rows = conn.execute("SELECT a.kind, c.author FROM comments c JOIN actors a ON a.id = c.actor_id "
                        "ORDER BY c.id").fetchall()
    assert [tuple(r) for r in rows] == [("human", "Ann"), ("agent", agent["name"]), ("system", "VibeTrack")]
    # the system actor is one row, made by the migration
    assert actors.system_id(conn) == actors.system_id(conn)
    assert conn.execute("SELECT count(*) FROM actors WHERE kind = 'system'").fetchone()[0] == 1
    assert [p["name"] for p in actors.people(conn)] == ["You", "Ann"]


def test_a_deleted_agent_leaves_its_comments_signed(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    agent_id = store.create_agent(conn, "Temp")
    actor_id = conn.execute("SELECT actor_id FROM agents WHERE id = ?", (agent_id,)).fetchone()[0]
    store.add_comment(conn, task_id, "bye", actor_id)
    store.delete_agent(conn, agent_id)
    row = conn.execute("SELECT actor_id, author, body FROM comments").fetchone()
    assert tuple(row) == (None, "Temp", "bye")


# ------------------------------------------- subtasks and dependencies


def test_old_tasks_get_no_parent_default_priority_no_due_and_no_deps(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:-1])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
                "VALUES (1, 'once', 'a', 'p', 'review', 5, 6)")
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    upgraded = db.connect(path)
    row = upgraded.execute("SELECT * FROM tasks").fetchone()
    assert (row["parent_id"], row["priority"], row["due_at"]) == (None, 2, None)
    assert (row["title"], row["status"], row["created_at"], row["updated_at"]) == ("a", "review", 5, 6)
    assert upgraded.execute("SELECT count(*) FROM task_deps").fetchone()[0] == 0
    indexes = {r["name"] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"tasks_by_parent", "task_deps_by_dependency"} <= indexes
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("UPDATE tasks SET priority = 4")
    upgraded.close()


def test_a_subtask_is_created_in_its_parents_project(conn, project, tmp_path):
    parent = store.create_task(conn, project, "Big job", "all of it", priority="P1", due_at="2030-01-31")
    sub = store.create_task(conn, project, "Part one", "a part", parent_id=parent)
    assert task_row(conn, sub)["parent_id"] == parent
    assert [r["id"] for r in store.subtasks(conn, parent)] == [sub]
    row = task_row(conn, parent)
    assert row["priority"] == 1 and store.due_label(row["due_at"]) == "2030-01-31"
    (tmp_path / "other").mkdir()
    other = store.create_project(conn, "Other", "OTH", [str(tmp_path / "other")])
    with pytest.raises(store.Invalid, match="same project") as err:
        store.create_task(conn, other, "Elsewhere", "p", parent_id=parent)
    assert err.value.field == "parent_id"
    recurring = store.create_task(conn, project, "Nightly", "p", schedule="daily 09:00")
    with pytest.raises(store.Invalid, match="recurring"):
        store.create_task(conn, project, "Child", "p", parent_id=recurring)
    with pytest.raises(store.Invalid, match="no parent task"):
        store.create_task(conn, project, "Orphan", "p", parent_id=999)
    # a subtask cannot follow its task to another project
    with pytest.raises(store.Invalid, match="parent's project"):
        store.update_task(conn, sub, project_id=other)
    with pytest.raises(store.Invalid, match="has subtasks"):
        store.update_task(conn, parent, project_id=other)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 3


def test_a_parent_cycle_is_refused(conn, project):
    top = store.create_task(conn, project, "Top", "p")
    mid = store.create_task(conn, project, "Mid", "p", parent_id=top)
    leaf = store.create_task(conn, project, "Leaf", "p", parent_id=mid)
    with pytest.raises(store.Invalid, match="own parent"):
        store.update_task(conn, top, parent_id=top)
    with pytest.raises(store.Invalid, match=f"SITE-{leaf} is a subtask of SITE-{top}.*cycle"):
        store.update_task(conn, top, parent_id=leaf)
    assert task_row(conn, top)["parent_id"] is None
    store.update_task(conn, leaf, parent_id=None)
    store.update_task(conn, top, parent_id=leaf)
    assert task_row(conn, top)["parent_id"] == leaf


def test_deleting_a_parent_keeps_its_subtasks_as_top_level_tasks(conn, project):
    parent = store.create_task(conn, project, "Parent", "p")
    sub = store.create_task(conn, project, "Sub", "p", parent_id=parent)
    store.set_status(conn, parent, "review")
    store.add_dependency(conn, sub, parent)
    store.delete_task(conn, parent)
    assert task_row(conn, sub)["parent_id"] is None
    assert conn.execute("SELECT count(*) FROM task_deps").fetchone()[0] == 0


def test_dependencies_are_added_removed_and_checked(conn, project):
    a, b, c = (store.create_task(conn, project, name, "p") for name in "abc")
    store.add_dependency(conn, b, a)
    store.add_dependency(conn, c, b)
    assert [r["id"] for r in store.dependencies(conn, c)] == [b]
    assert [r["id"] for r in store.dependents(conn, a)] == [b]
    assert store.open_dependencies(conn, c) == [f"SITE-{b}"]
    with pytest.raises(store.Invalid, match=f"cycle of dependencies: SITE-{a} → SITE-{c} → SITE-{b} → SITE-{a}"):
        store.add_dependency(conn, a, c)
    with pytest.raises(store.Invalid, match="itself"):
        store.add_dependency(conn, a, a)
    with pytest.raises(store.Invalid, match="already depends"):
        store.add_dependency(conn, b, a)
    with pytest.raises(store.Invalid, match="no task"):
        store.add_dependency(conn, a, 999)
    recurring = store.create_task(conn, project, "Nightly", "p", schedule="daily 09:00")
    with pytest.raises(store.Invalid, match="one-off"):
        store.add_dependency(conn, a, recurring)
    store.remove_dependency(conn, c, b)
    assert store.dependencies(conn, c) == []
    with pytest.raises(store.NotFound):
        store.remove_dependency(conn, c, b)
    # the database refuses a self-dependency even without the store's check
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO task_deps (task_id, depends_on_id, created_at) VALUES (?, ?, 0)", (a, a))


def test_create_task_with_dependencies_writes_all_or_nothing(conn, project):
    a = store.create_task(conn, project, "a", "p")
    b = store.create_task(conn, project, "b", "p", depends_on=[a, a])
    assert [r["id"] for r in store.dependencies(conn, b)] == [a]
    with pytest.raises(store.Invalid, match="no task"):
        store.create_task(conn, project, "c", "p", depends_on=[a, 999])
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM task_deps").fetchone()[0] == 1


def test_canceled_or_done_dependencies_no_longer_hold_a_task(conn, project):
    a, b, waits = (store.create_task(conn, project, name, "p") for name in ("a", "b", "waits"))
    store.add_dependency(conn, waits, a)
    store.add_dependency(conn, waits, b)
    with pytest.raises(store.Invalid, match=f"SITE-{waits} waits for SITE-{a}, SITE-{b}"):
        store.run_now(conn, waits)
    with pytest.raises(store.Invalid, match="waits for"):
        store.move_task(conn, waits, "todo", "in_progress")
    with pytest.raises(store.Invalid, match="waits for"):
        store.change_status(conn, waits, "in_progress")
    store.set_status(conn, a, "done")
    store.set_status(conn, b, "review")
    assert store.open_dependencies(conn, waits) == [f"SITE-{b}"]
    store.set_status(conn, b, "canceled")
    assert store.open_dependencies(conn, waits) == []
    assert store.run_now(conn, waits)


@pytest.mark.parametrize("value, expected", [
    (None, 2), ("", 2), (0, 0), ("3", 3), ("p1", 1), (" P0 ", 0),
])
def test_priority_values(value, expected):
    assert store.clean_priority(value) == expected


@pytest.mark.parametrize("value", ["P4", "-1", "urgent", 7, True, "1.5"])
def test_bad_priority_is_refused(conn, project, value):
    with pytest.raises(store.Invalid, match="P0") as err:
        store.create_task(conn, project, "t", "p", priority=value)
    assert err.value.field == "priority"


def test_due_dates(conn, project):
    assert store.clean_due("") is None and store.clean_due(None) is None
    assert store.due_label(store.clean_due("2030-05-01")) == "2030-05-01"
    assert store.due_label(store.clean_due("2030-05-01T18:30")) == "2030-05-01 18:30"
    for bad in ("tomorrow", "2030-13-01", "01.05.2030"):
        with pytest.raises(store.Invalid, match="ISO date") as err:
            store.create_task(conn, project, "t", "p", due_at=bad)
        assert err.value.field == "due_at"


def test_task_refs(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    assert store.task_id_by_ref(conn, f"site-{task_id}") == task_id
    assert store.task_ids_by_refs(conn, f"SITE-{task_id}, {task_id}") == [task_id]
    with pytest.raises(store.Invalid, match="bad task id"):
        store.task_id_by_ref(conn, "SITE-1; DROP TABLE tasks")
    with pytest.raises(store.Invalid, match="belongs to project SITE"):
        store.task_id_by_ref(conn, f"LAND-{task_id}")


# ------------------------------------------------------- numbers per project


def make_project(conn, tmp_path, name, key):
    folder = tmp_path / key.lower()
    folder.mkdir(exist_ok=True)
    return store.create_project(conn, name, key, [str(folder)])


def number_of(conn, task_id):
    return conn.execute("SELECT number FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]


def test_every_project_counts_its_tasks_from_one(conn, project, tmp_path):
    for _ in range(3):
        store.create_task(conn, project, "t", "p")
    land = make_project(conn, tmp_path, "Landing", "LAND")
    first = store.create_task(conn, land, "t", "p")
    recurring = store.create_task(conn, land, "r", "p", schedule="daily 09:00")
    assert (number_of(conn, first), number_of(conn, recurring)) == (1, 2)
    assert store.ref_of(conn, first) == "LAND-1" and store.ref_of(conn, recurring) == "LAND-2"
    # the global id keeps counting across projects
    assert first == 4
    assert store.ref_of(conn, 3) == "SITE-3"
    assert conn.execute("SELECT next_number FROM projects WHERE key = 'LAND'").fetchone()[0] == 3


def test_a_number_is_never_reused_after_a_delete(conn, project):
    one = store.create_task(conn, project, "t", "p")
    two = store.create_task(conn, project, "t", "p")
    store.delete_task(conn, two)
    assert number_of(conn, store.create_task(conn, project, "t", "p")) == 3
    assert number_of(conn, one) == 1


def test_a_failed_create_does_not_use_a_number(conn, project):
    with pytest.raises(store.Invalid):
        store.create_task(conn, project, "t", "p", priority="P9")
    with pytest.raises(store.Invalid):
        store.create_task(conn, project, "t", "p", parent_id=999)
    assert number_of(conn, store.create_task(conn, project, "t", "p")) == 1


def test_a_task_inserted_without_a_number_is_numbered_by_the_database(conn, project):
    store.create_task(conn, project, "t", "p")
    cursor = conn.execute(
        "INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
        "VALUES (?, 'once', 't', 'p', 0, 0)", (project,))
    assert number_of(conn, cursor.lastrowid) == 2
    assert number_of(conn, store.create_task(conn, project, "t", "p")) == 3


def test_a_number_is_unique_inside_a_project(conn, project, tmp_path):
    store.create_task(conn, project, "t", "p")
    other = make_project(conn, tmp_path, "Landing", "LAND")
    other_task = store.create_task(conn, other, "t", "p")
    assert number_of(conn, other_task) == 1  # the same number in another project is fine
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at, number) "
                     "VALUES (?, 'once', 't', 'p', 0, 0, 1)", (project,))


def test_parallel_creation_never_gives_one_number_twice(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    setup = db.connect()
    folder = tmp_path / "repo"
    folder.mkdir()
    project_id = store.create_project(setup, "Site", "SITE", [str(folder)])
    errors = []

    def work():
        connection = db.connect()
        try:
            for _ in range(15):
                store.create_task(connection, project_id, "t", "p")
        except Exception as exc:  # noqa: BLE001 - the test reports any failure
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    numbers = sorted(r[0] for r in setup.execute("SELECT number FROM tasks"))
    assert numbers == list(range(1, 91))
    assert setup.execute("SELECT next_number FROM projects").fetchone()[0] == 91
    setup.close()


def test_the_migration_keeps_every_old_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    every = db.MIGRATIONS
    # the database as it was just before task numbers came (later migrations may follow it)
    numbering = next(i for i, step in enumerate(every) if "ADD COLUMN number" in str(step))
    monkeypatch.setattr(db, "MIGRATIONS", every[:numbering])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0), "
                "(2, 'NEW', 'New', 0), (3, 'EMPTY', 'Empty', 0)")
    for project_id in (1, 2, 1, 2, 2):
        old.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                    "VALUES (?, 'once', 't', 'p', 0, 0)", (project_id,))
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    upgraded = db.connect(path)
    # number = the old id, so LAND-<id> is still the same task
    assert [tuple(r) for r in upgraded.execute("SELECT id, number FROM tasks ORDER BY id")] == [
        (1, 1), (2, 2), (3, 3), (4, 4), (5, 5)]
    assert [tuple(r) for r in upgraded.execute("SELECT key, next_number FROM projects ORDER BY id")] == [
        ("OLD", 4), ("NEW", 6), ("EMPTY", 1)]
    assert store.resolve_ref(upgraded, "NEW-5") == (5, "NEW-5")
    assert store.resolve_ref(upgraded, "5") == (5, "NEW-5")
    # the counters carry on after the old numbers; a project that had no task starts at 1
    assert store.ref_of(upgraded, store.create_task(upgraded, 2, "t", "p")) == "NEW-6"
    assert store.ref_of(upgraded, store.create_task(upgraded, 3, "t", "p")) == "EMPTY-1"
    names = {r["name"] for r in upgraded.execute("SELECT name FROM sqlite_master")}
    assert {"tasks_by_number", "task_aliases", "tasks_number"} <= names
    upgraded.close()


def test_a_ref_finds_the_number_first_and_the_old_id_after_it(conn, tmp_path):
    first = make_project(conn, tmp_path, "First", "FIRST")
    second = make_project(conn, tmp_path, "Second", "SECOND")
    a = store.create_task(conn, first, "a", "p")          # id 1, FIRST-1
    b = store.create_task(conn, second, "b", "p")         # id 2, SECOND-1
    c = store.create_task(conn, second, "c", "p")         # id 3, SECOND-2
    d = store.create_task(conn, second, "d", "p")         # id 4, SECOND-3
    assert store.resolve_ref(conn, "SECOND-1") == (b, "SECOND-1")
    assert store.resolve_ref(conn, "second-3") == (d, "SECOND-3")
    # an old reference: the global id inside the project that holds it
    conn.execute("UPDATE tasks SET number = 40 WHERE id = ?", (d,))
    assert store.resolve_ref(conn, "SECOND-4") == (d, "SECOND-40")
    # both mean something: the number wins over the old id
    conn.execute("UPDATE tasks SET number = 4 WHERE id = ?", (c,))
    assert store.resolve_ref(conn, "SECOND-4") == (c, "SECOND-4")
    assert store.resolve_ref(conn, "SECOND-40") == (d, "SECOND-40")
    # a bare number is the global id without a project, the project's number with one
    assert store.resolve_ref(conn, "4") == (d, "SECOND-40")
    assert store.resolve_ref(conn, "4", second) == (c, "SECOND-4")
    assert store.resolve_ref(conn, "1", first) == (a, "FIRST-1")
    assert store.resolve_ref(conn, "3", first) == (c, "SECOND-4")  # not a task of FIRST: the global id
    assert store.task_id_by_ref(conn, "2", "depends_on", second) == b  # no number 2 in SECOND any more: the global id


def test_a_ref_with_the_wrong_project_says_where_the_task_is(conn, tmp_path):
    first = make_project(conn, tmp_path, "First", "FIRST")
    make_project(conn, tmp_path, "Second", "SECOND")
    store.create_task(conn, first, "a", "p")
    store.create_task(conn, first, "b", "p")
    with pytest.raises(store.Invalid, match=r"task id 2 belongs to project FIRST \(FIRST-2\), not SECOND"):
        store.resolve_ref(conn, "SECOND-2")
    with pytest.raises(store.NotFound, match="no task FIRST-9"):
        store.resolve_ref(conn, "FIRST-9")
    with pytest.raises(store.NotFound, match="no project 'GHOST'.*FIRST, SECOND"):
        store.resolve_ref(conn, "GHOST-77")
    with pytest.raises(store.NotFound, match="no task 77"):
        store.resolve_ref(conn, "77")
    with pytest.raises(store.Invalid, match="bad task id") as err:
        store.task_id_by_ref(conn, "FIRST-x", "parent_id")
    assert err.value.field == "parent_id"


def test_a_moved_task_is_numbered_in_its_new_project_and_the_old_ref_still_works(conn, tmp_path):
    first = make_project(conn, tmp_path, "First", "FIRST")
    second = make_project(conn, tmp_path, "Second", "SECOND")
    store.create_task(conn, first, "stays", "p")
    moved = store.create_task(conn, first, "moves", "p")           # FIRST-2
    store.create_task(conn, second, "there", "p")                  # SECOND-1
    store.update_task(conn, moved, project_id=second)
    assert store.ref_of(conn, moved) == "SECOND-2"
    assert store.resolve_ref(conn, "SECOND-2") == (moved, "SECOND-2")
    assert store.resolve_ref(conn, "FIRST-2") == (moved, "SECOND-2")  # the old ref
    assert store.resolve_ref(conn, "2", first) == (moved, "SECOND-2")
    # the number it left is not handed out again
    assert store.ref_of(conn, store.create_task(conn, first, "next", "p")) == "FIRST-3"
    # editing without moving changes nothing
    store.update_task(conn, moved, title="renamed")
    assert store.ref_of(conn, moved) == "SECOND-2"
    # deleting the task removes its alias
    store.delete_task(conn, moved)
    assert conn.execute("SELECT count(*) FROM task_aliases").fetchone()[0] == 0


def test_renaming_a_project_keeps_its_refs(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    store.update_project(conn, project, "Site renamed")
    assert store.ref_of(conn, task_id) == "SITE-1"


# ------------------------------------------------------- actors and people


def actor_of(conn, agent_id):
    return conn.execute("SELECT actor_id FROM agents WHERE id = ?", (agent_id,)).fetchone()[0]


def actors_migration() -> int:
    """The index of the migration that made `actors`."""
    return next(i for i, m in enumerate(db.MIGRATIONS) if "CREATE TABLE actors" in m)


def test_an_old_database_gets_an_actor_per_agent_an_owner_and_assignees(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    index = actors_migration()
    every = db.MIGRATIONS[:index + 1]  # up to the migration that made the actors (later ones come after)
    monkeypatch.setattr(db, "MIGRATIONS", every[:index])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.execute("INSERT INTO agents (id, name, created_at, updated_at) VALUES (5, 'Backend', 3, 4)")
    old.execute("INSERT INTO agents (id, name, created_at, updated_at) VALUES (7, 'Front', 3, 4)")
    for title, agent_id in (("a", 5), ("b", None), ("c", 7), ("d", 1)):
        old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at, agent_id) "
                    "VALUES (1, 'once', ?, 'p', 'todo', 5, 6, ?)", (title, agent_id))
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    upgraded = db.connect(path)
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(every)
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    # every agent is an actor of kind 'agent' with its name
    rows = upgraded.execute("SELECT a.id, a.name, ac.kind, ac.name FROM agents a "
                            "JOIN actors ac ON ac.id = a.actor_id ORDER BY a.id").fetchall()
    assert [tuple(r) for r in rows] == [(1, "Claude", "agent", "Claude"), (5, "Backend", "agent", "Backend"),
                                        (7, "Front", "agent", "Front")]
    # one owner: a person called You
    owner = actors.owner(upgraded)
    assert (owner["kind"], owner["name"], owner["contact"]) == ("human", "You", None)
    assert db.get_meta(upgraded, "owner_actor_id") == str(owner["id"])
    # tasks with an agent are assigned to its actor; the rest stay NULL and follow the project
    tasks = {r["title"]: r for r in upgraded.execute("SELECT * FROM tasks")}
    assert tasks["a"]["assignee_id"] == actor_of(upgraded, 5)
    assert tasks["c"]["assignee_id"] == actor_of(upgraded, 7)
    assert tasks["d"]["assignee_id"] == actor_of(upgraded, 1)
    assert tasks["b"]["assignee_id"] is None and tasks["b"]["agent_id"] is None
    assert (tasks["a"]["agent_id"], tasks["a"]["updated_at"]) == (5, 6)  # nothing else changed
    # a kind outside agent/human is refused; agents keep one actor each
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('robot', 'x', 1, 1)")
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("UPDATE agents SET actor_id = ? WHERE id = 7", (actor_of(upgraded, 5),))
    # connecting again changes nothing: the migration ran once
    count = upgraded.execute("SELECT count(*) FROM actors").fetchone()[0]
    upgraded.close()
    again = db.connect(path)
    assert again.execute("SELECT count(*) FROM actors").fetchone()[0] == count == 4
    again.close()


def test_a_migration_that_breaks_a_reference_is_rolled_back(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    index = actors_migration()
    every = db.MIGRATIONS[:index + 1]  # up to the migration that made the actors (later ones come after)
    monkeypatch.setattr(db, "MIGRATIONS", every[:index])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.close()
    # a plain (not Rebuild) migration run on a connection that does not enforce
    # foreign keys, leaving a dangling reference: the check after it catches it
    bad = every[index] + "; UPDATE tasks SET assignee_id = 999"
    monkeypatch.setattr(db, "MIGRATIONS", every[:index] + [bad])
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                "VALUES (1, 'once', 't', 'p', 1, 1)")
    with pytest.raises(sqlite3.IntegrityError, match="broke 1 references"):
        db.migrate(raw)
    raw.close()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == index
    assert check.execute("SELECT count(*) FROM sqlite_master WHERE name = 'actors'").fetchone()[0] == 0
    check.close()


def old_comments_db(tmp_path, monkeypatch, comments):
    """A database from before comments had authors: agents Backend (5) and
    Front (7), project OLD without an agent and TWO with Front, a task with
    Backend (1), one without an agent in OLD (2), one without an agent in TWO
    (3), and `comments` as (task_id, author) rows; returns the upgraded connection."""
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:actors_migration()])  # before the actors existed
    old = db.connect(path)
    old.execute("INSERT INTO agents (id, name, created_at, updated_at) VALUES (5, 'Backend', 3, 4)")
    old.execute("INSERT INTO agents (id, name, created_at, updated_at) VALUES (7, 'Front', 3, 4)")
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.execute("INSERT INTO projects (id, key, name, created_at, agent_id) VALUES (2, 'TWO', 'Two', 0, 7)")
    for project_id, agent_id in ((1, 5), (1, None), (2, None)):
        old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at, agent_id) "
                    "VALUES (?, 'once', 't', 'p', 'todo', 5, 6, ?)", (project_id, agent_id))
    for at, (task_id, author) in enumerate(comments, 10):
        old.execute("INSERT INTO comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author, f"by {author}", at))
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    return db.connect(path)


def test_v24_preserves_existing_comment_actor(tmp_path, monkeypatch):
    path = tmp_path / "partial.db"
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:23])
        conn = db.connect(path)
        conn.execute("ALTER TABLE comments ADD COLUMN actor_id INTEGER REFERENCES actors(id) ON DELETE SET NULL")
        conn.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 0)")
        conn.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                     "VALUES (1, 'once', 'test', 'test', 0, 0)")
        owner = actors.owner(conn)["id"]
        conn.execute("INSERT INTO comments (task_id, author, body, created_at, actor_id) "
                     "VALUES (1, 'claude', 'already attributed', 0, ?), (1, 'scheduler', 'pending', 0, NULL)", (owner,))
        conn.close()
    conn = db.connect(path)
    rows = conn.execute("SELECT actor_id FROM comments ORDER BY id").fetchall()
    assert rows[0][0] == owner
    assert rows[1][0] == int(db.get_meta(conn, "system_actor_id"))
    assert not db.foreign_key_problems(conn)
    conn.close()


def test_old_comments_get_an_actor_by_what_they_were_signed_with(tmp_path, monkeypatch):
    upgraded = old_comments_db(tmp_path, monkeypatch, [
        (1, "you"), (1, "claude"), (2, "claude"), (3, "claude"),   # owner; task agent; default; project agent
        (1, "vibetrack"), (1, "scheduler"), (1, ""),               # the system
        (1, "Ann"), (2, "ann"), (2, "Bob"), (1, "You"),            # unknown names stay as people
    ])
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    rows = upgraded.execute("SELECT c.author, c.body, a.id, a.kind, a.name FROM comments c "
                            "JOIN actors a ON a.id = c.actor_id ORDER BY c.id").fetchall()
    assert len(rows) == 11  # every comment has an author, none was lost
    assert upgraded.execute("SELECT count(*) FROM comments WHERE actor_id IS NULL").fetchone()[0] == 0
    by = {(r["author"], r["body"]): r for r in rows}
    owner = actors.owner(upgraded)
    assert by[("you", "by you")]["id"] == owner["id"] == by[("You", "by You")]["id"]
    # 'claude' is the agent of the task, else of its project, else the default agent
    claude = [r for r in rows if r["author"] == "claude"]
    assert [(r["kind"], r["name"]) for r in claude] == [("agent", "Backend"), ("agent", "Claude"), ("agent", "Front")]
    # VibeTrack's own notes (and an empty signature) go to the system actor
    system = {r["id"] for r in rows if r["author"] in ("vibetrack", "scheduler", "")}
    assert len(system) == 1 and by[("vibetrack", "by vibetrack")]["kind"] == "system"
    assert db.get_meta(upgraded, "system_actor_id") == str(system.pop()) == str(actors.system_id(upgraded))
    # an unknown signature is not lost: a person with that name (names that differ only in case share one)
    ann, bob = by[("Ann", "by Ann")], by[("Bob", "by Bob")]
    assert (ann["kind"], ann["name"], bob["kind"], bob["name"]) == ("human", "Ann", "human", "Bob")
    assert by[("ann", "by ann")]["id"] == ann["id"] != bob["id"]
    assert [p["name"] for p in actors.people(upgraded)] == ["You", "Ann", "Bob"]
    # the old signature stays on every comment
    assert [r["author"] for r in rows] == ["you", "claude", "claude", "claude", "vibetrack", "scheduler", "",
                                           "Ann", "ann", "Bob", "You"]
    upgraded.close()


def test_the_comments_migration_keeps_actors_agents_and_tasks_intact(tmp_path, monkeypatch):
    upgraded = old_comments_db(tmp_path, monkeypatch, [(1, "you")])
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    # agents still point at their own actor, tasks at theirs; the kind check knows the system
    assert [tuple(r) for r in upgraded.execute(
        "SELECT a.name, ac.kind FROM agents a JOIN actors ac ON ac.id = a.actor_id ORDER BY a.id")] == [
        ("Claude", "agent"), ("Backend", "agent"), ("Front", "agent")]
    assert upgraded.execute("SELECT assignee_id FROM tasks WHERE id = 1").fetchone()[0] == actor_of(upgraded, 5)
    assert upgraded.execute("SELECT count(*) FROM actors WHERE kind = 'system'").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("INSERT INTO actors (kind, name, created_at, updated_at) VALUES ('robot', 'x', 1, 1)")
    # removing a comment's author keeps the comment and its signature
    owner = actors.owner(upgraded)["id"]
    upgraded.execute("UPDATE meta SET value = '0' WHERE key = 'owner_actor_id'")
    upgraded.execute("DELETE FROM users WHERE actor_id = ?", (owner,))  # a user's person cannot be deleted
    upgraded.execute("DELETE FROM actors WHERE id = ?", (owner,))
    assert tuple(upgraded.execute("SELECT actor_id, author FROM comments").fetchone()) == (None, "you")
    upgraded.close()


def test_assigning_a_person_or_an_agent_keeps_agent_id_in_step(conn, project):
    backend = store.create_agent(conn, "Backend")
    backend_actor = actor_of(conn, backend)
    assert actors.get(conn, backend_actor)["kind"] == "agent"
    ann = store.create_person(conn, " Ann ", "ann@example.com")
    task_id = store.create_task(conn, project, "t", "p", assignee_id=ann)
    row = task_row(conn, task_id)
    assert (row["assignee_id"], row["agent_id"]) == (ann, None)
    assert agents.for_task(conn, row) is None  # no agent runs a person's task
    # to an agent: agent_id follows the assignee
    store.set_task_assignee(conn, task_id, backend_actor)
    row = task_row(conn, task_id)
    assert (row["assignee_id"], row["agent_id"]) == (backend_actor, backend)
    assert agents.for_task(conn, row)["id"] == backend
    # back to the person: agent_id goes back to NULL
    store.update_task(conn, task_id, assignee_id=str(ann))
    assert (task_row(conn, task_id)["assignee_id"], task_row(conn, task_id)["agent_id"]) == (ann, None)
    # the project's agent (here the default) is stored as NULL in both: the task follows the project
    claude_actor = conn.execute("SELECT actor_id FROM agents WHERE is_default = 1").fetchone()[0]
    store.set_task_assignee(conn, task_id, claude_actor)
    assert (task_row(conn, task_id)["assignee_id"], task_row(conn, task_id)["agent_id"]) == (None, None)
    # the older agent_id path sets the assignee too
    store.set_task_agent(conn, task_id, backend)
    assert (task_row(conn, task_id)["assignee_id"], task_row(conn, task_id)["agent_id"]) == (backend_actor, backend)
    other = store.create_task(conn, project, "u", "p", agent_id=backend)
    assert task_row(conn, other)["assignee_id"] == backend_actor
    # an empty assignee: follow the project again
    store.update_task(conn, other, assignee_id="")
    assert (task_row(conn, other)["assignee_id"], task_row(conn, other)["agent_id"]) == (None, None)


def test_bad_assignments_are_refused(conn, project):
    ann = store.create_person(conn, "Ann")
    task_id = store.create_task(conn, project, "t", "p")
    for value, message in (("x", "bad assignee"), ("999", "does not exist")):
        with pytest.raises(store.Invalid, match=message) as err:
            store.set_task_assignee(conn, task_id, value)
        assert err.value.field == "assignee_id"
    nightly = store.create_task(conn, project, "Nightly", "p", schedule="daily 09:00")
    with pytest.raises(store.Invalid, match="recurring task is run by an agent"):
        store.set_task_assignee(conn, nightly, ann)
    with pytest.raises(store.Invalid, match="recurring task is run by an agent"):
        store.create_task(conn, project, "Weekly", "p", schedule="daily 10:00", assignee_id=ann)
    # not while an agent runs it
    store.run_now(conn, task_id)
    with pytest.raises(store.Invalid, match="An agent is running this task"):
        store.set_task_assignee(conn, task_id, ann)
    assert task_row(conn, task_id)["assignee_id"] is None
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2


def test_a_persons_task_moves_by_hand_and_takes_notes_not_runs(conn, project):
    ann = store.create_person(conn, "Ann")
    task_id = store.create_task(conn, project, "t", "p", assignee_id=ann, status="backlog")
    with pytest.raises(store.Invalid, match="Move it through the statuses by hand") as err:
        store.require_agent(conn, store.get_task(conn, task_id))
    assert err.value.field == "assignee_id"
    assert store.change_status(conn, task_id, "in_progress") is None
    assert task_row(conn, task_id)["status"] == "in_progress"
    with pytest.raises(store.Invalid, match="no agent to send it to"):
        store.send_to_agent(conn, task_id, "please continue")
    store.set_status(conn, task_id, "done")
    assert store.reopen(conn, task_id, "one more thing") is None
    assert task_row(conn, task_id)["status"] == "in_progress"
    assert conn.execute("SELECT body FROM comments WHERE task_id = ?", (task_id,)).fetchone()[0] == "one more thing"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_people_and_agents_have_unique_names_and_agents_keep_their_actor(conn, project):
    ann = store.create_person(conn, "Ann", "  @ann  ")
    assert (actors.get(conn, ann)["name"], actors.get(conn, ann)["contact"]) == ("Ann", "@ann")
    for name, message in (("", "name is empty"), ("x" * 61, "longer than 60"), ("a\nb", "single line"),
                          ("ann", "a person named"), ("claude", "an agent named")):
        with pytest.raises(store.Invalid, match=message):
            store.create_person(conn, name)
    with pytest.raises(store.Invalid, match="a person named"):
        store.create_agent(conn, "ANN")
    store.update_person(conn, ann, "Anna", "")
    assert (actors.get(conn, ann)["name"], actors.get(conn, ann)["contact"]) == ("Anna", None)
    with pytest.raises(store.NotFound):
        store.update_person(conn, actor_of(conn, 1), "Robot")  # an agent's actor is not a person
    # the owner comes first among people
    assert [p["name"] for p in actors.people(conn)] == ["You", "Anna"]
    # an agent's actor follows its name and goes with it
    backend = store.create_agent(conn, "Backend")
    store.update_agent(conn, backend, name="Server")
    assert actors.get(conn, actor_of(conn, backend))["name"] == "Server"
    task_id = store.create_task(conn, project, "t", "p", agent_id=backend)
    actor_id = actor_of(conn, backend)
    store.delete_agent(conn, backend)
    assert actors.get(conn, actor_id) is None
    assert (task_row(conn, task_id)["assignee_id"], task_row(conn, task_id)["agent_id"]) == (None, None)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# ------------------------------------------------------- users and sessions


def users_migration() -> int:
    return next(i for i, m in enumerate(db.MIGRATIONS) if "CREATE TABLE IF NOT EXISTS users" in m)


def owners(conn) -> list:
    return conn.execute("SELECT * FROM users WHERE role = 'owner'").fetchall()


def test_a_fresh_database_has_exactly_one_owner_linked_to_the_owner_actor(conn):
    (owner,) = owners(conn)
    assert owner["actor_id"] == actors.owner(conn)["id"] == int(db.get_meta(conn, "owner_actor_id"))
    assert (owner["name"], owner["email"], owner["disabled_at"]) == ("You", None, None)
    assert owner["uid"] and conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_an_old_database_gets_one_owner_and_keeps_its_comments(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    every = db.MIGRATIONS
    monkeypatch.setattr(db, "MIGRATIONS", every[:users_migration()])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                "VALUES (1, 'once', 't', 'p', 1, 1)")
    # the owner is not the first person: `meta` says who is
    ann = store.create_person(old, "Ann")
    me = store.create_person(old, "Me")
    old.execute("UPDATE meta SET value = ? WHERE key = 'owner_actor_id'", (str(me),))
    old.execute("INSERT INTO comments (task_id, author, body, created_at, actor_id) VALUES (1, 'Me', 'mine', 7, ?)", (me,))
    assert old.execute("SELECT count(*) FROM sqlite_master WHERE name = 'users'").fetchone()[0] == 0
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    upgraded = db.connect(path)
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(every)
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    (owner,) = owners(upgraded)
    assert upgraded.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert (owner["actor_id"], owner["name"]) == (me, "Me") and ann != me
    assert [tuple(r) for r in upgraded.execute("SELECT author, actor_id, created_at FROM comments")] == [("Me", me, 7)]
    # connecting again adds no second owner
    upgraded.close()
    again = db.connect(path)
    assert len(owners(again)) == 1
    again.close()


def users_schema(conn) -> list:
    return [tuple(r) for r in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE tbl_name IN ('users', 'sessions') ORDER BY type, name")]


def test_the_users_migration_is_idempotent_over_an_existing_schema(tmp_path, monkeypatch):
    """The live database got these tables before the migration was merged: the
    migration must adopt them (and the owner in them), not fail or duplicate."""
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    index = users_migration()
    script = db.MIGRATIONS[index]
    every = db.MIGRATIONS
    # 1. run twice in a row on a finished database: nothing changes
    done = db.connect(tmp_path / "done.db")
    before = (users_schema(done), [tuple(r) for r in done.execute("SELECT * FROM users")])
    for statement in db.split_statements(script):
        done.execute(statement)
    assert (users_schema(done), [tuple(r) for r in done.execute("SELECT * FROM users")]) == before
    done.close()
    # 2. the schema (and the owner) there, the migration not recorded: it is applied over them
    for variant in ("with_owner", "without_owner", "no_indexes"):
        path = tmp_path / f"{variant}.db"
        monkeypatch.setattr(db, "MIGRATIONS", every[:index])
        old = db.connect(path)
        for statement in db.split_statements(script):
            old.execute(statement)
        # `executed` made the owner too: take it away or leave it, as the variant says
        owner = old.execute("SELECT * FROM users").fetchone()
        assert owner is not None
        if variant == "without_owner":
            old.execute("DELETE FROM users")
        if variant == "no_indexes":
            old.execute("DROP INDEX sessions_by_user")
            old.execute("DROP INDEX sessions_by_expiry")
        old.execute("INSERT INTO sessions (user_id, token_hash, created_at, last_seen_at, expires_at) "
                    "SELECT id, 'kept', 1, 1, 2 FROM users LIMIT 1") if variant != "without_owner" else None
        old.close()
        monkeypatch.setattr(db, "MIGRATIONS", every)
        upgraded = db.connect(path)
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(every), variant
        (only,) = owners(upgraded)
        assert only["actor_id"] == actors.owner(upgraded)["id"], variant
        assert upgraded.execute("SELECT count(*) FROM users").fetchone()[0] == 1, variant
        names = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"sessions_by_user", "sessions_by_expiry"} <= names, variant
        if variant == "with_owner":
            assert only["id"] == owner["id"] and only["uid"] == owner["uid"]  # the existing owner is kept
        if variant == "no_indexes":
            assert upgraded.execute("SELECT token_hash FROM sessions").fetchone()[0] == "kept"
        upgraded.close()


def test_users_and_sessions_constraints(conn):
    (owner,) = owners(conn)
    ann = store.create_person(conn, "Ann")
    with pytest.raises(sqlite3.IntegrityError):  # a role outside the four
        conn.execute("INSERT INTO users (actor_id, name, role, created_at) VALUES (?, 'Ann', 'admin', 1)", (ann,))
    with pytest.raises(sqlite3.IntegrityError):  # one user per actor
        conn.execute("INSERT INTO users (actor_id, name, role, created_at) VALUES (?, 'Me', 'member', 1)",
                     (owner["actor_id"],))
    with pytest.raises(sqlite3.IntegrityError):  # a user needs an actor
        conn.execute("INSERT INTO users (actor_id, name, role, created_at) VALUES (999, 'X', 'member', 1)")
    sql = ("INSERT INTO sessions (user_id, token_hash, created_at, last_seen_at, expires_at) "
           "VALUES (?, 'h', 1, 1, 2)")
    conn.execute(sql, (owner["id"],))
    with pytest.raises(sqlite3.IntegrityError):  # a token hash is unique
        conn.execute(sql, (owner["id"],))
    with pytest.raises(sqlite3.IntegrityError):  # a session needs a user
        conn.execute(sql.replace("'h'", "'g'"), (999,))


def test_renaming_the_owner_person_renames_the_user_and_comments_keep_their_actor(conn, project):
    (owner,) = owners(conn)
    store.update_person(conn, owner["actor_id"], "Philipp")
    assert owners(conn)[0]["name"] == "Philipp"
    task = store.create_task(conn, project, "t", "p")
    comment = store.add_comment(conn, task, "hello", owner["actor_id"])
    assert conn.execute("SELECT actor_id FROM comments WHERE id = ?", (comment,)).fetchone()[0] == owner["actor_id"]


def test_an_old_database_gets_reviews_without_changing_a_row(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    every = db.MIGRATIONS
    reviews_at = next(i for i, m in enumerate(every) if "CREATE TABLE reviews" in m)
    monkeypatch.setattr(db, "MIGRATIONS", every[:reviews_at])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
                "VALUES (1, 'once', 'a', 'p', 'review', 5, 6)")
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
                "VALUES (1, 'once', 'b', 'p', 'done', 5, 6)")
    old.execute("INSERT INTO runs (task_id, trigger, status, queued_at, summary, session_id, purpose, limit_until, "
                "repo_keys, cancel_requested) VALUES (1, 'manual', 'limited', 7, 'did it', 's1', 'merge_checks', 99, "
                "'{}', 1)")
    old.execute("INSERT INTO comments (task_id, run_id, author, body, created_at) VALUES (1, 1, 'you', 'hi', 8)")
    runs_before = [tuple(r) for r in old.execute("SELECT * FROM runs")]
    tasks_before = [tuple(r) for r in old.execute("SELECT * FROM tasks")]
    old.close()

    monkeypatch.setattr(db, "MIGRATIONS", every[:reviews_at + 1])
    upgraded = db.connect(path)
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == reviews_at + 1
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    # every run and task is kept as it was; the new columns are NULL (the owner reviews by default)
    assert [tuple(r) for r in upgraded.execute("SELECT * FROM runs")] == runs_before
    assert [tuple(r)[:-1] for r in upgraded.execute("SELECT * FROM tasks")] == tasks_before
    assert upgraded.execute("SELECT count(*) FROM tasks WHERE reviewer_id IS NOT NULL").fetchone()[0] == 0
    assert upgraded.execute("SELECT reviewer_id FROM projects").fetchone()[0] is None
    # closings from Review that happened before are not turned into verdicts
    assert upgraded.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0
    # the review trigger exists, the indexes are back, and runs still reference tasks with a cascade
    upgraded.execute("INSERT INTO runs (task_id, trigger, queued_at) VALUES (2, 'review', 9)")
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("INSERT INTO runs (task_id, trigger, queued_at) VALUES (1, 'bogus', 9)")
    indexes = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'runs'")}
    assert {"runs_one_active", "runs_by_task", "runs_by_queued", "runs_by_finished"} <= indexes
    # reviews: the verdict is checked, a deleted task takes its reviews, a deleted run or actor leaves them
    upgraded.execute("INSERT INTO reviews (task_id, verdict, created_at) VALUES (2, 'approve', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.execute("INSERT INTO reviews (task_id, verdict, created_at) VALUES (2, 'maybe', 1)")
    upgraded.execute("INSERT INTO reviews (task_id, run_id, verdict, created_at) VALUES (2, 1, 'request_changes', 2)")
    upgraded.execute("DELETE FROM runs WHERE id = 1")
    assert upgraded.execute("SELECT run_id FROM reviews WHERE verdict = 'request_changes'").fetchone()[0] is None
    upgraded.execute("DELETE FROM tasks WHERE id = 2")
    assert upgraded.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0
    upgraded.close()
    # connecting again changes nothing
    assert db.connect(path).execute("PRAGMA user_version").fetchone()[0] == reviews_at + 1


# ----------------------------------------------------------- Blocked status

# the migration that added Blocked; the ones before it are the old database
BLOCKED = next(i for i, m in enumerate(db.MIGRATIONS) if "blocked_reason" in m)


def old_database_with_runs(tmp_path, monkeypatch):
    """A database from before Blocked, with one-off tasks whose last run ended
    in every way that matters. Returns (path, {name: task id})."""
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:BLOCKED])
    old = db.connect(path)
    old.execute("INSERT INTO projects (id, key, name, created_at) VALUES (1, 'OLD', 'Old', 0)")
    ids = {}

    def task(name, status="review", updated=1000):
        ids[name] = old.execute(
            "INSERT INTO tasks (project_id, kind, title, prompt, status, created_at, updated_at) "
            "VALUES (1, 'once', ?, 'p', ?, 1, ?)", (name, status, updated)).lastrowid
        return ids[name]

    def run(task_id, status="ok", outcome=None, summary=None, finished=1000):
        return old.execute(
            "INSERT INTO runs (task_id, trigger, status, outcome, summary, queued_at, finished_at) "
            "VALUES (?, 'manual', ?, ?, ?, 1, ?)", (task_id, status, outcome, summary, finished)).lastrowid

    run(task("stuck"), outcome="blocked", summary="Need the API key for the staging server.")
    run(task("stuck-no-text"), outcome="blocked")
    run(task("answered"), outcome="blocked", summary="No access.")
    old.execute("INSERT INTO comments (task_id, author, body, created_at) VALUES (?, 'you', 'here', 1500)",
                (ids["answered"],))
    run(task("done-run"), outcome="done", summary="Fixed.")
    run(task("touched", updated=2000), outcome="blocked", summary="No access.")  # someone moved it later
    run(task("retried"), outcome="blocked", summary="old", finished=900)
    run(ids["retried"], outcome="done", summary="Fixed it.", finished=1000)
    run(task("failed-run"), status="failed")
    run(task("working", status="in_progress"), outcome="blocked", summary="No access.")
    run(task("closed", status="done"), outcome="blocked", summary="No access.")
    task("handed-in")  # a session handed it in through MCP: no run at all
    old.execute("INSERT INTO tasks (project_id, kind, title, prompt, schedule, status, created_at, updated_at) "
                "VALUES (1, 'recurring', 'r', 'p', 'daily 09:00', 'todo', 1, 1000)")
    old.close()
    return path, ids


def test_blocked_runs_waiting_in_review_move_to_blocked_and_nothing_else_changes(tmp_path, monkeypatch):
    every = db.MIGRATIONS[:BLOCKED + 1]  # up to the Blocked migration (later ones come after)
    path, ids = old_database_with_runs(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "MIGRATIONS", every)
    before = sqlite3.connect(path)
    before.row_factory = sqlite3.Row
    old_rows = {r["id"]: dict(r) for r in before.execute("SELECT * FROM tasks")}
    before.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(every)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM tasks")}
    moved = {name for name, task_id in ids.items() if rows[task_id]["status"] == "blocked"}
    assert moved == {"stuck", "stuck-no-text"}
    # the reason is the agent's own summary; the timestamps are not touched
    assert rows[ids["stuck"]]["blocked_reason"] == "Need the API key for the staging server."
    assert rows[ids["stuck-no-text"]]["blocked_reason"] is None
    assert rows[ids["stuck"]]["updated_at"] == 1000
    # every other task is exactly as it was (the new column is NULL)
    for name, task_id in ids.items():
        if name in moved:
            continue
        assert {**dict(rows[task_id]), "blocked_reason": None} == {**old_rows[task_id], "blocked_reason": None}
        assert rows[task_id]["blocked_reason"] is None
    assert rows[ids["answered"]]["status"] == "review" and rows[ids["touched"]]["status"] == "review"
    assert rows[ids["retried"]]["status"] == "review" and rows[ids["working"]]["status"] == "in_progress"
    assert rows[ids["closed"]]["status"] == "done" and rows[ids["handed-in"]]["status"] == "review"
    # nobody is named yet: agents and projects fall back to the owner
    assert conn.execute("SELECT count(*) FROM agents WHERE escalate_to IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM projects WHERE escalate_to IS NOT NULL").fetchone()[0] == 0
    conn.close()


def test_the_rebuilt_tasks_table_keeps_its_indexes_and_triggers(conn, project, tmp_path):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'tasks'")}
    assert {"tasks_by_number", "tasks_by_parent", "tasks_by_assignee", "tasks_closed_at", "tasks_number"} <= names
    # Blocked is a status of its own; anything else is still refused
    task_id = store.create_task(conn, project, "t", "p")
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (task_id,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tasks SET status = 'stuck' WHERE id = ?", (task_id,))
    # the triggers still work: a number for a task inserted without one, closed_at on Done
    inserted = conn.execute("INSERT INTO tasks (project_id, kind, title, prompt, created_at, updated_at) "
                            "VALUES (?, 'once', 'x', 'p', 1, 1)", (project,)).lastrowid
    assert task_row(conn, inserted)["number"] == 2
    store.set_status(conn, task_id, "done")
    assert task_row(conn, task_id)["closed_at"] is not None


def test_a_task_in_blocked_keeps_its_reason_until_it_moves_on(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    store.set_status(conn, task_id, "blocked", "  Need the key.  ")
    assert (task_row(conn, task_id)["status"], task_row(conn, task_id)["blocked_reason"]) == ("blocked", "Need the key.")
    store.set_status(conn, task_id, "blocked")  # again, no new words: the reason stays
    assert task_row(conn, task_id)["blocked_reason"] == "Need the key."
    store.set_status(conn, task_id, "review")
    assert task_row(conn, task_id)["blocked_reason"] is None
    store.set_status(conn, task_id, "blocked")  # by hand, with no reason
    assert task_row(conn, task_id)["blocked_reason"] is None
    store.set_status(conn, task_id, "blocked", "x" * (store.BLOCKED_REASON_MAX + 50))
    assert len(task_row(conn, task_id)["blocked_reason"]) == store.BLOCKED_REASON_MAX
    with pytest.raises(store.Invalid, match="cannot start Blocked"):
        store.create_task(conn, project, "new", "p", status="blocked")


def test_escalation_goes_agent_then_project_then_the_owner(conn, project):
    owner = actors.owner(conn)
    ann = store.create_person(conn, "Ann")
    bob = store.create_person(conn, "Bob")
    helper = store.create_agent(conn, "Helper")
    writer = store.create_agent(conn, "Writer")
    task_id = store.create_task(conn, project, "t", "p", agent_id=writer)

    def who():
        return actors.escalation(conn, task_row(conn, task_id))["name"]

    assert who() == owner["name"]  # nobody named: the owner of the board
    store.set_project_escalation(conn, project, str(bob))
    assert who() == "Bob"  # the project's choice
    store.update_agent(conn, writer, escalate_to=ann)
    assert who() == "Ann"  # the task's agent comes first
    store.update_agent(conn, writer, escalate_to=actor_of(conn, helper))  # an agent can be named too
    assert who() == "Helper"
    # a task that follows its project's agent (or the default one) uses that agent's choice
    follower = store.create_task(conn, project, "f", "p")
    store.update_agent(conn, agents.default(conn)["id"], escalate_to=ann)
    assert actors.escalation(conn, task_row(conn, follower))["name"] == "Ann"
    # a task assigned to a person has no agent: the project's choice
    mine = store.create_task(conn, project, "m", "p", assignee_id=ann)
    assert actors.escalation(conn, task_row(conn, mine))["name"] == "Bob"
    # clearing goes back to the next in line; deleting the person does too
    store.set_project_escalation(conn, project, "")
    assert actors.escalation(conn, task_row(conn, mine))["name"] == owner["name"]
    store.update_agent(conn, writer, escalate_to="")
    assert who() == owner["name"]
    store.update_agent(conn, writer, escalate_to=bob)
    conn.execute("DELETE FROM actors WHERE id = ?", (bob,))
    assert conn.execute("SELECT escalate_to FROM agents WHERE id = ?", (writer,)).fetchone()[0] is None
    assert who() == owner["name"]


def test_escalation_choices_are_checked(conn, project):
    agent = store.create_agent(conn, "Writer")
    for bad in ("abc", 99999, True):
        with pytest.raises(store.Invalid) as err:
            store.update_agent(conn, agent, escalate_to=bad)
        assert err.value.field == "escalate_to"
    with pytest.raises(store.Invalid, match="cannot escalate to itself"):
        store.update_agent(conn, agent, escalate_to=actor_of(conn, agent))
    with pytest.raises(store.Invalid, match="no longer exists"):
        store.set_project_escalation(conn, project, 99999)
    with pytest.raises(store.NotFound):
        store.set_project_escalation(conn, 12345, "")
    with pytest.raises(store.Invalid):
        store.create_agent(conn, "Other", escalate_to=99999)
    assert store.create_agent(conn, "Third", escalate_to=store.create_person(conn, "Ann"))
    assert conn.execute("SELECT escalate_to FROM agents WHERE name = 'Third'").fetchone()[0] is not None
    assert conn.execute("SELECT escalate_to FROM agents WHERE id = ?", (agent,)).fetchone()[0] is None


def test_a_session_blocks_a_task_with_a_reason(conn, project):
    task_id = store.create_task(conn, project, "t", "p")
    me = store.agent_actor_id(conn, task_row(conn, task_id))
    store.start_task(conn, task_id, "sess-1", "Started.", me)
    store.block_task(conn, task_id, "sess-1", "  Need a decision on the schema.  ", me)
    row = task_row(conn, task_id)
    assert (row["status"], row["blocked_reason"]) == ("blocked", "Need a decision on the schema.")
    last = conn.execute("SELECT body, actor_id FROM comments WHERE task_id = ? ORDER BY id DESC", (task_id,)).fetchone()
    assert tuple(last) == ("Need a decision on the schema.", me)
    with pytest.raises(store.Invalid, match="reason is empty"):
        store.block_task(conn, task_id, "sess-1", "  ", me)
    store.set_status(conn, task_id, "done")
    with pytest.raises(store.Invalid, match="done, so it cannot be blocked"):
        store.block_task(conn, task_id, "sess-1", "again", me)
    conn.execute("UPDATE tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    conn.execute("INSERT INTO runs (task_id, trigger, status, queued_at) VALUES (?, 'manual', 'running', 1)", (task_id,))
    with pytest.raises(store.Invalid, match="running this task"):
        store.block_task(conn, task_id, "sess-1", "again", me)


def dump(path):
    """Everything in a database a migration could change: the schema and every row of the main tables."""
    check = sqlite3.connect(path)
    schema = sorted(tuple(r) for r in check.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
    rows = {t: [tuple(r) for r in check.execute(f"SELECT * FROM {t} ORDER BY id")]
            for t in ("projects", "agents", "tasks", "runs", "comments", "actors")}
    version = check.execute("PRAGMA user_version").fetchone()[0]
    check.close()
    return schema, rows, version


def test_the_blocked_migration_can_run_again_and_changes_nothing(tmp_path, monkeypatch):
    every = db.MIGRATIONS[:BLOCKED + 1]  # up to the Blocked migration (later ones come after)
    path, ids = old_database_with_runs(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "MIGRATIONS", every)
    db.connect(path).close()  # the real upgrade
    first = dump(path)
    # the same database, told it is one migration behind (a code copy applied the change before the merge)
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute(f"PRAGMA user_version = {len(every) - 1}")
    raw.close()
    db.connect(path).close()
    schema, rows, version = dump(path)
    assert (schema, rows) == (first[0], first[1]) and version == len(every)
    # called directly any number of times: still nothing
    again = db.connect(path)
    for _ in range(2):
        db.blocked_status(again)
    again.close()
    assert dump(path)[:2] == (first[0], first[1])


def test_the_blocked_migration_on_a_database_that_already_has_the_changes(tmp_path, monkeypatch):
    """The live database case: the columns and the CHECK are there (added by an earlier copy of
    this code), `user_version` is not. Tasks that look blocked are left alone: the move ran then."""
    every = db.MIGRATIONS[:BLOCKED + 1]  # up to the Blocked migration (later ones come after)
    path, ids = old_database_with_runs(tmp_path, monkeypatch)
    prepared = sqlite3.connect(path, isolation_level=None)
    prepared.row_factory = sqlite3.Row
    prepared.execute("PRAGMA foreign_keys = OFF")
    db.blocked_status(prepared)
    # the move already happened; this task was put back in Review by hand afterwards
    prepared.execute("UPDATE tasks SET status = 'review', blocked_reason = NULL WHERE id = ?", (ids["stuck"],))
    prepared.close()
    before = dump(path)
    monkeypatch.setattr(db, "MIGRATIONS", every)
    conn = db.connect(path)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
    after = dump(path)
    assert (after[0], after[1]) == (before[0], before[1]) and after[2] == len(every)
    check = sqlite3.connect(path)
    assert check.execute("SELECT status FROM tasks WHERE id = ?", (ids["stuck"],)).fetchone()[0] == "review"
    check.close()


def test_the_blocked_migration_finishes_a_database_that_has_only_part_of_it(tmp_path, monkeypatch):
    every = db.MIGRATIONS[:BLOCKED + 1]  # up to the Blocked migration (later ones come after)
    path, ids = old_database_with_runs(tmp_path, monkeypatch)
    part = sqlite3.connect(path, isolation_level=None)
    # only the escalation columns were added; tasks has neither the column nor the status
    part.execute("ALTER TABLE agents ADD COLUMN escalate_to INTEGER REFERENCES actors(id) ON DELETE SET NULL")
    part.execute("ALTER TABLE projects ADD COLUMN escalate_to INTEGER REFERENCES actors(id) ON DELETE SET NULL")
    part.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    conn = db.connect(path)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert "blocked_reason" in db.columns_of(conn, "tasks")
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (ids["stuck"],)).fetchone()[0] == "blocked"
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'tasks'")}
    assert {"tasks_by_number", "tasks_by_parent", "tasks_by_assignee", "tasks_closed_at", "tasks_number"} <= names
    assert [c for c in db.columns_of(conn, "agents") if c == "escalate_to"] == ["escalate_to"]
    conn.close()


def test_the_blocked_migration_is_hashed_like_the_others(conn):
    assert isinstance(db.MIGRATIONS[BLOCKED], db.Procedure)
    assert db.schema_drift(conn) == [] and len(db.stored_hashes(conn)) == len(db.MIGRATIONS)


def test_the_blocked_rebuild_keeps_every_column_index_and_trigger_made_before_it(tmp_path, monkeypatch):
    """`tasks` is rebuilt from its own definition, so what migrations before this
    one added (epics' `is_epic`, reviews' `reviewer_id`, any index or trigger)
    survives with its values."""
    every = db.MIGRATIONS[:BLOCKED + 1]  # up to the Blocked migration (later ones come after)
    path, ids = old_database_with_runs(tmp_path, monkeypatch)
    old = sqlite3.connect(path, isolation_level=None)
    old.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (ids["stuck"],))
    old.execute("CREATE INDEX tasks_by_extra ON tasks(is_epic)")
    columns = [r[1] for r in old.execute("PRAGMA table_info(tasks)")]
    others = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'tasks' "
                                        "AND type IN ('index', 'trigger') AND sql IS NOT NULL")}
    old.close()
    assert {"is_epic", "reviewer_id"} <= set(columns) and "tasks_by_extra" in others
    monkeypatch.setattr(db, "MIGRATIONS", every)
    conn = db.connect(path)
    assert db.columns_of(conn, "tasks") == [*columns, "blocked_reason"]
    assert tuple(conn.execute("SELECT is_epic, status FROM tasks WHERE id = ?", (ids["stuck"],)).fetchone()) == (1, "blocked")
    after = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'tasks' "
                                        "AND type IN ('index', 'trigger') AND sql IS NOT NULL")}
    assert others <= after
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_a_project_sets_the_time_limit_of_its_new_tasks(conn, project):
    assert store.project_timeout(conn, project) == store.DEFAULT_TIMEOUT
    plain = store.create_task(conn, project, "a", "p")
    assert task_row(conn, plain)["timeout_sec"] == store.DEFAULT_TIMEOUT
    store.set_project_timeout(conn, project, "120")
    assert store.project_timeout(conn, project) == 7200
    assert task_row(conn, plain)["timeout_sec"] == store.DEFAULT_TIMEOUT  # an existing task keeps its own
    assert task_row(conn, store.create_task(conn, project, "b", "p"))["timeout_sec"] == 7200
    assert task_row(conn, store.create_task(conn, project, "c", "p", timeout_sec=600))["timeout_sec"] == 600
    store.update_task(conn, plain, timeout_sec="")  # cleared in the form: back to the project's limit
    assert task_row(conn, plain)["timeout_sec"] == 7200
    for bad in ("0", "241", "soon", "-5"):
        with pytest.raises(store.Invalid):
            store.set_project_timeout(conn, project, bad)
    store.set_project_timeout(conn, project, "")
    assert store.project_timeout(conn, project) == store.DEFAULT_TIMEOUT


# ------------------------------------------------- what the review found


def test_a_task_keeps_its_repository_and_project_while_a_run_works_on_it(conn, project, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    store.add_repo(conn, project, str(other))
    first, second = (r["id"] for r in conn.execute("SELECT id FROM repos WHERE project_id = ? ORDER BY id", (project,)))
    elsewhere = store.create_project(conn, "Else", "ELSE", [str(other)])
    task = store.create_task(conn, project, "t", "p")
    db.queue_run(conn, task, "manual")
    with pytest.raises(store.Invalid, match="changing its repository"):
        store.update_task(conn, task, repo_id=second)
    with pytest.raises(store.Invalid, match="changing its project"):
        store.update_task(conn, task, project_id=elsewhere)
    store.update_task(conn, task, repo_id=first, title="same place")  # the first is where it works already
    conn.execute("UPDATE runs SET status = 'failed'")
    store.update_task(conn, task, repo_id=second)
    with pytest.raises(store.Invalid, match=r"work in this repository \(.*-1\)"):
        store.remove_repo(conn, second)
    store.set_status(conn, task, "done")
    store.remove_repo(conn, second)


def test_a_status_picked_during_a_run_is_refused_but_canceled(conn, project):
    task = store.create_task(conn, project, "t", "p")
    db.queue_run(conn, task, "manual")
    store.set_status(conn, task, "in_progress")
    for status in ("done", "todo", "review", "blocked"):
        with pytest.raises(store.Invalid, match="is running this task"):
            store.change_status(conn, task, status)
    store.change_status(conn, task, "in_progress")  # no change
    store.change_status(conn, task, "canceled")
    assert task_row(conn, task)["status"] == "canceled"


def test_a_subtask_may_not_wait_for_a_task_above_that_waits_for_it(conn, project):
    top = store.create_task(conn, project, "Top", "p")
    middle = store.create_task(conn, project, "Middle", "p", parent_id=top)
    low = store.create_task(conn, project, "Low", "p", parent_id=middle)
    for above in (top, middle):
        with pytest.raises(store.Invalid, match="which is above it"):
            store.add_dependency(conn, low, above)
    loose = store.create_task(conn, project, "Loose", "p", depends_on=[top])
    with pytest.raises(store.Invalid, match="which is above it"):
        store.update_task(conn, loose, parent_id=middle)
    store.set_status(conn, top, "in_progress")  # its agent hands on a subtask for after it
    store.add_dependency(conn, low, top)
    conn.execute("UPDATE tasks SET is_epic = 1 WHERE id = ?", (top,))
    with pytest.raises(store.Invalid, match="which is above it"):
        store.add_dependency(conn, middle, top)


def test_every_note_marked_as_sent_is_sent_whole(conn, project):
    store.create_agent(conn, "Dev", "Engineer")
    task = store.create_task(conn, project, "t", "p")
    store.set_status(conn, task, "review")
    for n in range(6):
        store.add_comment(conn, task, f"note {n} " + "x" * 1900, actors.owner_id(conn))
    run = store.move_task(conn, task, "review", "in_progress")
    message = conn.execute("SELECT message FROM runs WHERE id = ?", (run,)).fetchone()[0]
    assert all(f"note {n} " in message for n in range(6)) and message.count("x" * 1900) == 6


def test_names_and_titles_are_found_in_any_alphabet_whatever_the_case(conn, project):
    task = store.create_task(conn, project, "\u041f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c \u041e\u043f\u043b\u0430\u0442\u0443", "p")
    assert [r["id"] for r in store.lookup_tasks(conn, project, "\u043e\u043f\u043b\u0430\u0442\u0443")] == [task]
    person = store.create_person(conn, "\u0410\u043b\u0438\u0441\u0430")
    assert store.find_actor(conn, "\u0430\u043b\u0438\u0441\u0430")["id"] == person
    with pytest.raises(store.Invalid, match="already exists"):
        store.create_person(conn, "\u0410\u041b\u0418\u0421\u0410")


def test_a_failed_backup_leaves_no_file(conn, tmp_path, monkeypatch):
    class Broken:
        def backup(self, copy):
            copy.execute("CREATE TABLE half (x)")
            raise sqlite3.OperationalError("disk full")

    folder = db.backups_dir(paths.db_path())
    assert db.backup(Broken(), paths.db_path(), "x") is None and list(folder.iterdir()) == []
    assert db.backup(conn, paths.db_path(), "x") == folder / "vibetrack-x.db"
    assert [p.name for p in folder.iterdir()] == ["vibetrack-x.db"]


def test_settings_are_saved_together_and_an_unreadable_file_is_kept(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    paths.home().mkdir(parents=True, exist_ok=True)
    keys = {"log_days": 11, "attach_days": 12, "worktree_days": 13, "limit_batch": 3, "opus_share": 40}
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda pair: settings.save(*pair), list(keys.items()) * 5))
    assert {k: settings.load()[k] for k in keys} == keys
    settings.path().write_text('{"log_days": 7,')
    with pytest.raises(settings.Unreadable):
        settings.save("log_days", 9)
    assert settings.path().read_text() == '{"log_days": 7,'


def test_the_terminal_says_what_is_wrong_instead_of_a_traceback(conn, project, capsys, monkeypatch):
    from vibetrack import cli

    assert cli.main(["project", "list"]) == 0
    conn.execute("DELETE FROM projects")
    assert cli.main(["project", "list"]) == 0  # an empty table
    monkeypatch.setattr(cli, "cmd_status", lambda args: store.get_task(conn, 999))
    with pytest.raises(SystemExit) as said:
        cli.main(["status"])
    assert str(said.value).startswith("vibetrack: ")


def test_a_task_is_not_deleted_in_the_middle_of_its_merge(conn, project):
    task = store.create_task(conn, project, "t", "p")
    run = db.queue_run(conn, task, "manual")
    conn.execute("UPDATE runs SET status = 'ok' WHERE id = ?", (run,))
    conn.execute("INSERT INTO merge_queue (task_id, run_id, status, queued_at) VALUES (?, ?, 'merging', ?)",
                 (task, run, db.now()))
    for delete in (lambda: store.delete_task(conn, task), lambda: store.delete_project(conn, project)):
        with pytest.raises(store.Invalid, match="being merged right now"):
            delete()
    conn.execute("UPDATE merge_queue SET status = 'merged'")
    store.delete_task(conn, task)
