"""POST routes: everything that changes data goes through `store`.

htmx requests get an HTML fragment back; plain form posts get a redirect,
or the form again with the error next to the field.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from vibetrack import (
    access, actors, agents, attachments, claudecheck, claudesetup, conncheck, connections, connstrings, db, delivery,
    folders, guide, housekeeping, keychain, leftovers, mergequeue, plans, queries, restart, reviews, runchanges, runner, servers, settings,
    store, taskqueue,
)
from vibetrack.web import views
from vibetrack.web.app import (
    connections_page, current_actor_id, due_input, get_conn, is_htmx, not_found, page, render, render_text, require_token,
    task_board_version, task_form_page, tasks_ctx,
)

router = APIRouter(dependencies=[Depends(require_token)])
LIST_FIELDS = ("repo", "label", "note", "tool_preset")


async def form_data(request: Request) -> dict:
    """Form fields as a dict; repeated fields (repo paths) as lists."""
    form = await request.form()
    data = {}
    for key in form.keys():
        values = [v for v in form.getlist(key) if isinstance(v, str)]
        data[key] = values if key in LIST_FIELDS else (values[-1] if values else "")
    return data


async def form_lists(request: Request) -> dict:
    """The server form: `may` and `projects` are sets of checkboxes, the rest single values."""
    form = await request.form()
    data: dict = {}
    for key in form.keys():
        values = [v for v in form.getlist(key) if isinstance(v, str)]
        data[key] = values if key in ("may", "projects") else (values[-1] if values else "")
    return data


async def uploads(request: Request) -> list[tuple[str, bytes]]:
    """Files sent in the `files` field, as (name, bytes). At most one byte
    past the limit is read from each, enough to reject an oversized file."""
    form = await request.form()
    files = []
    for item in form.getlist("files"):
        if isinstance(item, str) or not item.filename:
            continue
        files.append((item.filename, await item.read(attachments.MAX_BYTES + 1)))
        if len(files) > attachments.MAX_FILES:
            break  # already too many: `check_uploads` refuses the batch, no need to hold the rest in memory
    return files


def local_path(value: str | None, default: str) -> str:
    """Only same-site paths are accepted as a redirect target."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return default


def back(form: dict, default: str) -> RedirectResponse:
    return RedirectResponse(local_path(form.get("next"), default), status_code=303)


def fragment(request: Request, name: str, **ctx) -> HTMLResponse:
    """An htmx fragment, plus an out-of-band swap that clears an old error."""
    html = render_text(request, name, **ctx) + render_text(request, "partials/flash.html", message=None, oob=True)
    return HTMLResponse(html)


def failed(request: Request, conn, exc: store.Invalid, default_back: str = "/"):
    if isinstance(exc, store.NotFound):
        raise not_found()
    if is_htmx(request):
        return render(request, "partials/flash.html", status=422, message=str(exc), oob=False,
                      headers={"HX-Retarget": "#flash", "HX-Reswap": "innerHTML"})
    return page(request, conn, "error.html", status=422, title="That did not work",
                message=str(exc), back=default_back)


def redirect_htmx(url: str) -> HTMLResponse:
    return HTMLResponse("", headers={"HX-Redirect": url})


# --------------------------------------------------------------- usage

USAGE_KEYS = ("workers", "opus_share", "limit_batch", "pause_at_week")


@router.post("/settings/usage")
def usage_save(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """A profile writes its bundle of values; "custom" saves the fields one by
    one. `workers` applies after the daemon restarts (it is asked to restart
    once no agent is working)."""
    before = settings.workers()
    profile = form.get("profile") or ""
    values = {} if profile in settings.PROFILES else {
        key: settings.parse(key, form[key]) for key in USAGE_KEYS if key in form}
    wrong = next((key for key, number in values.items() if number is None), None)
    if wrong is not None:  # looked at before anything is saved: half a form is worse than none
        return failed(request, conn, store.Invalid(f"{wrong} must be {settings.SETTINGS[wrong].describe()}"), "/usage")
    try:
        settings.save_many(values or settings.PROFILES.get(profile, {}).get("values", {}))
    except settings.Unreadable as exc:
        return failed(request, conn, store.Invalid(str(exc)), "/usage")
    saved = "1"
    if settings.workers() != before:
        restart.request_soft(conn, "Usage page: agents at once changed")
        saved = "restart"
    return RedirectResponse(f"/usage?saved={saved}", status_code=303)


# --------------------------------------------------------------- epics


@router.post("/tasks/{task_id}/epic")
def epic_toggle(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        with db.tx(conn):
            plans.set_epic(conn, task_id, form.get("on") == "1")
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/plan/approve")
def plan_approve(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """`keep_<key>` = "1" for each subtask kept; `agent_<key>` an agent id or
    "" (the project's agent); `model_<key>` one of plans.MODEL_CHOICES."""
    row = plans.draft(conn, task_id)
    if row is None:
        return failed(request, conn, store.Invalid("this epic has no plan waiting for approval"), f"/tasks/{task_id}")
    keys = [item["key"] for item in plans.load(row)["subtasks"]]
    keep = [k for k in keys if form.get(f"keep_{k}") == "1"]
    overrides = {}
    for key in keep:
        change = {}
        if f"agent_{key}" in form:
            raw = form[f"agent_{key}"]
            change["agent_id"] = int(raw) if raw.isdecimal() else None
        if form.get(f"model_{key}") in plans.MODEL_CHOICES:
            change["model"] = form[f"model_{key}"]
        overrides[key] = change
    try:
        plans.approve(conn, task_id, keep=keep, overrides=overrides)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/plan/revise")
def plan_revise(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The person's notes go to the Product Owner, who plans again."""
    note = (form.get("body") or "").strip()
    try:
        if plans.draft(conn, task_id) is not None:
            plans.reject(conn, task_id)
        if note:
            store.send_to_agent(conn, task_id, note)
        else:
            store.run_now(conn, task_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


# --------------------------------------------------------------- projects


@router.post("/projects")
def project_create(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    repo_paths = form.get("repo") or []
    labels = form.get("label") or []
    notes = form.get("note") or []
    key = form.get("key", "").strip() or store.suggest_key(form.get("name", ""))
    try:
        project_id = store.create_project(conn, form.get("name", ""), key, repo_paths, labels,
                                          brief=form.get("brief"), notes=notes)
    except store.Invalid as exc:
        values = {"name": form.get("name", ""), "key": form.get("key", ""),
                  "repo": repo_paths, "label": labels, "note": notes, "brief": form.get("brief", ""),
                  "write_guide": form.get("write_guide", "")}
        return page(request, conn, "project_form.html", status=422, nav="projects",
                    form=values, errors={exc.field or "_": str(exc)})
    if form.get("write_guide") != "1":
        return RedirectResponse("/projects", status_code=303)
    # Claude drafts the guide while the owner looks at the new project's page.
    # The project is made either way: a guide that cannot start says why there.
    try:
        guide.start(conn, project_id)
    except store.Invalid:
        pass
    return RedirectResponse(f"/projects/{project_id}/edit#project-edit-guide", status_code=303)


def card_response(request: Request, conn, project_id: int, form: dict):
    if not is_htmx(request):
        return back(form, "/projects")
    card = views.project_card(conn, project_id)
    if card is None:
        return fragment(request, "partials/empty.html")
    return fragment(request, "partials/project_card.html", c=card)


def project_edit_response(request, conn, project_id, form, section, saved, error=None, extra=None):
    edit_url = f"/projects/{project_id}/edit"
    if form.get("next") != edit_url:
        if error is not None:
            return failed(request, conn, error, "/projects")
        return card_response(request, conn, project_id, form)
    if isinstance(error, store.NotFound):
        raise not_found()
    if error is not None:
        if not is_htmx(request):
            return failed(request, conn, error, edit_url)
        return render(request, "partials/flash.html", status=422, message=str(error), oob=False,
                      headers={"HX-Retarget": f"#project-{section}-status", "HX-Reswap": "innerHTML"})
    if not is_htmx(request):
        return back(form, edit_url)
    card = views.project_card(conn, project_id)
    if card is None:
        raise not_found()
    return fragment(request, f"partials/project_edit_{section}.html", c=card, p=card["project"], saved=saved,
                    **(extra or {}))


@router.post("/projects/{project_id}")
def project_rename(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.update_project(conn, project_id, form.get("name", ""))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "name", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "name", "Project name saved.")


@router.post("/projects/{project_id}/delete")
def project_delete(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.delete_project(conn, project_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, "/projects")
    return card_response(request, conn, project_id, form)


@router.post("/projects/{project_id}/repos")
def repo_add(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    paths = form.get("repo") or [""]
    labels = form.get("label") or [""]
    try:
        store.add_repo(conn, project_id, paths[-1], labels[-1])
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "repos", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "repos", "Repository added.")


@router.post("/repos/{repo_id}/label")
def repo_label(request: Request, repo_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    repo = queries.repo_row(conn, repo_id)
    if repo is None:
        raise not_found()
    labels = form.get("label") or [""]
    notes = form.get("note")
    try:
        with db.tx(conn):
            store.set_repo_label(conn, repo_id, labels[-1])
            if notes is not None:
                store.set_repo_note(conn, repo_id, notes[-1])
    except store.Invalid as exc:
        return project_edit_response(request, conn, repo["project_id"], form, "repos", None, error=exc)
    return project_edit_response(request, conn, repo["project_id"], form, "repos",
                                 "Repository label saved." if notes is None else "Repository saved.")


@router.post("/repos/{repo_id}/delete")
def repo_remove(request: Request, repo_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    repo = queries.repo_row(conn, repo_id)
    if repo is None:
        raise not_found()
    try:
        store.remove_repo(conn, repo_id)
    except store.Invalid as exc:
        return project_edit_response(request, conn, repo["project_id"], form, "repos", None, error=exc)
    return project_edit_response(request, conn, repo["project_id"], form, "repos", "Repository removed from the project.")


# ------------------------------------------------------------------ tasks


# The dollar budget is not offered: runs use the Claude subscription, whose
# usage limits apply instead. The column stays for existing databases.
TASK_FORM_FIELDS = ("project_id", "repo_id", "title", "prompt", "schedule", "model",
                    "allowed_tools", "timeout_sec", "permission_mode")


def task_fields(form: dict, kind: str) -> dict:
    fields = {k: form.get(k, "") for k in TASK_FORM_FIELDS}
    # Only forms that show these fields change them (the board dialog has no
    # browser sticker; an older form has no agent picker).
    if "assignee_id" in form:
        fields["assignee_id"] = form["assignee_id"]
    elif "agent_id" in form:
        fields["agent_id"] = form["agent_id"]
    if "reviewer_id" in form:
        fields["reviewer_id"] = form["reviewer_id"]
    # "" is the project's way; only forms that show the choice send it
    if "delivery" in form:
        fields["delivery"] = form["delivery"] or None
    if "permission_mode" in form:
        fields["use_browser"] = "browser" in (form.get("tool_preset") or [])
    # The checkbox is shown with the repository picker (a project with several folders).
    if "repo_scope" in form:
        fields["repo_only"] = form.get("repo_only") == "1"
    try:
        fields["project_id"] = int(fields["project_id"])
    except (TypeError, ValueError):
        fields["project_id"] = None
    if kind == "once":
        fields["schedule"] = None
    # Stickers and the typed list are one allow-list in the database.
    fields["allowed_tools"] = access.join(form.get("tool_preset") or [], fields["allowed_tools"])
    # Priority and due date: only forms that show them (not the board dialog).
    if "priority" in form:
        fields["priority"] = form["priority"]
    if "due" in form:
        fields["due_at"] = form["due"]
    return fields


# What the form shows again as typed when it comes back with an error.
PLAN_FORM_FIELDS = ("priority", "due", "parent", "depends_on", "is_epic")


def typed(form: dict) -> dict:
    return {k: form.get(k, "") for k in PLAN_FORM_FIELDS}


def parent_of(conn, form: dict, project_id: int | None = None) -> int | None:
    """The parent task picked in the form (a ref like LAND-12, or a bare
    number in the task's project), if any."""
    text = (form.get("parent") or "").strip()
    return store.task_id_by_ref(conn, text, "parent_id", project_id) if text else None


@router.post("/tasks")
def task_create(request: Request, form: dict = Depends(form_data), files: list = Depends(uploads),
                conn=Depends(get_conn)):
    kind = "once" if form.get("kind") == "once" else "recurring"
    fields = task_fields(form, kind)
    start_active = kind == "once" and form.get("start_active") == "1"
    # The column a one-off task starts in: To do (the queue) unless the form
    # asks for Backlog or, with start_active, In progress.
    column = "in_progress" if start_active else ("backlog" if form.get("column") == "backlog" else "todo")
    from_board = kind == "once" and is_htmx(request) and form.get("ctx") == "list"
    if from_board and not (fields["prompt"] or "").strip():
        fields["prompt"] = fields["title"]
    try:
        if fields["project_id"] is None:
            raise store.Invalid("choose a project", "project_id")
        if kind == "recurring" and not (fields["schedule"] or "").strip():
            raise store.Invalid("a recurring task needs a schedule", "schedule")
        store.check_uploads(files)
        with db.tx(conn):
            if kind == "once":
                fields["parent_id"] = parent_of(conn, form, fields["project_id"])
                fields["depends_on"] = store.task_ids_by_refs(
                    conn, form.get("depends_on"), "depends_on", fields["project_id"])
            task_id = store.create_task(conn, **fields, status=column)
            if kind == "once" and form.get("is_epic") == "1":
                plans.set_epic(conn, task_id, True)
            for name, data in files:
                store.add_attachment(conn, task_id, name, data)
            task = store.get_task(conn, task_id)
            if start_active and actors.task_human(conn, task) is None:
                # In progress means someone works on it: its agent starts now,
                # like Run (the queue only takes To do). No agent: nothing is saved.
                # A person's task simply starts In progress: nothing runs it.
                store.require_agent(conn, task)
                store.check_dependencies(conn, task)
                store.queue_dispatch(conn, task, resume=False)
    except store.Invalid as exc:
        if from_board:
            return render(request, "partials/flash.html", status=422, message=str(exc), oob=False,
                          headers={"HX-Retarget": "#task-dialog-error", "HX-Reswap": "innerHTML"})
        return task_form_page(request, conn, kind=kind,
                              form={**fields, **typed(form), "start_active": start_active, "start_status": column},
                              errors={exc.field or "_": str(exc)}, task=None, status=422)
    if from_board:
        return task_response(request, conn, task_id, form, "/tasks")
    # A subtask made from its parent's page returns there: the list of subtasks is the result.
    return RedirectResponse(f"/tasks/{fields.get('parent_id') or task_id}", status_code=303)


@router.post("/tasks/{task_id}")
def task_update(request: Request, task_id: int, form: dict = Depends(form_data),
                files: list = Depends(uploads), conn=Depends(get_conn)):
    task = queries.task_row(conn, task_id)
    if task is None:
        raise not_found()
    fields = task_fields(form, task["kind"])
    if task["kind"] == "once":
        fields.pop("schedule")
    try:
        if fields["project_id"] is None:
            raise store.Invalid("choose a project", "project_id")
        if "parent" in form and task["kind"] == "once":
            fields["parent_id"] = parent_of(conn, form, fields["project_id"])
        if "due_at" in fields and task["due_at"] and (fields["due_at"] or "").strip() == due_input(task["due_at"]):
            fields["due_at"] = task["due_at"]  # the form shows the date only: a time set elsewhere stays
        store.check_uploads(files, store.attachment_count(conn, task_id))  # before the task is saved, not after
        store.update_task(conn, task_id, **fields)
        with db.tx(conn):
            for name, data in files:
                store.add_attachment(conn, task_id, name, data)
    except store.Invalid as exc:
        return task_form_page(request, conn, kind=task["kind"], form={**fields, **typed(form)},
                              errors={exc.field or "_": str(exc)}, task=task, status=422)
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/delete")
def task_delete(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    task = queries.task_kind(conn, task_id)
    if task is None:
        raise not_found()
    target = "/recurring" if task["kind"] == "recurring" else "/tasks"
    try:
        store.delete_task(conn, task_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    if is_htmx(request):
        return redirect_htmx(target)
    return RedirectResponse(target, status_code=303)


def task_response(request: Request, conn, task_id: int, form: dict, default_back: str):
    """The fragment that replaces the control the action came from."""
    if not is_htmx(request):
        return back(form, default_back)
    where = form.get("ctx")
    if where == "row":
        row = views.recurring_one(conn, task_id)
        return fragment(request, "partials/recurring_row.html", row=row)
    if where == "list":
        ctx = tasks_ctx(conn, form.get("project") or None, form.get("top") or None)
        return fragment(request, "partials/task_board.html", oob=True, v=task_board_version(request, ctx), **ctx)
    if where == "home":
        run = queries.active_run_id(conn, task_id)
        return fragment(request, "partials/home_queued.html", run=run)
    detail = views.task_detail(conn, task_id)
    if where == "status":
        return fragment(request, "partials/status_form.html", d=detail)
    if where == "enabled":
        return fragment(request, "partials/enabled_form.html", d=detail, ctx="enabled")
    return fragment(request, "partials/runbox.html", d=detail, v="")


@router.post("/tasks/{task_id}/continue")
def task_continue(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The next step as a new task for the chosen agent, which gets this task's text and report."""
    try:
        new_id = store.continue_task(conn, task_id, form.get("body"), form.get("agent_id"))
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return RedirectResponse(f"/tasks/{new_id}", status_code=303)


@router.post("/tasks/{task_id}/deps")
def dependency_add(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The task waits for another one (`depends_on`: its ref, like LAND-12)."""
    try:
        task = store.get_task(conn, task_id)
        store.add_dependency(conn, task_id, store.task_id_by_ref(
            conn, form.get("depends_on"), "depends_on", task["project_id"]))
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return plan_response(request, conn, task_id)


@router.post("/tasks/{task_id}/deps/{depends_on_id}/delete")
def dependency_remove(request: Request, task_id: int, depends_on_id: int, form: dict = Depends(form_data),
                      conn=Depends(get_conn)):
    try:
        store.remove_dependency(conn, task_id, depends_on_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return plan_response(request, conn, task_id)


def plan_response(request: Request, conn, task_id: int):
    """The Dependencies card again (htmx), or back to the task page."""
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    return fragment(request, "partials/task_deps.html", d=views.task_detail(conn, task_id))


@router.post("/tasks/{task_id}/enabled")
def task_enabled(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.set_enabled(conn, task_id, form.get("enabled") == "1")
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return task_response(request, conn, task_id, form, f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/status")
def task_status(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """A person moves a card (or picks a status on the task page).

    * To do queues the task for an agent: the scheduler takes it on its next
      tick (see taskqueue.py); To do -> Backlog takes it out of the queue.
    * In progress means someone works on it, so the task's agent starts at
      once, like Run, outside the queue: from Backlog or To do a new agent,
      from Review the agent that worked on it continues its session with the
      notes written since its run. A task with an active run does not move;
      a task without an agent does not move either ("Choose an agent...").
    * Review, Done and Canceled start nothing. Done is refused for a task
      whose changes were never merged, or, for a subtask of a pull request
      epic, taken as Accept (store.guard_done): the message says which. On
      the task page the page reloads to show the merge queue; elsewhere the
      message shows and the card stays where it was."""
    try:
        status = form.get("status", "")
        if "from_status" in form:
            store.move_task(conn, task_id, form["from_status"], status)
        else:
            store.change_status(conn, task_id, status)
    except store.Queued as exc:
        if form.get("ctx") in (None, "", "status"):
            return reload_task(request, task_id, form)
        return failed(request, conn, exc, f"/tasks/{task_id}")
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return task_response(request, conn, task_id, form, f"/tasks/{task_id}")


@router.post("/tasks/{task_id}/accept")
def changes_accept(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Accept: put the run's branch in the merge queue. No git runs here; the
    daemon merges in turn and settles conflicts with the agent (mergequeue.py).
    Why a merge then fails is shown in the Review panel (merge_problem.html)."""
    return changes_response(request, conn, task_id, form, runchanges.accept)


@router.post("/tasks/{task_id}/close-unmerged")
def changes_keep(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Close the task without merging: its changes stay on the run's branch."""
    return changes_response(request, conn, task_id, form, runchanges.keep)


@router.post("/tasks/{task_id}/stop-left-running")
def left_running_stop(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Stop the processes the task's agent left running (leftovers.py)."""
    try:
        store.get_task(conn, task_id)
    except store.NotFound:
        raise not_found() from None
    leftovers.stop(conn, task_id)
    return reload_task(request, task_id, form)


@router.post("/processes/stop")
def processes_stop(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The Stop buttons of the Processes page: one process an agent started
    (`pid`), what one task's ended runs left (`task_id`), a program no agent
    started (`own_pid`) or all of them in a folder (`own_folder`); with none
    of these, Stop all: everything ended runs left and every program no agent
    started. What belongs to a run in progress keeps going."""
    named = {key: str(form[key]) for key in ("own_pid", "own_folder", "pid", "task_id") if key in form}
    if any(not value if key == "own_folder" else not value.isdecimal() for key, value in named.items()):
        # an id that cannot be read must never mean "all of them"
        return failed(request, conn, store.Invalid("Nothing was stopped: reload the page and try again."), "/processes")
    if "own_pid" in named:
        count = leftovers.stop_own(pid=int(named["own_pid"]))
    elif "own_folder" in named:
        count = leftovers.stop_own(folder=named["own_folder"])
    elif "pid" in named:
        count = leftovers.stop_process(conn, int(named["pid"]))
    elif "task_id" in named:
        count = leftovers.stop(conn, int(named["task_id"]))
    else:
        count = leftovers.stop_all(conn) + leftovers.stop_own(everything=True)
    url = f"/processes?stopped={count}"
    return redirect_htmx(url) if is_htmx(request) else RedirectResponse(url, status_code=303)


@router.post("/tasks/{task_id}/close-empty")
def changes_close_empty(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Close a task whose run changed nothing: its worktree and branch go."""
    return changes_response(request, conn, task_id, form, runchanges.close_empty)


@router.post("/tasks/{task_id}/send-back")
def changes_send_back(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Send the task back to its agent: the run changed nothing (`reason` = empty)."""
    return changes_response(request, conn, task_id, form,
                            lambda c, t: runchanges.send_back(c, t, form.get("reason", "")))


@router.post("/tasks/{task_id}/discard")
def changes_discard(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Remove the run's worktree and branch; the task stays in Review."""
    return changes_response(request, conn, task_id, form, runchanges.discard)


@router.post("/tasks/{task_id}/revert")
def changes_revert(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Revert a merge of the task: a revert commit, made by the merge queue."""
    return changes_response(request, conn, task_id, form, mergequeue.revert)


def merge_item_response(request: Request, conn, item_id: int, form: dict, action):
    try:
        item = mergequeue.get_item(conn, item_id)
    except store.NotFound:
        raise not_found() from None
    return changes_response(request, conn, item["task_id"], form, lambda c, _task: action(c, item_id))


@router.post("/merge/{item_id}/retry")
def merge_retry(request: Request, item_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Try a failed merge again; `dirty` (commit | stash) is the choice made
    for the uncommitted changes of the working copy."""
    return merge_item_response(request, conn, item_id, form,
                               lambda c, i: mergequeue.retry(c, i, form.get("dirty") or None))


@router.post("/merge/{item_id}/return")
def merge_return(request: Request, item_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Give a failed merge back to the agent, with the reason."""
    return merge_item_response(request, conn, item_id, form, mergequeue.return_to_agent)


@router.post("/merge/{item_id}/cancel")
def merge_cancel(request: Request, item_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Take a waiting merge out of the queue."""
    return merge_item_response(request, conn, item_id, form, mergequeue.cancel)


def changes_response(request: Request, conn, task_id: int, form: dict, action):
    try:
        action(conn, task_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return reload_task(request, task_id, form)


def reload_task(request: Request, task_id: int, form: dict | None = None):
    # the status, the review panel and the feed all change: reload the page
    target = local_path((form or {}).get("next"), f"/tasks/{task_id}")
    if is_htmx(request):
        return redirect_htmx(target)
    return RedirectResponse(target, status_code=303)


@router.post("/queue/hold/backlog")
def queue_hold_backlog(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The tasks that were in To do before the queue arrived go to Backlog."""
    taskqueue.hold_to_backlog(conn)
    return back(form, "/")


@router.post("/queue/hold/release")
def queue_hold_release(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Agents may take the tasks that were in To do before the queue arrived."""
    taskqueue.release_hold(conn)
    return back(form, "/")


@router.post("/limit/continue")
def limit_continue(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """"Continue now" on Home and the task page: the usage limit is over (it
    reset earlier, or the account was switched). The queue goes on, and the
    tasks the limit stopped continue on the next ticks, a couple at a time."""
    taskqueue.release_limit(conn)
    return back(form, "/")


@router.post("/daemon/restart")
def daemon_restart(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """"Restart when agents finish" on Home: the same flag as `vibetrack restart --wait`.
    The daemon stops taking new runs and restarts itself when the working ones have ended."""
    restart.request_soft(conn, "dashboard: restart when agents finish")
    return back(form, "/")


@router.post("/storage/clean")
def storage_clean(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """"Clean up now" on Home: the originals of every closed task's attachments go now."""
    housekeeping.clean_attachments(conn, everything=True)
    if is_htmx(request):
        return redirect_htmx(local_path(form.get("next"), "/"))
    return back(form, "/")


@router.post("/tasks/{task_id}/run")
def task_run(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.run_now(conn, task_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return task_response(request, conn, task_id, form, f"/tasks/{task_id}")


@router.post("/runs/{run_id}/cancel")
def run_cancel(request: Request, run_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The Stop button of a queued or running run (see `runner.cancel_run`).
    The run page reloads; the run box on the task page is answered in place."""
    try:
        runner.cancel_run(conn, run_id, request.app.state.registry)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/runs/{run_id}")
    task_id = queries.run_task_id(conn, run_id)
    if form.get("ctx") == "runbox":
        return task_response(request, conn, task_id, form, f"/tasks/{task_id}")
    if is_htmx(request):
        return redirect_htmx(local_path(form.get("next"), f"/runs/{run_id}"))
    return back(form, f"/runs/{run_id}")


def attachments_response(request: Request, conn, task_id: int):
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    return fragment(request, "partials/task_attachments.html", d=views.task_detail(conn, task_id))


@router.post("/tasks/{task_id}/attachments")
def attachment_add(request: Request, task_id: int, form: dict = Depends(form_data),
                   files: list = Depends(uploads), conn=Depends(get_conn)):
    try:
        if not files:
            raise store.Invalid("choose a file to attach", "files")
        with db.tx(conn):
            for name, data in files:
                store.add_attachment(conn, task_id, name, data)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    return attachments_response(request, conn, task_id)


@router.post("/attachments/{attachment_id}/delete")
def attachment_delete(request: Request, attachment_id: int, form: dict = Depends(form_data),
                      conn=Depends(get_conn)):
    try:
        task_id = store.delete_attachment(conn, attachment_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, "/tasks")
    return attachments_response(request, conn, task_id)


@router.post("/tasks/{task_id}/comments")
def comment_add(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """`send` is the button pressed: "note" (just a comment, nothing runs),
    "agent" (the comment goes to the agent, which continues: Back to In
    Progress, Send to agent), "handover" (the task goes to the agent picked
    in `handover_to`, which gets the comment: see `store.hand_over`) or
    "reopen" (a closed task back to In progress, sending the comment if there
    is one); "go" answers a Blocked task with `store.GO_AHEAD`."""
    send = form.get("send") or "note"
    actor_id = current_actor_id(request)  # the logged-in user's person
    try:
        if send in ("approve", "changes") or (send == "agent" and review_state(conn, task_id)):
            # in Review the reply is the reviewer's verdict (see store.submit_review)
            store.submit_review(conn, task_id, reviews.APPROVE if send == "approve" else reviews.REQUEST_CHANGES,
                                form.get("body", ""), reviewer_id=actor_id)
        elif send == "go":  # the Blocked panel's "Yes, go ahead": a reply nobody has to type
            store.send_to_agent(conn, task_id, form.get("body", "").strip() or store.GO_AHEAD, actor_id)
        elif send == "agent":
            store.send_to_agent(conn, task_id, form.get("body", ""), actor_id)
        elif send == "handover":
            store.hand_over(conn, task_id, form.get("handover_to"), form.get("body", ""), actor_id)
        elif send == "reopen":
            store.reopen(conn, task_id, form.get("body", ""), actor_id)
        else:
            store.add_comment(conn, task_id, form.get("body", ""), actor_id or actors.owner_id(conn))
    except store.Queued:
        return reload_task(request, task_id)  # approved: its changes went to the merge queue (see the feed)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    if send in ("agent", "go", "handover", "reopen", "approve", "changes"):
        # Status, run box and the review panel all change: reload the page.
        if is_htmx(request):
            return redirect_htmx(f"/tasks/{task_id}")
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    detail = views.task_detail(conn, task_id)
    return fragment(request, "partials/feed_after_comment.html", d=detail,
                    feed=views.feed(conn, task_id), v="")


def review_state(conn, task_id: int) -> bool:
    return queries.in_review(conn, task_id)


@router.post("/tasks/{task_id}/review")
def task_review(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The reviewer's verdict from the task page: `verdict` approve (the task
    is done) or request_changes (`body` goes back to the assignee)."""
    try:
        store.submit_review(conn, task_id, form.get("verdict", ""), form.get("body", ""),
                            reviewer_id=current_actor_id(request))
    except store.Queued:
        pass  # approved: its changes went to the merge queue instead (the feed says so)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    if is_htmx(request):
        return redirect_htmx(f"/tasks/{task_id}")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/reviewer")
def task_reviewer(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.set_task_reviewer(conn, task_id, form.get("reviewer_id"))
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    if not is_htmx(request):
        return back(form, f"/tasks/{task_id}")
    return fragment(request, "partials/task_reviewer.html", d=views.task_detail(conn, task_id))


@router.post("/projects/{project_id}/reviewer")
def project_reviewer(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.set_project_reviewer(conn, project_id, form.get("reviewer_id"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "reviewer", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "reviewer", "Reviewer saved.")


@router.post("/tasks/{task_id}/agent")
def task_agent(request: Request, task_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        if "assignee_id" in form:
            store.set_task_assignee(conn, task_id, form.get("assignee_id"))
        else:
            store.set_task_agent(conn, task_id, form.get("agent_id"))
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/tasks/{task_id}")
    if not is_htmx(request):
        return back(form, f"/tasks/{task_id}")
    return fragment(request, "partials/task_agent.html", d=views.task_detail(conn, task_id))


@router.post("/projects/{project_id}/agent")
def project_agent(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.set_project_agent(conn, project_id, form.get("agent_id"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "agent", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "agent", "Default agent saved.")


@router.post("/projects/{project_id}/brief")
def project_brief(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.set_project_brief(conn, project_id, form.get("brief"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "brief", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "brief", "Description saved.")


@router.post("/projects/{project_id}/trust")
def project_trust(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """What the project's agents may do without asking (see trust.py)."""
    try:
        store.set_project_trust(conn, project_id, form.get("trust"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "trust", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "trust", "Saved: the next run of this project uses it.")


@router.post("/runs/{run_id}/allow")
def run_allow_refused(request: Request, run_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The owner allows what the run was refused for its whole project; a
    Blocked task goes back to its agent (see store.allow_refused)."""
    try:
        store.allow_refused(conn, run_id, current_actor_id(request))
    except store.NotFound:
        raise not_found() from None
    except store.Invalid as exc:
        return failed(request, conn, exc, form.get("next") or f"/runs/{run_id}")
    return back(form, f"/runs/{run_id}")


GUIDE_ACTIONS = {
    # what the owner did -> (the store call, what the panel says after)
    "write": (lambda conn, pid, form: guide.start(conn, pid, form.get("request")), None),
    "stop": (lambda conn, pid, form: guide.stop(conn, pid), "Stopped."),
    "approve": (lambda conn, pid, form: guide.approve(conn, pid), "Guide approved: every run of this project gets it."),
    "discard": (lambda conn, pid, form: guide.discard(conn, pid), "Draft discarded."),
    "save": (lambda conn, pid, form: guide.save(conn, pid, form.get("body")), "Guide saved: every run of this project gets it."),
    "remove": (lambda conn, pid, form: guide.remove(conn, pid), "Guide removed. Runs get your description instead."),
}


@router.post("/projects/{project_id}/guide/{action}")
def project_guide(request: Request, project_id: int, action: str, form: dict = Depends(form_data),
                  conn=Depends(get_conn)):
    """The project guide (see guide.py): Claude writes a draft, the owner
    approves, edits or drops it."""
    if action not in GUIDE_ACTIONS:
        raise not_found()
    act, saved = GUIDE_ACTIONS[action]
    try:
        act(conn, project_id, form)
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "guide", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "guide", saved)


def logo_response(request: Request, conn, project_id: int, saved: str | None = None,
                  error: store.Invalid | None = None):
    """The General panel again (its header shows the logo too), or the error
    under the logo field."""
    edit_url = f"/projects/{project_id}/edit"
    if isinstance(error, store.NotFound):
        raise not_found()
    if error is not None:
        if not is_htmx(request):
            return failed(request, conn, error, edit_url)
        return render(request, "partials/flash.html", status=422, message=str(error), oob=False,
                      headers={"HX-Retarget": "#project-logo-status", "HX-Reswap": "innerHTML"})
    if not is_htmx(request):
        return RedirectResponse(edit_url, status_code=303)
    card = views.project_card(conn, project_id)
    if card is None:
        raise not_found()
    return fragment(request, "partials/project_edit_name.html", c=card, p=card["project"], logo_saved=saved)


@router.post("/projects/{project_id}/escalate")
def project_escalate(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Who hears about the project's blocked tasks when their agent names nobody."""
    try:
        store.set_project_escalation(conn, project_id, form.get("escalate_to"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "escalate", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "escalate", "Escalation saved.")


@router.post("/projects/{project_id}/logo")
def project_logo(request: Request, project_id: int, form: dict = Depends(form_data),
                 files: list = Depends(uploads), conn=Depends(get_conn)):
    try:
        store.set_project_logo(conn, project_id, files[0][1] if files else b"")
    except store.Invalid as exc:
        return logo_response(request, conn, project_id, error=exc)
    return logo_response(request, conn, project_id, saved="Logo saved.")


@router.post("/projects/{project_id}/logo/delete")
def project_logo_delete(request: Request, project_id: int, form: dict = Depends(form_data),
                        conn=Depends(get_conn)):
    try:
        store.clear_project_logo(conn, project_id)
    except store.Invalid as exc:
        return logo_response(request, conn, project_id, error=exc)
    return logo_response(request, conn, project_id, saved="Logo removed.")


@router.post("/projects/{project_id}/git")
def project_git(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    # An unchecked box sends nothing, so only an explicit "1" turns it on.
    allowed = form.get("allow_no_git") == "1"
    try:
        store.set_project_allow_no_git(conn, project_id, allowed)
    except store.NotFound as exc:
        return project_edit_response(request, conn, project_id, form, "git", None, error=exc)
    saved = "Runs in folders without git are allowed." if allowed else "Runs in folders without git are refused."
    return project_edit_response(request, conn, project_id, form, "git", saved)


@router.post("/projects/{project_id}/merge")
def project_merge(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The project's check command and whether finished work merges by itself."""
    try:
        store.set_project_merge(conn, project_id, form.get("check_command"), form.get("auto_merge", ""))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "merge", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "merge", "Merge settings saved.")


@router.post("/projects/{project_id}/timeout")
def project_timeout(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The project's time limit of a run, in minutes (store.set_project_timeout)."""
    try:
        store.set_project_timeout(conn, project_id, form.get("run_timeout", ""))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "timeout", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "timeout", "Time limit saved.")


def delivery_ctx(conn, project_id: int, readiness: dict | None = None) -> dict:
    return {"dv": views.delivery_view(conn, project_id, readiness)}


@router.post("/projects/{project_id}/delivery")
def project_delivery(request: Request, project_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """How the project's finished work leaves VibeTrack: merged here, or a pull request."""
    try:
        # the panel always sends "How to check" (an unchecked box sends nothing): the two are saved with it
        verify = form.get("verify_deploy", "0") if "verify_how" in form else None
        store.set_project_delivery(conn, project_id, form.get("delivery", ""), form.get("pr_base"), verify,
                                   form.get("verify_how"))
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "delivery", None, error=exc)
    saved = ("Saved. Finished work now goes to a pull or merge request." if form.get("delivery") == "pr"
             else "Saved. Finished work is merged here, as before.")
    return project_edit_response(request, conn, project_id, form, "delivery", saved,
                                 extra=delivery_ctx(conn, project_id))


@router.post("/projects/{project_id}/delivery/check")
def project_delivery_check(request: Request, project_id: int, form: dict = Depends(form_data),
                           conn=Depends(get_conn)):
    """Test the connections the project's repositories need (the only place a
    page of the project goes to the network, and only on this click)."""
    try:
        found = delivery.check_readiness(conn, project_id)
    except store.Invalid as exc:
        return project_edit_response(request, conn, project_id, form, "delivery", None, error=exc)
    return project_edit_response(request, conn, project_id, form, "delivery", "Connection checked.",
                                 extra=delivery_ctx(conn, project_id, found))


@router.post("/claude/check")
def claude_check(form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Ask Claude Code again whether it is installed and signed in (the banner's button)."""
    claudecheck.check(conn)
    return back(form, "/")


@router.post("/claude/setup")
def claude_setup(form: dict = Depends(form_data), conn=Depends(get_conn)):
    """The banner's main button: install Claude Code, or sign in to it (claudesetup)."""
    claudesetup.start(conn, form.get("what", ""))
    return back(form, "/")


@router.post("/folders/choose")
def folder_choose():
    """Open the Mac's own folder dialog and answer with the chosen path:
    {"path": "/Users/me/site"}, {"path": null} when cancelled, and
    {"unavailable": true} where there is no such dialog."""
    try:
        return {"path": folders.choose()}
    except folders.NoDialog:
        return {"unavailable": True}


@router.post("/pull-requests/{pr_id}/retry")
def pull_request_retry(request: Request, pr_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Try a failed delivery again; the daemon pushes on its next pass."""
    try:
        row = delivery.retry(conn, pr_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, local_path(form.get("next"), "/"))
    task = queries.task_row(conn, row["task_id"])
    if not is_htmx(request) or task is None:
        return back(form, f"/tasks/{row['task_id']}")
    return fragment(request, "partials/pull_request.html", t=task, pr=delivery.for_task(conn, row["task_id"]),
                    way=delivery.way(conn, task), mrs=delivery.merge_request_tasks(conn, task), v="")


# ---------------------------------------------------------------- servers


SERVER_FIELDS = ("kind", "kubeconfig", "namespace", "name", "note", "how", "address", "port", "key", "source", "env",
                 "tunnels")


def server_args(form: dict) -> dict:
    """The server's fields; a pasted `ssh` command fills those left empty
    (the page does it as it is pasted, this is for a page without scripts)."""
    if (form.get("command") or "").strip() and form.get("source") != "env" and form.get("kind", "ssh") == "ssh":
        found = connstrings.parse_ssh(form["command"])
        form = {**form, "address": form.get("address") or found["address"],
                "port": form.get("port") or found["port"], "key": form.get("key") or found["key"],
                "tunnels": form.get("tunnels") or found["tunnels"]}
    return {"address": form.get("address"), "port": form.get("port"), "key": form.get("key"),
            "kind": form.get("kind"), "kubeconfig": form.get("kubeconfig"), "namespace": form.get("namespace"),
            "source": form.get("source"), "env": form.get("env"), "tunnels": form.get("tunnels")}


def server_back(form: dict) -> dict:
    """The server form as it was sent, to show it again."""
    return {**{field: form.get(field) or "" for field in SERVER_FIELDS}, "kind": form.get("kind") or "ssh",
            "may": form.get("may") or [], "project_ids": [int(v) for v in form.get("projects") or [] if str(v).isdecimal()]}


def probe_answer(request: Request, conn, found: dict, what: str, form: dict):
    """A Check from the form: a line under it (htmx), or the page again with the form as it was."""
    if is_htmx(request):
        return render(request, "partials/conn_probe.html", probe=found)
    if what == "server":
        return connections_page(request, conn, server=server_back(form), server_probe=found, add="server")
    return connections_page(request, conn, database=database_back(form), database_probe=found, add="database")


@router.post("/servers")
def server_save(request: Request, conn=Depends(get_conn), form: dict = Depends(form_lists)):
    """What agents may do on one of the owner's servers and which projects get it (servers.py)."""
    try:
        name = servers.save(conn, form.get("name"), form.get("note"), form.get("may") or [], form.get("how"),
                            form.get("projects") or [], **server_args(form))
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, server_error=exc, server=server_back(form), add="server")
    servers.check(name, conn)  # the page then says whether this Mac reaches it
    return RedirectResponse("/connections?show=servers", status_code=303)


@router.post("/servers/try")
def server_try(request: Request, conn=Depends(get_conn), form: dict = Depends(form_lists)):
    """The form's Check: reach the server as it is typed, without saving it."""
    try:
        name, item = servers.build(conn, form.get("name"), form.get("note"), form.get("may") or [], form.get("how"),
                                   form.get("projects") or [], draft=True, **server_args(form))
        found = conncheck.server(name, item, conncheck.folders(conn, item["projects"]))
    except store.Invalid as exc:
        found = {"ok": False, "error": str(exc)}
    return probe_answer(request, conn, found, "server", form)


@router.post("/servers/check")
def server_check(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        servers.check(form.get("name"), conn)
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, server_error=exc, add="server")
    return RedirectResponse("/connections?show=servers", status_code=303)


@router.post("/servers/remove")
def server_remove(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        servers.remove(form.get("name"))
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, server_error=exc, add="server")
    return RedirectResponse("/connections?show=servers", status_code=303)


DATABASE_FIELDS = ("kind", "server", "container", "host", "port", "database", "user", "secret", "note", "source", "env")


def database_back(form: dict) -> dict:
    """The database form as it was sent, without the pasted connection
    string (it may hold a password): its fields come back instead."""
    back = {"name": form.get("name") or "", **{field: form.get(field) or "" for field in DATABASE_FIELDS},
            "project_ids": [int(v) for v in form.get("projects") or [] if str(v).isdecimal()]}
    try:
        parsed = connstrings.parse_dsn(form["dsn"]) if (form.get("dsn") or "").strip() else {}
    except store.Invalid:
        parsed = {}
    for field in ("kind", "host", "port", "database", "user"):
        back[field] = back[field] or (parsed.get(field) or "")
    return back


def dsn_password(form: dict) -> str | None:
    """The password the form gives: typed in its field, else in the pasted connection string."""
    if form.get("password"):
        return form["password"]
    try:
        return connstrings.parse_dsn(form["dsn"])["password"] if (form.get("dsn") or "").strip() else None
    except store.Invalid:
        return None


@router.post("/databases")
def database_save(request: Request, conn=Depends(get_conn), form: dict = Depends(form_lists)):
    """Describe a database agents may read: where it runs and where its password is kept (servers.py)."""
    try:
        name = servers.save_database(conn, form.get("name"), projects=form.get("projects") or [], dsn=form.get("dsn"),
                                     password=form.get("password") or None,
                                     **{field: form.get(field) for field in DATABASE_FIELDS})
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, database_error=exc, database=database_back(form),
                                add="database")
    servers.check_database(conn, name)  # with the password the Keychain now keeps, if one was given
    return RedirectResponse("/connections?show=databases", status_code=303)


KEPT_PASSWORD_GOES_TO = ("kind", "host", "port", "user", "server", "container")


@router.post("/databases/try")
def database_try(request: Request, conn=Depends(get_conn), form: dict = Depends(form_lists)):
    """The form's Check: log in to the database as it is typed, without saving it."""
    try:
        _, item = servers.build_database(conn, form.get("name"), projects=form.get("projects") or [],
                                         dsn=form.get("dsn"), draft=True,
                                         **{field: form.get(field) for field in DATABASE_FIELDS})
        typed = dsn_password(form)
        item.pop("_password", None)
        if typed is None and form.get("name"):
            saved = servers.load()["databases"].get(servers.clean_name(form.get("name")))
            # the form of a database saved with one, still pointed where it was saved: a kept password never goes
            # to a host, a port or a user typed in since
            same = saved is not None and all((saved.get(k) or "") == (item.get(k) or "") for k in KEPT_PASSWORD_GOES_TO)
            if same and saved.get("keychain"):
                typed = keychain.get(servers.clean_name(form.get("name")))
        found = conncheck.database(item, conncheck.folders(conn, item["projects"]), servers.load()["servers"],
                                   password=typed)
    except store.Invalid as exc:
        found = {"ok": False, "error": str(exc), "note": None}
    return probe_answer(request, conn, found, "database", form)


@router.post("/databases/check")
def database_check(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        servers.check_database(conn, form.get("name"))
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, database_error=exc, add="database")
    return RedirectResponse("/connections?show=databases", status_code=303)


@router.post("/databases/remove")
def database_remove(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        servers.remove_database(form.get("name"))
    except store.Invalid as exc:
        return connections_page(request, conn, status=422, database_error=exc, add="database")
    return RedirectResponse("/connections?show=databases", status_code=303)


@router.post("/connections/parse")
def connection_parse(form: dict = Depends(form_data)):
    """An `ssh` command or a connection string taken apart, for the form to
    fill its fields. A password in the string is never sent back: only
    whether there was one."""
    try:
        if form.get("what") == "dsn":
            found = connstrings.parse_dsn(form.get("text"))
            found["has_password"] = found.pop("password") is not None
        else:
            found = connstrings.parse_ssh(form.get("text"))
            found["key_known"] = not found["key"] or found["key"] in servers.ssh_keys()
    except store.Invalid as exc:
        return JSONResponse({"ok": False, "error": str(exc)})
    return JSONResponse({"ok": True, **found})


# ------------------------------------------------------------ connections


def connections_response(request: Request, conn, saved: str | None = None, error: store.Invalid | None = None,
                         form: dict | None = None, reset: bool = False):
    """The Connections section again after an action; an error shows under the form.
    The token is never part of what comes back, whatever went wrong."""
    if error is not None and not is_htmx(request):
        return connections_page(request, conn, form={"host": (form or {}).get("host", ""),
                                                     "kind": (form or {}).get("kind", "")},
                                error=error, status=422)
    if error is not None:
        return render(request, "partials/flash.html", status=422, message=str(error), oob=False,
                      headers={"HX-Retarget": "#connections-status", "HX-Reswap": "innerHTML"})
    if not is_htmx(request):
        return RedirectResponse("/connections", status_code=303)
    ctx = views.connections_ctx(conn)
    html = render_text(request, "partials/connections_list.html", **ctx, saved=saved)
    if reset:
        # the form comes back empty: the pasted token does not stay in the page
        html += render_text(request, "partials/connections_form.html", **ctx, oob=True, form={}, error=None)
    return HTMLResponse(html + render_text(request, "partials/flash.html", message=None, oob=True))


@router.post("/connections")
def connection_save(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Keep a token for a host, then test it right away so the page says whether it works."""
    try:
        host = connections.save(form.get("host"), form.get("kind"), form.get("token"))
    except store.Invalid as exc:
        return connections_response(request, conn, error=exc, form=form)
    found = connections.check(host)
    saved = (f"Connected to {host} as @{found['login']}." if found["ok"] and found["login"]
             else f"Saved the token for {host}, but it does not work yet: {found['error'] or 'the host did not answer'}")
    return connections_response(request, conn, saved=saved, reset=True)


@router.post("/connections/check")
def connection_check(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        found = connections.check(form.get("host"))
    except store.Invalid as exc:
        return connections_response(request, conn, error=exc, form=form)
    return connections_response(request, conn, saved=(
        f"Connected to {found['host']} as @{found['login']}." if found["ok"] and found["login"]
        else f"{found['host']}: {found['error'] or 'the host did not answer'}"))


@router.post("/connections/remove")
def connection_remove(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        connections.remove(form.get("host"))
    except store.Invalid as exc:
        return connections_response(request, conn, error=exc, form=form)
    return connections_response(request, conn, saved="Token removed.")


# ----------------------------------------------------------------- agents


from vibetrack.web import agent_routes  # noqa: E402  (the agent form and its stickers)


@router.post("/agents")
def agent_create(request: Request, form: dict = Depends(form_data),
                 skills: list = Depends(agent_routes.skill_list), conn=Depends(get_conn)):
    fields = agent_routes.fields_from_form(form, skills)
    source = (form.get("source") or "").strip()
    try:
        agent_id = store.create_agent(conn, **fields, source=source or None)
    except store.Invalid as exc:
        return agent_routes.form_page(request, conn, form={**fields, "source": source},
                                      errors={exc.field or "_": str(exc)}, agent=None, status=422)
    return RedirectResponse(f"/agents#agent-{agent_id}", status_code=303)


@router.post("/agents/{agent_id}")
def agent_update(request: Request, agent_id: int, form: dict = Depends(form_data),
                 skills: list = Depends(agent_routes.skill_list), conn=Depends(get_conn)):
    agent = agents.get(conn, agent_id)
    if agent is None:
        raise not_found()
    fields = agent_routes.fields_from_form(form, skills)
    try:
        store.update_agent(conn, agent_id, **fields)
    except store.Invalid as exc:
        return agent_routes.form_page(request, conn, form=fields, errors={exc.field or "_": str(exc)},
                                      agent=agent, status=422)
    return RedirectResponse(f"/agents#agent-{agent_id}", status_code=303)


@router.post("/agents/{agent_id}/default")
def agent_default(request: Request, agent_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.make_default_agent(conn, agent_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, "/agents")
    return back(form, f"/agents#agent-{agent_id}")


# ----------------------------------------------------------------- people


@router.post("/people")
def person_create(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """Add a person tasks can be assigned to (the People section of Agents)."""
    try:
        actor_id = store.create_person(conn, form.get("name", ""), form.get("contact", ""))
    except store.Invalid as exc:
        return failed(request, conn, exc, "/agents#people")
    return RedirectResponse(f"/agents#person-{actor_id}", status_code=303)


@router.post("/people/{actor_id}")
def person_update(request: Request, actor_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    if actors.get(conn, actor_id) is None or actors.get(conn, actor_id)["kind"] != "human":
        raise not_found()
    try:
        store.update_person(conn, actor_id, form.get("name", ""), form.get("contact", ""))
    except store.Invalid as exc:
        return failed(request, conn, exc, "/agents#people")
    return RedirectResponse(f"/agents#person-{actor_id}", status_code=303)


@router.post("/agents/{agent_id}/delete")
def agent_delete(request: Request, agent_id: int, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        store.delete_agent(conn, agent_id)
    except store.Invalid as exc:
        return failed(request, conn, exc, f"/agents/{agent_id}/edit")
    return RedirectResponse("/agents", status_code=303)
