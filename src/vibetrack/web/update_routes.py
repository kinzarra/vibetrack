"""The update banner's routes: the polled fragment, **Update now**, "Later"
and **Check now** on the About page (see updates.py). Every POST needs the
token; the version to install is checked against what the last check found."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from vibetrack import db, store, updates
from vibetrack.web.app import digest, get_conn, is_htmx, poll, render, require_token
from vibetrack.web.actions import failed, form_data, local_path

router = APIRouter()
BANNER = "partials/update_banner.html"


def banner_fragment(request: Request, conn) -> HTMLResponse:
    upd = updates.banner(conn)
    return render(request, BANNER, upd=upd, v=digest(request, BANNER, upd=upd))


@router.get("/partials/update")
def update_partial(request: Request, conn=Depends(get_conn)):
    upd = updates.banner(conn)
    if upd and upd["state"] == "updated":
        # The new daemon answers: reload the page for its new token, CSS and code.
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return poll(request, BANNER, upd=upd)


@router.post("/update", dependencies=[Depends(require_token)])
def update_start(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    try:
        updates.start(conn, (form.get("version") or "").strip())
    except updates.UpdateError as exc:
        return failed(request, conn, store.Invalid(str(exc)), local_path(form.get("next"), "/"))
    if is_htmx(request):
        return banner_fragment(request, conn)
    return RedirectResponse(local_path(form.get("next"), "/"), status_code=303)


@router.post("/update/dismiss", dependencies=[Depends(require_token)])
def update_dismiss(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    updates.dismiss(conn)
    if is_htmx(request):
        return banner_fragment(request, conn)
    return RedirectResponse(local_path(form.get("next"), "/"), status_code=303)


@router.post("/update/check", dependencies=[Depends(require_token)])
def update_check(request: Request, form: dict = Depends(form_data), conn=Depends(get_conn)):
    """**Check now** on the About page: ask GitHub at once (10 s at most).
    A release hidden with "Later" shows again."""
    db.delete_meta(conn, updates.DISMISSED_KEY)
    updates.check(conn, force=True)
    return RedirectResponse(local_path(form.get("next"), "/about"), status_code=303)


def about_status(conn) -> dict:
    """The Updates line on the About page."""
    state = updates.latest(conn) or {}
    return {
        "enabled": updates.enabled(),
        "checked_at": state.get("checked_at"),
        "error": state.get("error"),
        "release": updates.available(conn),
    }
