"""The dashboard side of pull request delivery: the project's Delivery panel,
Connections, the task page, the board chip, Home and the task form. The
backend itself is tested in tests/test_delivery.py (its stub host and repos
are reused here); rows of `pull_requests` are put in directly."""

import re
import socket

import pytest
from conftest import logged_in
from test_delivery import TOKEN, conn, env, make_repo, origin, pr_project, repo, run_task, stub  # noqa: F401  (fixtures)

from vibetrack import connections, db, delivery, store
from vibetrack.web.app import create_app

BASE = "http://127.0.0.1:7878"
SECRET = "ghp_never_shown_again_1234567890"


@pytest.fixture
def app(env):  # noqa: F811
    return create_app(7878)


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


def hx(token):
    return {"HX-Request": "true", "X-VT-Token": token}


def make_project(conn, repo, key="SITE", way="pr"):  # noqa: F811
    project = store.create_project(conn, "Site", key, [str(repo)])
    if way == "pr":
        store.set_project_delivery(conn, project, "pr")
    return project


def put_pr(conn, task, state="open", checks="passing", review="none", number=12, provider="github", **more):  # noqa: F811
    fields = {"task_id": task, "provider": provider, "host": "github.com" if provider == "github" else "gitlab.com",
              "repo_slug": "acme/site", "number": number,
              "url": f"https://github.com/acme/site/pull/{number}" if number else None,
              "head_branch": "vibetrack/SITE-1", "base_branch": "main", "state": state, "checks": checks,
              "review": review, "push_wanted": 0, "created_at": db.now(), "updated_at": db.now(), **more}
    names = ", ".join(fields)
    conn.execute(f"INSERT INTO pull_requests ({names}) VALUES ({', '.join('?' * len(fields))})", list(fields.values()))
    return conn.execute("SELECT max(id) FROM pull_requests").fetchone()[0]


def task_in_review(conn, project, title="Add a page"):  # noqa: F811
    task = store.create_task(conn, project, title, "do it")
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (task,))
    return task


# ---------------------------------------------------------------- Delivery panel


def test_delivery_panel_saves_and_shows_readiness(client, token, conn, repo, stub):  # noqa: F811
    project = make_project(conn, repo, way="local")
    page = client.get(f"/projects/{project}/edit").text
    assert 'id="project-edit-delivery"' in page and "Merge locally" in page and "Open a pull request" in page
    assert "Check connection" not in page  # nothing to check while it merges locally

    response = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "pr", "pr_base": "develop"})
    assert response.status_code == 200
    row = conn.execute("SELECT delivery, pr_base FROM projects WHERE id = ?", (project,)).fetchone()
    assert (row["delivery"], row["pr_base"]) == ("pr", "develop")
    html = response.text
    assert "acme/site" in html and "github.com" in html and "<code>develop</code>" in html
    assert "Not ready" in html and "has not been checked yet" in html or "no token" in html.lower()
    assert 'href="/connections/new?host=github.com&amp;kind=github"' in html  # the next step is one click away
    assert "pushed and opened as a pull request" in html and "VibeTrack notices the merge" in html

    # a token that works: Check connection tests it (the stub host) and the folder is ready
    connections.save("github.com", "github", TOKEN)
    checked = client.post(f"/projects/{project}/delivery/check", headers=hx(token),
                          data={"_token": token, "next": f"/projects/{project}/edit"})
    assert checked.status_code == 200
    assert "Ready to open pull requests" in checked.text and "@owner" in checked.text
    assert TOKEN not in checked.text

    bad = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "pr", "pr_base": "bad..name"})
    assert bad.status_code == 422 and "not a branch name" in bad.text
    assert conn.execute("SELECT pr_base FROM projects WHERE id = ?", (project,)).fetchone()[0] == "develop"

    back = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "local"})
    assert "merged here" in back.text and "Check connection" not in back.text


def test_delivery_panel_names_the_provider_and_handles_odd_remotes(client, conn, env, origin):  # noqa: F811
    lab = make_repo(env, origin, "https://gitlab.com/acme/site.git", "lab")
    project = make_project(conn, lab)
    page = client.get(f"/projects/{project}/edit").text
    assert "Open a merge request" in page
    plain = env / "plain"
    plain.mkdir()
    odd = store.create_project(conn, "Odd", "ODD", [str(plain)])
    store.add_repo(conn, odd, str(make_repo(env, origin, None, "norem")))
    store.set_project_delivery(conn, odd, "pr")
    page = client.get(f"/projects/{odd}/edit").text
    assert "Open a pull or merge request" in page
    assert "The folder is not a git repository." in page
    assert "no remote named origin" in page


def test_delivery_panel_survives_a_long_slug_and_error(client, conn, env, origin):  # noqa: F811
    slug = "very-long-organisation-name/" + "a-really-long-repository-name-" * 4
    path = make_repo(env, origin, f"https://github.com/{slug}.git", "long")
    project = make_project(conn, path)
    page = client.get(f"/projects/{project}/edit").text
    assert slug in page
    css = client.get("/static/app.css").text
    assert ".delivery-repo-note" in css and "overflow-wrap: anywhere" in css


# ------------------------------------------------------------------ Connections


def test_connections_save_never_shows_the_token_and_removes_it(client, token, stub):  # noqa: F811
    listing = client.get("/connections").text
    assert "Nothing is connected yet" in listing and 'href="/connections/new"' in listing
    assert 'type="password"' not in listing and 'id="add"' not in listing
    page = client.get("/connections/new").text
    assert "Connect a repository host" in page and 'type="password"' in page and 'autocomplete="off"' in page
    assert "personal access token (classic)" in page and 'id="connections-list"' not in page

    saved = client.post("/connections", headers=hx(token),
                        data={"_token": token, "host": "github.com", "kind": "github", "token": TOKEN})
    assert saved.status_code == 200
    assert "Connected to github.com as @owner" in saved.text and "Connected as @owner" in saved.text
    assert TOKEN not in saved.text
    assert 'name="token" type="password"' in saved.text and f'value="{TOKEN}"' not in saved.text
    assert TOKEN not in client.get("/connections").text
    assert connections.token_for("github.com")[0] == TOKEN

    again = client.post("/connections/check", headers=hx(token), data={"_token": token, "host": "github.com"})
    assert "Connected as @owner" in again.text and "Last checked" in again.text

    removed = client.post("/connections/remove", headers=hx(token), data={"_token": token, "host": "github.com"})
    assert "Token removed." in removed.text and "Nothing is connected yet" in removed.text
    assert connections.token_for("github.com")[0] is None


def test_connection_creation_returns_to_list_and_old_links_still_work(client, token, stub):  # noqa: F811
    form = client.get("/connections/new?add=server").text
    assert 'value="server" checked' in form and 'href="/connections">Cancel</a>' in form
    assert 'hx-target="#connections-list"' not in form
    legacy = client.get("/connections?host=gitlab.com", follow_redirects=False)
    assert legacy.status_code == 303 and legacy.headers["location"] == "/connections/new?host=gitlab.com"
    saved = client.post("/connections", follow_redirects=False, data={
        "_token": token, "host": "github.com", "kind": "github", "token": TOKEN})
    assert saved.status_code == 303 and saved.headers["location"] == "/connections"
    listing = client.get(saved.headers["location"]).text
    assert "Connected as @owner" in listing and 'id="add"' not in listing


def test_a_link_cannot_name_an_unknown_host_for_the_token(client):
    assert 'value="gitlab.evil.example"' not in client.get("/connections/new?host=gitlab.evil.example&kind=gitlab").text
    assert 'value="gitlab.com"' in client.get("/connections/new?host=gitlab.com").text  # the public ones are fine


def test_connections_errors_do_not_echo_the_token(client, token):
    for headers in ({}, hx(token)):
        response = client.post("/connections", headers=headers, data={
            "_token": token, "host": "github.com", "kind": "github", "token": SECRET + " with a space"})
        assert response.status_code == 422
        assert "one line without spaces" in response.text
        assert SECRET not in response.text
    response = client.post("/connections", data={"_token": token, "host": "not a host", "kind": "github", "token": SECRET})
    assert response.status_code == 422 and "Enter the host name" in response.text and SECRET not in response.text
    response = client.post("/connections", data={"_token": token, "host": "gitlab.com", "kind": "github", "token": SECRET})
    assert "gitlab.com is GitLab" in response.text and SECRET not in response.text
    assert not connections.load()["hosts"]


def test_connections_list_states_and_howto(client, token, conn, repo, monkeypatch):  # noqa: F811
    project = make_project(conn, repo)
    page = client.get("/connections").text
    assert "github.com" in page and "Not connected" in page  # a host of a project, before any token
    assert "Add a token" in page and "Remove" not in page
    connections.save("gitlab.example.com", "gitlab", "glpat-xyz")
    page = client.get("/connections").text
    assert "gitlab.example.com" in page and "GitLab" in page and "Token saved, not checked yet" in page
    assert "Remove" in page and SECRET not in page and "glpat-xyz" not in page
    howto = client.get("/partials/connections/howto?kind=gitlab").text
    assert "<ol" in howto and "api" in howto and 'rel="noopener noreferrer"' in howto
    assert "Legacy token" in howto and "Repository access" not in howto  # GitLab's steps, not GitHub's
    # the button opens the host's token page with the name and the rights already chosen
    assert 'href="https://gitlab.com/-/user_settings/personal_access_tokens?name=VibeTrack&amp;scopes=api"' in howto
    own = client.get("/partials/connections/howto?kind=gitlab&host=git.example.com").text
    assert 'href="https://git.example.com/-/user_settings/personal_access_tokens?name=VibeTrack&amp;scopes=api"' in own
    github = client.get("/partials/connections/howto?kind=github&host=gitlab.com").text  # a slip: the public page
    assert 'href="https://github.com/settings/tokens/new?description=VibeTrack&amp;scopes=repo"' in github
    assert client.get(f"/projects/{project}/edit").text.count('href="/connections"') >= 1
    about = client.get("/about").text
    assert '<a href="/connections">Connections</a>' in about  # a tab at the top, not a footer link
    assert 'aria-current="page">Connections</a>' in client.get("/connections").text


# -------------------------------------------------------------- task page


STAGES = {
    # name: (row fields, text on the page)
    "collecting": (dict(state="collecting", number=None, url=None), "subtasks in"),
    "opening": (dict(state="opening", number=None, url=None, checks="none"), "Opening the pull request"),
    "checks_running": (dict(checks="pending"), "Checks are running"),
    "checks_failed": (dict(checks="failing", fixes=1), "Checks failed"),
    "changes_requested": (dict(review="changes_requested"), "Changes requested"),
    "waiting_for_merge": (dict(), "Waiting for your merge"),
    "merged": (dict(state="merged", merge_sha="abcdef1234567"), "Merged"),
    "closed": (dict(state="closed"), "Closed without merging"),
    "failed": (dict(state="failed", error="The push was refused: the branch is protected."), "Could not deliver"),
}


@pytest.mark.parametrize("stage", list(STAGES))
def test_task_page_shows_the_block_for_each_stage(client, conn, repo, stage):  # noqa: F811
    project = make_project(conn, repo)
    task = task_in_review(conn, project)
    fields, text = STAGES[stage]
    put_pr(conn, task, **fields)
    assert delivery.for_task(conn, task)["stage"] == stage
    html = client.get(f"/tasks/{task}").text
    block = html[html.index('id="pull-request"'):]
    block = block[:block.index("</section>")]
    assert text in block
    assert f"pr-block st-{stage}" in block
    if stage not in ("collecting", "opening", "failed", "closed", "merged"):
        assert 'class="pr-steps"' in block and 'aria-current="step"' in block
    if fields.get("number", 12):
        assert 'target="_blank" rel="noopener noreferrer"' in block
        assert "https://github.com/acme/site/pull/12" in block
    if stage == "waiting_for_merge":
        assert re.search(r'class="btn primary" href="https://github.com/acme/site/pull/12"[^>]*>Open pull request #12', block)
    else:
        assert "Open pull request #12" not in block
    if stage == "failed":
        assert "The push was refused" in block and ">Retry<" in block
    else:
        assert ">Retry<" not in block
    if stage in ("merged", "closed"):
        assert "hx-get" not in html[html.index('id="pull-request"'):html.index("</div>", html.index('id="pull-request"'))]
    else:
        assert f'hx-get="/partials/tasks/{task}/pull-request?v=' in html
    assert "Pull request: project setting" in html  # the Result row


def test_task_page_details_of_a_block(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    epic = task_in_review(conn, project, "Big thing")
    first = store.create_task(conn, project, "Part one", "x", parent_id=epic)
    store.create_task(conn, project, "Part two", "y", parent_id=epic)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (first,))
    put_pr(conn, epic, state="collecting", number=None, url=None)
    html = client.get(f"/tasks/{epic}").text
    assert "1 of 2 subtasks in" in html
    sub_html = client.get(f"/tasks/{first}").text
    assert "goes into the pull request of" in sub_html and f'href="/tasks/{epic}"' in sub_html
    assert "goes with SITE-" in sub_html  # the Result row says it follows its epic

    task = task_in_review(conn, project, "Lab")
    put_pr(conn, task, provider="gitlab", number=7, url="https://gitlab.com/acme/site/-/merge_requests/7",
           base_note="Your local main was not moved: it has changes.", error="x" * 400)
    html = client.get(f"/tasks/{task}").text
    assert "Open merge request !7" in html and "Merge request" in html
    assert "Your local main was not moved" in html and "x" * 400 in html
    # a link from an untrusted host answer is not rendered as a link
    other = task_in_review(conn, project, "Odd")
    put_pr(conn, other, url="javascript:alert(1)")
    assert 'href="javascript' not in client.get(f"/tasks/{other}").text


def test_task_page_without_a_request(client, conn, repo):  # noqa: F811
    local = make_project(conn, repo, "LOC", way="local")
    task = store.create_task(conn, local, "Plain", "x")
    html = client.get(f"/tasks/{task}").text
    assert "Merged locally: project setting" in html and "pull-request?v=" not in html
    waiting = store.create_task(conn, make_project(conn, repo, "PRP"), "Soon", "x")
    html = client.get(f"/tasks/{waiting}").text
    assert 'id="pull-request"' in html and f"/partials/tasks/{waiting}/pull-request?v=" in html  # polls until it opens
    assert client.get(f"/partials/tasks/{waiting}/pull-request").status_code == 200
    assert client.get("/partials/tasks/9999/pull-request").status_code == 404


def test_polled_block_answers_204_when_nothing_changed(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    task = task_in_review(conn, project)
    put_pr(conn, task, checks="pending")
    html = client.get(f"/partials/tasks/{task}/pull-request").text
    version = re.search(r"pull-request\?v=([0-9a-f]+)", html).group(1)
    assert client.get(f"/partials/tasks/{task}/pull-request?v={version}").status_code == 204
    conn.execute("UPDATE pull_requests SET checks = 'passing' WHERE task_id = ?", (task,))
    changed = client.get(f"/partials/tasks/{task}/pull-request?v={version}")
    assert changed.status_code == 200 and "Waiting for your merge" in changed.text


def test_retry_calls_through(client, token, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    task = task_in_review(conn, project)
    pr = put_pr(conn, task, state="failed", number=None, url=None, error="No remote.")
    response = client.post(f"/pull-requests/{pr}/retry", headers=hx(token), data={"_token": token, "next": f"/tasks/{task}"})
    assert response.status_code == 200
    row = conn.execute("SELECT state, error, push_wanted FROM pull_requests WHERE id = ?", (pr,)).fetchone()
    assert (row["state"], row["error"], row["push_wanted"]) == ("opening", None, 1)
    assert "Opening the pull request" in response.text and "No remote." not in response.text
    # not failed any more: refused with a sentence
    again = client.post(f"/pull-requests/{pr}/retry", headers=hx(token), data={"_token": token})
    assert again.status_code == 422 and "Only a pull request that could not be delivered" in again.text
    plain = client.post(f"/pull-requests/{pr}/retry", data={"_token": token, "next": f"/tasks/{task}"})
    assert plain.status_code == 422
    assert client.post("/pull-requests/999/retry", data={"_token": token}).status_code == 404


def test_local_accept_stays_but_is_the_second_choice_next_to_a_request(client, conn, env, origin, repo, stub):  # noqa: F811
    task, _ = run_task(conn, pr_project(conn, repo))
    assert delivery.for_task(conn, task)["stage"] == "opening"  # the daemon has not opened it yet
    page = client.get(f"/tasks/{task}").text
    assert "Accept (merge)" not in page
    button = re.search(r'<button class="([^"]*)" type="submit"[^>]*>Merge locally instead', page)
    assert button and "primary" not in button.group(1)
    assert f'hx-post="/tasks/{task}/accept"' in page  # still the same action
    other = make_repo(env, origin, None, "other")
    local = store.create_project(conn, "Other", "OTH", [str(other)])
    task, _ = run_task(conn, local)
    page = client.get(f"/tasks/{task}").text
    assert re.search(r'<button class="btn primary" type="submit">Accept \(merge\)', page)
    assert "Merge locally instead" not in page



@pytest.mark.parametrize("deploy", [None, "running", "deployed", "failed", "unknown"])
def test_a_merged_request_makes_local_accept_the_first_choice_again(client, conn, env, origin, repo, stub,  # noqa: F811
                                                                    deploy):
    """Work left after the merge waits in Review: the request is merged,
    whatever its deploy did, so there is no request to merge instead of."""
    task, _ = run_task(conn, pr_project(conn, repo))
    conn.execute("UPDATE pull_requests SET state = 'merged', merge_sha = 'abc1234', deploy_state = ? "
                 "WHERE task_id = ?", (deploy, task))
    page = client.get(f"/tasks/{task}").text
    assert re.search(r'<button class="btn primary" type="submit">Accept \(merge\)', page)
    assert "Merge locally instead" not in page
    assert delivery.for_task(conn, task)["merged"] is True


# ---------------------------------------------------------------- board chip


def test_cards_get_a_chip_with_one_query(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    waiting = task_in_review(conn, project, "Waits")
    put_pr(conn, waiting)
    checks = task_in_review(conn, project, "Checks")
    put_pr(conn, checks, provider="gitlab", number=7, checks="pending", url="https://gitlab.com/acme/site/-/merge_requests/7")
    broken = task_in_review(conn, project, "Broken")
    put_pr(conn, broken, state="failed", number=None, url=None, error="No remote.")
    merged = task_in_review(conn, project, "Merged long ago")
    put_pr(conn, merged, state="merged")
    plain = task_in_review(conn, project, "Plain")
    epic = store.create_task(conn, project, "Epic", "x", status="in_progress")
    part = store.create_task(conn, project, "Part", "x", parent_id=epic)
    store.create_task(conn, project, "Part two", "x", parent_id=epic)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (part,))
    put_pr(conn, epic, state="collecting", number=None, url=None)

    html = client.get("/tasks?project=SITE").text
    assert "PR #12 · waiting for you" in html
    assert "MR !7 · checks running" in html
    assert "PR · needs attention" in html
    assert "PR · 1 of 2 in" in html
    assert html.count('<p class="card-pr ') == 4  # merged and plain tasks show nothing
    assert 'class="card-pr is-go"' in html and 'class="card-pr is-bad"' in html

    ids = [waiting, checks, broken, merged, plain, epic, part]
    seen = []
    conn.set_trace_callback(seen.append)
    chips = delivery.chips(conn, ids)
    conn.set_trace_callback(None)
    assert set(chips) == {waiting, checks, broken, epic}
    assert sum("pull_requests" in sql for sql in seen) == 1
    assert delivery.chips(conn, []) == {}


# ------------------------------------------------------------------------ Home


def test_home_block_waiting_for_your_merge(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    page = client.get("/").text
    assert "Waiting for your merge" not in page and 'id="home-prs"' in page  # nothing shown, but it keeps polling
    task = task_in_review(conn, project, "Add <b>a</b> page")
    put_pr(conn, task)
    other = task_in_review(conn, project, "Still checking")
    put_pr(conn, other, number=13, checks="pending", url="https://github.com/acme/site/pull/13")
    page = client.get("/").text
    assert "Waiting for your merge" in page and "SITE-1" in page and "Add &lt;b&gt;a&lt;/b&gt; page" in page
    assert 'href="https://github.com/acme/site/pull/12"' in page and 'rel="noopener noreferrer"' in page
    assert "Waiting for your merge</span>" in page and "Checks are running" in page
    assert page.index("SITE-1") < page.index("SITE-2")  # the ones that wait for you come first
    assert client.get("/partials/home/pull-requests").status_code == 200
    assert client.get("/partials/home/pull-requests?v=nothing").status_code == 200


# -------------------------------------------------------------------- task form


def test_task_form_result_choice(client, token, conn, repo, env):  # noqa: F811
    pr_project = make_project(conn, repo)
    (env / "loc").mkdir()
    local = store.create_project(conn, "Local", "LOC", [str(env / "loc")])
    page = client.get("/tasks/new?kind=once&project=SITE").text
    assert 'name="delivery"' in page and "As the project (pull request)" in page
    assert '<option value="pr">Pull request</option>' in page and '<option value="local">Merge locally</option>' in page
    page = client.get("/tasks/new?kind=once&project=LOC").text
    assert "As the project (merge locally)" in page
    assert 'name="delivery"' not in client.get("/tasks/new?kind=recurring&project=SITE").text
    # it follows the project when the project changes, out of band like the repository field
    swapped = client.get(f"/partials/repo-field?project_id={pr_project}").text
    assert 'id="delivery-field"' in swapped and 'hx-swap-oob="true"' in swapped and "As the project (pull request)" in swapped
    assert "As the project (merge locally)" in client.get(f"/partials/repo-field?project_id={local}").text

    fields = {"_token": token, "kind": "once", "project_id": str(pr_project), "prompt": "p", "title": "A"}
    for choice, saved in (("", None), ("local", "local"), ("pr", "pr")):
        response = client.post("/tasks", data={**fields, "delivery": choice, "title": f"T-{saved}"}, follow_redirects=False)
        assert response.status_code == 303
        row = conn.execute("SELECT delivery FROM tasks WHERE title = ?", (f"T-{saved}",)).fetchone()
        assert row["delivery"] == saved
    # the edit form shows the choice that was made, and saves a new one
    task = conn.execute("SELECT id FROM tasks WHERE title = 'T-local'").fetchone()["id"]
    edit = client.get(f"/tasks/{task}/edit").text
    assert '<option value="local" selected>' in edit
    client.post(f"/tasks/{task}", data={**fields, "delivery": "", "title": "T-local"}, follow_redirects=False)
    assert store.get_task(conn, task)["delivery"] is None
    assert "Merged locally: set on the task" not in client.get(f"/tasks/{task}").text


def test_task_form_result_choice_is_hidden_for_subtasks_and_recurring(client, token, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    parent = store.create_task(conn, project, "Epic", "x")
    sub = store.create_task(conn, project, "Sub", "x", parent_id=parent)
    recurring = store.create_task(conn, project, "Nightly", "x", schedule="daily 09:00")
    assert 'name="delivery"' not in client.get(f"/tasks/{sub}/edit").text
    assert 'name="delivery"' not in client.get(f"/tasks/{recurring}/edit").text
    assert 'name="delivery"' in client.get(f"/tasks/{parent}/edit").text
    # a recurring task's form never sends it; one that does is refused with a sentence
    response = client.post("/tasks", data={"_token": token, "kind": "once", "project_id": str(project), "prompt": "p",
                                           "title": "Sub two", "parent": f"SITE-{store.get_task(conn, parent)['number']}",
                                           "delivery": "pr"})
    assert response.status_code == 422 and "no delivery of its own" in response.text
    response = client.post("/tasks", data={"_token": token, "kind": "recurring", "project_id": str(project), "prompt": "p",
                                           "title": "Nightly 2", "schedule": "daily 10:00"}, follow_redirects=False)
    assert response.status_code == 303


# ------------------------------------------------------------------ no network


def test_pages_never_go_to_the_network(client, conn, repo, monkeypatch):  # noqa: F811
    project = make_project(conn, repo)
    task = task_in_review(conn, project)
    put_pr(conn, task)
    connections.save("github.com", "github", TOKEN)

    def refuse(*args, **kwargs):
        raise AssertionError("a page went to the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    before = [tuple(r) for r in conn.execute("SELECT * FROM pull_requests")]
    for url in ("/", "/tasks", "/tasks?project=SITE", f"/projects/{project}/edit", "/connections",
                "/connections?host=gitlab.example.com&kind=gitlab", "/partials/connections/howto?kind=github",
                f"/tasks/{task}", f"/partials/tasks/{task}/pull-request", "/partials/home/pull-requests",
                f"/partials/repo-field?project_id={project}", "/tasks/new?kind=once", f"/tasks/{task}/edit"):
        assert client.get(url).status_code == 200, url
    assert [tuple(r) for r in conn.execute("SELECT * FROM pull_requests")] == before


# ------------------------------------------------------ after the merge: the deploy


def task_done(conn, project, title="Shipped"):  # noqa: F811
    task = store.create_task(conn, project, title, "do it")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task,))
    return task


def test_delivery_panel_saves_and_shows_the_check_after_deploy(client, token, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    page = client.get(f"/projects/{project}/edit").text
    assert "Check the result after it is deployed" in page and 'name="verify_how"' in page
    assert 'name="verify_deploy" value="1">' in page  # off by default
    how = "The live site is https://example.com. Open <b>/pricing</b>."
    saved = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "pr", "verify_deploy": "1",
        "verify_how": how})
    assert saved.status_code == 200
    row = store.get_project(conn, project)
    assert (row["verify_deploy"], row["verify_how"]) == (1, how)
    assert 'name="verify_deploy" value="1" checked' in saved.text
    assert "Open &lt;b&gt;/pricing&lt;/b&gt;." in saved.text and "<b>/pricing" not in saved.text
    # an unchecked box sends nothing: off again, and the text stays
    off = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "pr", "verify_how": how})
    assert off.status_code == 200 and store.get_project(conn, project)["verify_deploy"] == 0
    long = client.post(f"/projects/{project}/delivery", headers=hx(token), data={
        "_token": token, "next": f"/projects/{project}/edit", "delivery": "pr", "verify_deploy": "1",
        "verify_how": "x" * (store.VERIFY_HOW_MAX + 1)})
    assert long.status_code == 422 and "How to check" in long.text
    assert store.get_project(conn, project)["verify_deploy"] == 0


DEPLOYS = {
    # deploy_state: (stage, the block's words)
    None: ("merged", "The task is closed."),
    "waiting": ("merged", "The task is closed."),
    "running": ("deploying", "The host is deploying it"),
    "deployed": ("deployed", "and deployed. The task is closed."),
    "failed": ("deploy_failed", "but a workflow the host ran for it failed"),
    "none": ("merged", "The task is closed."),
    "unknown": ("deploy_unknown", "VibeTrack stopped watching the deploy"),
}


@pytest.mark.parametrize("state", list(DEPLOYS))
def test_task_page_shows_the_deploy_of_a_merged_request(client, conn, repo, state):  # noqa: F811
    project = make_project(conn, repo)
    task = task_done(conn, project)
    more = {"merge_sha": "5ce4842aa11bb22", "finished_at": db.now()}
    if state is not None:
        more.update(deploy_state=state, deploy_started_at=db.now(),
                    deploy_url="https://github.com/acme/site/actions/runs/9")
    if state == "failed":
        more["deploy_error"] = "Deploy failed: workflow `ci`.\n```\nError: <boom>\n```"
    put_pr(conn, task, state="merged", **more)
    stage, words = DEPLOYS[state]
    assert delivery.for_task(conn, task)["stage"] == stage
    html = client.get(f"/tasks/{task}").text
    block = html[html.index('id="pull-request"'):]
    block = block[:block.index("</section>")]
    assert words in block and "<code>5ce4842</code>" in block
    polls = "hx-get" in block[:block.index(">")]
    assert polls == (state in ("waiting", "running"))
    shows_step = ">Deployed</li>" in block
    assert shows_step == (stage in ("deploying", "deployed", "deploy_failed", "deploy_unknown"))
    if state == "failed":
        assert 'class="mp-detail"' in block and "Error: &lt;boom&gt;" in block and "is-bad" in block
    if stage != "merged":
        assert 'href="https://github.com/acme/site/actions/runs/9"' in block


def test_task_page_shows_the_check_after_deploy(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    task = task_done(conn, project)
    run = db.queue_run(conn, task, "manual", purpose=delivery.VERIFY_PURPOSE)
    put_pr(conn, task, state="merged", merge_sha="abc1234", deploy_state="deployed", verify_state="queued",
           verify_run_id=run)
    block = client.get(f"/partials/tasks/{task}/pull-request").text
    assert "Checking after deploy" in block and f'href="/runs/{run}"' in block and "hx-get" in block
    conn.execute("UPDATE pull_requests SET verify_state = 'no' WHERE task_id = ?", (task,))
    block = client.get(f"/partials/tasks/{task}/pull-request").text
    assert "Checked after deploy: does not work" in block and "hx-get" not in block


def test_board_chip_and_home_show_the_deploy(client, conn, repo):  # noqa: F811
    project = make_project(conn, repo)
    running = task_done(conn, project, "Rolling out")
    put_pr(conn, running, state="merged", merge_sha="abc", deploy_state="running")
    deployed = task_done(conn, project, "Live now")
    put_pr(conn, deployed, number=13, state="merged", merge_sha="def", deploy_state="deployed")
    quiet = task_done(conn, project, "Nothing to deploy")
    put_pr(conn, quiet, number=14, state="merged", merge_sha="123", deploy_state="none")
    broken = task_in_review(conn, project, "Broke the deploy")
    put_pr(conn, broken, number=15, state="merged", merge_sha="456", deploy_state="failed",
           deploy_url="https://github.com/acme/site/actions/runs/77", deploy_error="Deploy failed.")

    board = client.get("/tasks?project=SITE").text
    assert "PR #12 · deploying" in board and "PR #13 · deployed" in board and "PR #15 · deploy failed" in board
    assert "PR #14" not in board

    page = client.get("/").text
    home = page[page.index('id="home-prs"'):]
    home = home[:home.index("</section>")]
    assert "Waiting for you" in home and "1 deploy failed" in home and "Broke the deploy" in home
    assert 'href="https://github.com/acme/site/actions/runs/77"' in home and "Open the deploy" in home
    assert "Rolling out" not in home and "Live now" not in home  # a running or finished deploy needs nobody
    # and with an open request as well, the failed deploy comes first
    waiting = task_in_review(conn, project, "Please merge")
    put_pr(conn, waiting, number=16)
    listed = [p["task_id"] for p in delivery.waiting_for_merge(conn)]
    assert listed == [broken, waiting]
    assert "1 deploy failed · 1 open" in client.get("/").text
