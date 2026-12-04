"""Agent creation in one click: the role gallery, the agent form's extras
(role, rule and skill stickers, model chips) and importing Claude Code agents.

`install(app)` adds these routes in front of the older `/agents/new` and
`/agents/{id}/edit` pages so the gallery and the richer form win. Every POST
needs the per-process token, like the rest of the dashboard; a link is
fetched only on such a POST.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from vibetrack import access, actors, agent_import, agents, roles, store
from vibetrack.router import AUTO as AUTO_MODEL
from vibetrack.web import views
from vibetrack.web.app import get_conn, not_found, page, require_token, run_access_ctx

roles.builtin()  # a broken role library fails at startup, not on a click

router = APIRouter()
TOKEN = [Depends(require_token)]
MODEL_PICKS = ("", AUTO_MODEL, *agents.MODEL_ALIASES)
WARNING = ("These rules become instructions for an agent that runs unattended in your repositories. "
           "Read them before you create it.")


def install(app) -> None:
    """Include the router before the routes already on the app."""
    count = len(app.router.routes)
    app.include_router(router)
    added = app.router.routes[count:]
    del app.router.routes[count:]
    app.router.routes[0:0] = added


async def skill_list(request: Request) -> list[str]:
    form = await request.form()
    return [v for v in form.getlist("skill") if isinstance(v, str)]


async def note_list(request: Request) -> list[str]:
    form = await request.form()
    return [v for v in form.getlist("note") if isinstance(v, str)][:20]


async def plain_form(request: Request) -> dict:
    form = await request.form()
    return {k: (form.getlist(k)[-1] if isinstance(form.getlist(k)[-1], str) else "") for k in form.keys()}


# ------------------------------------------------------------ the agent form


def fields_from_form(form: dict, skills: list[str]) -> dict:
    """Agent fields from the posted form: stickers and typed tools as one
    allow-list, the model chip or the typed model, and the picked skills as
    a line of the working rules."""
    fields = {k: form.get(k, "") for k in (*store.AGENT_FIELDS, *store.AGENT_EXTRA_FIELDS)
              if k not in ("use_browser", "allowed_tools")}
    if "max_parallel" not in form:
        del fields["max_parallel"]  # a form without the field leaves the agent's value as it is
    if "escalate_to" not in form:
        del fields["escalate_to"]  # likewise: a form without the picker keeps who the agent escalates to
    if "area" not in form:
        del fields["area"]  # likewise: the direction stays as it is
    if "icon" not in form:
        del fields["icon"]  # likewise: posting from a form without the picker keeps the icon
    presets = form.get("tool_preset") or []
    if isinstance(presets, str):
        presets = [presets]
    fields["allowed_tools"] = access.join(presets, form.get("allowed_tools", ""))
    fields["use_browser"] = "browser" in presets
    pick = form.get("model_pick")
    if pick is not None and pick != "other" and pick in MODEL_PICKS:
        fields["model"] = pick
    if form.get("skills_shown") == "1":
        fields["instructions"] = roles.join_skills(fields["instructions"], skills)
    return fields


def model_pick(model: str | None) -> str:
    model = (model or "").strip()
    return model if model in MODEL_PICKS else "other"


def extras(form: dict, agent, notes: list[str] | None = None) -> dict:
    """What the agent form shows besides the plain fields."""
    picked, rules_text = roles.split_skills(form.get("instructions") or "")
    installed = roles.installed_skills()
    rule_lines = {line.strip() for line in rules_text.splitlines()}
    role = (form.get("role") or "").strip()
    titles = roles.titles()
    chips = [{"label": t, "on": t == role, "custom": False} for t in titles]
    if role and role not in titles:
        chips.append({"label": role, "on": True, "custom": True})
    source = form.get("source") or (agents.field(agent, "source") if agent is not None else None)
    return {
        "rules_text": rules_text,
        "role_chips": chips,
        "rule_groups": [{"name": name, "rules": [{"text": r, "on": r in rule_lines} for r in group]}
                        for name, group in roles.RULE_GROUPS],
        "skill_groups": roles.skill_groups(
            [{"name": s, "checked": s in picked, "missing": False} for s in installed]
            + [{"name": s, "checked": True, "missing": True} for s in picked if s not in installed],
            first=form.get("area") or None),
        "areas": [{"key": key, "label": label, "on": key == (form.get("area") or agents.DEFAULT_AREA)}
                  for key, label in agents.AREAS],
        "model_pick": model_pick(form.get("model")),
        "model_picks": [("", "Default"), (AUTO_MODEL, "Auto")] + [(m, m.capitalize()) for m in agents.MODEL_ALIASES],
        "source": agent_import.source_link(source),
        "new_source": form.get("source") or "" if agent is None else "",
        "imported": agent is None and bool(form.get("source")),
        "imported_note": agent_import.IMPORTED_NOTE,
        "notes": notes or [],
    }


def form_page(request: Request, conn, *, form: dict, errors: dict, agent, status: int = 200,
              notes: list[str] | None = None):
    return page(request, conn, "agent_form.html", status=status, nav="agents", form=form,
                errors=errors, agent=agent, run_access=run_access_ctx(form), ax=extras(form, agent, notes),
                escalate_choices=views.escalation_choices(conn, agent),
                escalate_owner=actors.owner(conn))


def blank_form(conn) -> dict:
    return {"name": "", "role": "", "color": str(len(agents.all_agents(conn)) % agents.COLORS), "icon": "",
            "model": "", "effort": "", "permission_mode": access.DEFAULT_MODE, "allowed_tools": "",
            "use_browser": 1, "instructions": "", "source": "", "skip_review": 0, "area": agents.DEFAULT_AREA}


def role_form(conn, role: dict) -> dict:
    installed = roles.installed_skills()
    rules = roles.join_skills(role["instructions"], roles.matching_skills(role["skills"], installed))
    return {"name": roles.free_name(conn, role["name"]), "role": role["role"], "color": str(role["color"]),
            "icon": role["icon"] or "",
            "model": role["model"] or "", "effort": role["effort"] or "",
            "permission_mode": role["permission_mode"], "allowed_tools": role["allowed_tools"] or "",
            "use_browser": 1, "instructions": rules, "source": "", "skip_review": 0, "area": role["area"]}


def gallery_cards() -> list[dict]:
    labels = {key: label for key, label, _ in access.PRESETS}
    return [{**r, "sticker_labels": [labels[s] for s in r["stickers"]],
             "face": agents.avatar(r["name"], r["color"], r["icon"])}
            for r in roles.builtin()]


@router.get("/agents/new")
def agent_new(request: Request, role: str | None = None, blank: str | None = None, conn=Depends(get_conn)):
    if role is not None:
        chosen = roles.get(role)
        if chosen is None:
            raise not_found()
        return form_page(request, conn, form=role_form(conn, chosen), errors={}, agent=None)
    if blank:
        return form_page(request, conn, form=blank_form(conn), errors={}, agent=None)
    return page(request, conn, "agent_gallery.html", nav="agents",
                groups=agents.by_area(gallery_cards(), lambda card: card["area"]))


@router.get("/agents/{agent_id}/edit")
def agent_edit(request: Request, agent_id: int, conn=Depends(get_conn)):
    agent = agents.get(conn, agent_id)
    if agent is None:
        raise not_found()
    form = {k: ("" if agent[k] is None else agent[k]) for k in (*store.AGENT_FIELDS, *store.AGENT_EXTRA_FIELDS)}
    return form_page(request, conn, form=form, errors={}, agent=agent)


# ----------------------------------------------------------------- import


def import_page(request: Request, conn, status: int = 200, **ctx):
    ctx.setdefault("url", "")
    ctx.setdefault("error", None)
    ctx.setdefault("folder", None)
    return page(request, conn, "agent_import.html", status=status, nav="agents",
                local=[{**f, "shown": views.tilde(f["path"])} for f in agent_import.local_files(conn)],
                config_shown=views.tilde(str(roles.config_dir() / "agents")), **ctx)


def preview_page(request: Request, conn, result: dict, source_label: str, raw_text: str):
    return page(request, conn, "agent_preview.html", nav="agents", r=result, form=result["form"],
                source=agent_import.source_link(result["form"]["source"]) or {"label": source_label, "href": None},
                raw_text=raw_text, warning=WARNING, imported_note=agent_import.IMPORTED_NOTE,
                mode_label=dict((k, label) for k, label, _ in access.MODES))


@router.get("/agents/import")
def agent_import_page(request: Request, conn=Depends(get_conn)):
    return import_page(request, conn)


@router.get("/agents/import/preview")
def agent_import_preview(request: Request, path: str = "", conn=Depends(get_conn)):
    """A local agent file, only one the list offers (never an arbitrary path)."""
    found = agent_import.local_file(conn, path)
    if found is None:
        raise not_found()
    try:
        text = agent_import.read_limited(Path(found["path"]))
    except (agent_import.Refused, OSError) as exc:
        return import_page(request, conn, status=422, error=str(exc))
    shown = views.tilde(found["path"])
    result = agent_import.to_form(conn, text, Path(found["path"]).stem, shown)
    return preview_page(request, conn, result, shown, text)


@router.post("/agents/import/link", dependencies=TOKEN)
def agent_import_link(request: Request, form: dict = Depends(plain_form), conn=Depends(get_conn)):
    url = (form.get("url") or "").strip()[:2000]
    try:
        if not url:
            raise agent_import.Refused("Paste a link to a GitHub file or folder.")
        found = agent_import.fetch_link(conn, url)
    except agent_import.Refused as exc:
        return import_page(request, conn, status=422, url=url, error=str(exc))
    if found["kind"] == "folder":
        return import_page(request, conn, url=url, folder=found)
    return preview_page(request, conn, found, found["source"], found["raw_text"])


@router.post("/agents/import/use", dependencies=TOKEN)
def agent_import_use(request: Request, form: dict = Depends(plain_form), notes: list = Depends(note_list),
                     conn=Depends(get_conn)):
    """The pre-filled form for a previewed file. Nothing is saved here."""
    values = {k: form.get(k, "") for k in ("name", "role", "model", "allowed_tools", "instructions", "source")}
    values.update({"color": str(len(agents.all_agents(conn)) % agents.COLORS), "icon": "", "effort": "",
                   "permission_mode": agent_import.IMPORTED_MODE, "use_browser": 0, "skip_review": 0})
    return form_page(request, conn, form=values, errors={}, agent=None, notes=notes)


@router.get("/agents/import/use")
def agent_import_use_get():
    return RedirectResponse("/agents/import", status_code=303)
