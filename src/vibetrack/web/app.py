"""The dashboard: FastAPI app, request guards, pages and polling fragments.

A local page that can start Claude in your repositories is remote code
execution if another website, or another program on this computer, can
drive it. So every request passes `guard()`: the right Host, no cross-site
requests except plain navigations, a size limit, and the session cookie that
only `/login?t=<secret>` sets (see `session.py`). The cookie's session gives
the current user, `request.state.user` (a dict of its `users` row) and
`request.state.actor_id`; a role that may not write (`users.py`) gets 403 on
every POST. Every POST also needs an Origin or `Sec-Fetch-Site` that proves
it came from the dashboard itself, and the per-process token that only
logged-in pages carry.
"""

import hashlib
import importlib
import pkgutil
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
)
from jinja2 import DictLoader, Environment, StrictUndefined
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

import vibetrack
from vibetrack import (
    about, access, actors, agents, attachments, claudesetup, connections, db, delivery, folders, guide, leftovers,
    logos, mergequeue, paths, prhost, queries, runchanges, runfiles, servers, session, spend, store, updates,
    users,
)
from vibetrack.web import dashboard, runlog, views

HERE = Path(__file__).parent
# Allow the built-in browser's annotation overlay and its two selection cursor
# styles by content hash. All other inline style blocks remain blocked.
CSP = (
    # blob: lets the page preview a screenshot before it is uploaded
    "default-src 'self'; img-src 'self' blob:; style-src-elem 'self' "
    "'sha256-62lPaUtpvg47KrxPOXYc0Ki8fkE6PNsbY5I9DpyEwZ4=' "
    "'sha256-6ddE/BE/E7OfXOyznfBSKxo7Dfm3OMuxy0O5a2y6TqI=' "
    "'sha256-OUoShR0c3lqWNHEaHdorwfYnp/0EJHI/7QhTEUtan9w='; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
# A PDF of a run, framed by its file page only: nothing it holds may run or load.
PDF_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Another site can neither embed our responses (an attachment as an
    # image, a fragment as a script) nor keep a handle on our window.
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}
SAFE_METHODS = ("GET", "HEAD")
# Reachable without the session cookie: the login itself, the liveness probe
# and the static files (CSS, htmx, the icon), which hold nothing private.
OPEN_PATHS = ("/login", "/healthz")
OPEN_PREFIXES = ("/static/",)
# Only top-level navigations to pages may come from another site (a link to
# the dashboard); fragments and attachments never.
NO_CROSS_SITE_PREFIXES = ("/partials/", "/attachments/", "/logos/")
# The largest body accepted: two full-size attachments plus the form.
MAX_BODY = 25 * 1024 * 1024
LOGIN_HINT = "Open VibeTrack from your terminal: vibetrack open"



# ------------------------------------------------- one version of the code
# The merge queue can change VibeTrack's own files under a running daemon
# (it restarts once its agents finish, see mergequeue.py). Until then the
# pages must come from the same version as the Python that renders them: the
# templates and the static files are read into memory once, when this module
# is imported, every module of the package is imported at the start
# (`preload_code`), and a static file is served with the hash of its content
# as its ETag and `no-cache`, so a browser asks again each time and never
# mixes an old page with a newer stylesheet (the `?v=` in the templates is
# bumped by hand on top).


def read_tree(folder: Path) -> dict[str, bytes]:
    """Every file under `folder` by its path relative to it ("/" separated)."""
    found = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            found[path.relative_to(folder).as_posix()] = path.read_bytes()
    return found


TEMPLATES = {name: data.decode("utf-8") for name, data in read_tree(HERE / "templates").items()
             if name.endswith(".html")}
STATIC = read_tree(HERE / "static")
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml", ".md": "text/markdown; charset=utf-8", ".png": "image/png",
                ".woff2": "font/woff2"}


def preload_code() -> list[str]:
    """Import every module of the package now, so that one imported later
    (inside a function) is not read from files a merge changed since the
    start. Returns the names that could not be imported (an optional extra)."""
    missing = []
    for found in pkgutil.walk_packages(vibetrack.__path__, "vibetrack."):
        if found.name.endswith("__main__"):
            continue
        try:
            importlib.import_module(found.name)
        except Exception:  # noqa: BLE001 - a module that needs an optional extra
            missing.append(found.name)
    return missing


def content_disposition(name: str) -> str:
    """An attachment named `name`, any characters in it (RFC 6266)."""
    return f"attachment; filename*=utf-8''{quote(name, safe='')}"


def static_response(request: Request, name: str) -> Response:
    """A static file as it was when the code started (see TEMPLATES)."""
    data = STATIC.get(name)
    if data is None:
        raise HTTPException(status_code=404)
    tag = '"' + hashlib.sha256(data).hexdigest()[:16] + '"'
    headers = {"ETag": tag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    kind = STATIC_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")
    return Response(data, media_type=kind, headers=headers)


env = Environment(
    loader=DictLoader(TEMPLATES),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
env.filters.update(views.FILTERS)
env.globals["VERSION"] = vibetrack.__version__
env.globals["PROMPT_MAX"] = store.PROMPT_MAX


def asset(name: str) -> str:
    """`/static/<name>?v=<hash of its content>`: a new file gets a new URL by
    itself, so nobody bumps `?v=` numbers by hand (two branches bumping the
    same number was a merge conflict every time)."""
    data = STATIC.get(name)
    version = hashlib.sha256(data).hexdigest()[:10] if data is not None else vibetrack.__version__
    return f"/static/{name}?v={version}"


env.globals["asset"] = asset
env.globals.update(GROUPS=views.GROUPS, STATUS_LABELS=views.STATUS_LABELS,
                   LABEL_SUGGESTIONS=store.LABEL_SUGGESTIONS, MODEL_ALIASES=agents.MODEL_ALIASES,
                   EFFORTS=agents.EFFORTS, AGENT_COLORS=range(agents.COLORS), AGENT_COLOR_NAMES=agents.COLOR_NAMES,
                   AGENT_ICONS=agents.ICONS, AGENT_ICON_KEYS=agents.ICON_KEYS,
                   BROWSER_HINT=("Uses your real Chrome with your logins. Turn on only for tasks "
                                 "that need a website you are signed in to."))
PICK_SHOWN = 100


# ------------------------------------------------------------ plumbing


def get_conn():
    """One connection per request, closed when the request is done."""
    conn = db.connect(check_same_thread=False, tolerate=True)
    try:
        yield conn
    finally:
        conn.close()


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def base_context(request: Request) -> dict:
    return {
        "request": request,
        "token": request.app.state.token,
        "path": request.url.path,
        "user": current_user(request),
        "htmx": is_htmx(request),
        "nav": None,
        "about_update": False,
    }


def render_text(request: Request, name: str, **ctx) -> str:
    return env.get_template(name).render({**base_context(request), **ctx})


def render(request: Request, name: str, status: int = 200, headers: dict | None = None, **ctx) -> HTMLResponse:
    return HTMLResponse(render_text(request, name, **ctx), status_code=status, headers=headers)


def page(request: Request, conn, name: str, status: int = 200, **ctx) -> HTMLResponse:
    """A full page: adds the scheduler indicator state the layout needs."""
    sched = views.scheduler_state(conn)
    v_sched = digest(request, "partials/scheduler.html", sched=sched, oob=True)
    ctx.setdefault("about_update", about.has_update(conn))
    ctx.setdefault("claude", claudesetup.view(conn))
    upd = updates.banner(conn)
    v_update = digest(request, "partials/update_banner.html", upd=upd)
    return render(request, name, status=status, sched=sched, v_sched=v_sched, upd=upd, v_update=v_update, **ctx)


def digest(request: Request, name: str, **ctx) -> str:
    html = render_text(request, name, v="", **ctx)
    return hashlib.sha256(html.encode()).hexdigest()[:16]


def poll(request: Request, name: str, **ctx) -> Response:
    """A polled fragment. Its URL carries a digest of what the browser shows;
    when nothing changed the answer is 204 and htmx leaves the DOM alone, so
    polling does not reset an open dropdown or a focused control."""
    current = digest(request, name, **ctx)
    if request.query_params.get("v") == current:
        return Response(status_code=204)
    return render(request, name, v=current, **ctx)


def not_found() -> HTTPException:
    return HTTPException(status_code=404)


def qs(**params) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return ("?" + urlencode(clean)) if clean else ""


# ------------------------------------------------------------------- app


def create_app(port: int | None = None, registry=None) -> FastAPI:
    port = port or paths.web_port()
    paths.secure_home()
    session.secret()  # created now, so `vibetrack open` and the server agree
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = session.form_token()  # the same after a restart: open pages keep working
    app.state.port = port
    # The daemon's running processes, when the scheduler is in this process (see `runner.cancel_run`).
    app.state.registry = registry
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{host}" for host in hosts}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Everything here runs before any request body is read.
        # In a worker thread: it reads (and now and then writes) the database, and a
        # busy one would hold the event loop, so every page, for as long as it waits.
        response = await run_in_threadpool(refusal, request, hosts, origins)
        if response is None:
            response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        policy = CSP
        if getattr(request.state, "about_video", False):
            policy += "; frame-src https://www.youtube-nocookie.com"
        if getattr(request.state, "about_avatar", False):
            policy = policy.replace("img-src 'self' blob:", "img-src 'self' blob: https://github.com https://avatars.githubusercontent.com")
        if getattr(request.state, "pdf", False):
            policy = PDF_CSP
        elif getattr(request.state, "pdf_page", False):
            policy += "; frame-src 'self'"
        response.headers["Content-Security-Policy"] = policy
        return response

    @app.exception_handler(db.SchemaError)
    async def read_only_database(request: Request, exc: db.SchemaError):
        """A write to a database this code may not write to (a migration fails,
        older code, an agent run): say why instead of a server error. When the
        database is newer than this code, the daemon is about to restart on the
        new code (see scheduler.tick): the page waits for it and reloads."""
        if "older than the VibeTrack database" in str(exc):
            return HTMLResponse(UPDATING_PAGE, status_code=503, headers={"Retry-After": "5"})
        return PlainTextResponse(f"VibeTrack cannot save this: {exc}", status_code=503)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        # The page carries the form token and the scheduler's state: only for who is logged in
        # (a wrong address under the open /static/ is answered to anyone).
        if (exc.status_code == 404 and request.method in SAFE_METHODS and not is_htmx(request)
                and current_user(request) is not None):
            return await run_in_threadpool(not_found_page, request)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    @app.exception_handler(OverflowError)
    async def number_too_large(request: Request, exc: OverflowError):
        """An id in the address or a form too large for SQLite: there is no such row."""
        return await http_error(request, StarletteHTTPException(404, "Not Found"))

    @app.get("/login")
    def login(request: Request, t: str = "", conn=Depends(get_conn)):
        """`vibetrack open` sends the browser here with the secret, which logs
        in the owner. The answer starts a session, sets its cookie and
        redirects, so the secret does not stay in the address bar or the
        history."""
        # a one-time link from `vibetrack open`; the secret itself is still
        # accepted for links made before (`vibetrack secret --rotate` ends that)
        if not (session.use_link_token(conn, t) or session.valid_secret(t)):
            return login_needed("That login link was used or is too old. Run vibetrack open for a new one.")
        owner = users.owner(conn)
        if owner is None:
            return login_needed("There is no owner who can log in.")
        token = session.create(conn, owner["id"], request.headers.get("user-agent"))
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(session.COOKIE, token, max_age=session.COOKIE_MAX_AGE,
                            path="/", httponly=True, samesite="strict")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/static/{name:path}")
    def static_file(request: Request, name: str):
        return static_response(request, name)

    app.include_router(pages_router())
    from vibetrack.web import agent_routes  # imports web.app, so not at the top

    agent_routes.install(app)  # placed in front of the older /agents/new and edit pages
    from vibetrack.web import actions

    app.include_router(actions.router)
    from vibetrack.web import about_routes  # imports web.app, so not at the top

    app.include_router(about_routes.router)
    from vibetrack.web import update_routes  # imports web.app, so not at the top

    app.include_router(update_routes.router)
    preload_code()
    return app


def not_found_page(request: Request) -> HTMLResponse:
    conn = db.connect(tolerate=True)
    try:
        return page(request, conn, "error.html", status=404,
                    title="Not found", message="There is nothing at this address.")
    finally:
        conn.close()


def login_needed(problem: str | None = None) -> HTMLResponse:
    """What a request without the session cookie gets: no data and no token."""
    html = env.get_template("login.html").render(problem=problem, hint=LOGIN_HINT)
    return HTMLResponse(html, status_code=401, headers={"Cache-Control": "no-store"})


def is_open_path(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith(OPEN_PREFIXES)


def refusal(request: Request, hosts: set[str], origins: set[str]) -> Response | None:
    """Why a request is refused, as the response to send; None lets it through."""
    headers = request.headers
    if headers.get("host", "") not in hosts:
        # A foreign Host means DNS rebinding or a proxy: refuse outright.
        return PlainTextResponse("bad host", status_code=400)
    length = headers.get("content-length")
    if length is not None:
        if not length.isdecimal():
            return PlainTextResponse("bad Content-Length", status_code=400)
        if int(length) > MAX_BODY:
            return PlainTextResponse("request too large", status_code=413)
    elif "transfer-encoding" in headers:
        # Browsers always send a length with a form or an upload.
        return PlainTextResponse("Content-Length required", status_code=411)
    path = request.url.path
    if headers.get("sec-fetch-site") in ("cross-site", "same-site") and not cross_site_navigation(request):
        return PlainTextResponse("cross-site request refused", status_code=403)
    if is_open_path(path):
        return None
    user = session_user(request)
    if user is None:
        if request.method in SAFE_METHODS and not is_htmx(request):
            return login_needed()
        return PlainTextResponse(LOGIN_HINT, status_code=401)
    request.state.user = user
    request.state.actor_id = user["actor_id"]
    if request.method not in SAFE_METHODS:
        if not same_origin(request, origins):
            return PlainTextResponse("cross-site request refused", status_code=403)
        if not users.can(user, users.WRITE):
            return PlainTextResponse(f"your role ({user['role']}) cannot change anything", status_code=403)
    return None


def session_user(request: Request) -> dict | None:
    """The user of the request's session cookie (a dict of the `users` row),
    or None: no cookie, an unknown or expired session, a disabled user."""
    token = request.cookies.get(session.COOKIE)
    if not token:
        return None
    conn = db.connect(tolerate=True)
    try:
        row = session.lookup(conn, token)
    finally:
        conn.close()
    return dict(row) if row is not None else None


def current_user(request: Request) -> dict | None:
    """The logged-in user of a request that passed `guard()` (None on the
    open paths, where nobody is logged in)."""
    return getattr(request.state, "user", None)


def current_actor_id(request: Request) -> int | None:
    """The actor comments and actions of this request are written as."""
    return getattr(request.state, "actor_id", None)


def cross_site_navigation(request: Request) -> bool:
    """A link from another site to one of our pages, opened as the page."""
    headers = request.headers
    return (
        request.method in SAFE_METHODS
        and headers.get("sec-fetch-mode") == "navigate"
        and headers.get("sec-fetch-dest") == "document"
        and not request.url.path.startswith(NO_CROSS_SITE_PREFIXES)
    )


def same_origin(request: Request, origins: set[str]) -> bool:
    """A state-changing request must prove it comes from a dashboard page:
    an Origin header naming the dashboard, or `Sec-Fetch-Site: same-origin`
    (headers a page cannot set). Browsers send at least one of them on every
    POST; a request with neither is a script or a tool, and is refused."""
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site not in ("same-origin", "none"):
        return False
    if origin in origins:
        return True
    # With `Referrer-Policy: no-referrer` browsers send `Origin: null` even on
    # a same-origin form post. Accept it only when the browser itself vouches
    # for the request with `Sec-Fetch-Site: same-origin`; a sandboxed frame on
    # another site sends `cross-site`.
    return origin in (None, "null") and fetch_site == "same-origin"


async def require_token(request: Request) -> None:
    """POST guard: the form token (`session.form_token`), as a header (htmx) or a form field."""
    expected = request.app.state.token
    sent = request.headers.get("x-vt-token")
    if sent is None:
        form = await request.form()
        sent = form.get("_token")
    if not isinstance(sent, str) or not secrets.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="missing or wrong token; reload the page")


# ----------------------------------------------------------------- pages


# Shown while the daemon restarts on newer code (its database was upgraded by
# the new code): no template, nothing that can fail, reloads itself.
UPDATING_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5"><title>VibeTrack is updating</title>
<link rel="stylesheet" href="/static/app.css"></head>
<body><main id="main" class="wrap page-prose"><h1>VibeTrack is updating</h1>
<p>The database was upgraded by a newer VibeTrack; the scheduler restarts on the new version in a few
seconds, and agents that were working continue where they stopped. This page reloads by itself.</p>
<p class="hint">Still here after a minute? Run <code>vibetrack restart --now</code> in a terminal.</p>
</main></body></html>
"""


def pages_router():
    from fastapi import APIRouter

    router = APIRouter()

    @router.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    @router.get("/")
    def home(request: Request, conn=Depends(get_conn)):
        data = dashboard.home(conn, db.now())
        mq = mergequeue.overview(conn)
        prs = delivery.waiting_for_merge(conn)
        return page(request, conn, "home.html", nav="home", h=data, mq=mq, prs=prs,
                    v_prs=digest(request, "partials/home_pull_requests.html", prs=prs),
                    v_merge=digest(request, "partials/home_merge.html", mq=mq),
                    v_attention=digest(request, "partials/home_attention.html", attn=data["attention"]),
                    v_working=digest(request, "partials/home_working.html", live=data["working"]))

    @router.get("/usage")
    def usage_page(request: Request, saved: str | None = None, conn=Depends(get_conn)):
        return page(request, conn, "usage.html", nav="usage", u=spend.page(conn), saved=saved)

    @router.get("/processes")
    def processes_page(request: Request, stopped: int | None = None, conn=Depends(get_conn)):
        o, mine = leftovers.overview(conn, fresh=True), leftovers.own(conn)
        return page(request, conn, "processes.html", nav="processes", o=o, mine=mine, stopped=stopped,
                    v_processes=digest(request, "partials/processes_list.html", o=o, mine=mine))

    @router.get("/partials/processes")
    def processes_list(request: Request, conn=Depends(get_conn)):
        return poll(request, "partials/processes_list.html", o=leftovers.overview(conn), mine=leftovers.own(conn))

    @router.get("/partials/home/attention")
    def home_attention(request: Request, conn=Depends(get_conn)):
        attn = dashboard.attention(conn, db.now(), views.scheduler_state(conn))
        return poll(request, "partials/home_attention.html", attn=attn)

    @router.get("/partials/home/merge")
    def home_merge(request: Request, conn=Depends(get_conn)):
        return poll(request, "partials/home_merge.html", mq=mergequeue.overview(conn))

    @router.get("/partials/home/pull-requests")
    def home_pull_requests(request: Request, conn=Depends(get_conn)):
        return poll(request, "partials/home_pull_requests.html", prs=delivery.waiting_for_merge(conn))

    @router.get("/partials/home/working")
    def home_working(request: Request, conn=Depends(get_conn)):
        return poll(request, "partials/home_working.html", live=dashboard.working(conn, db.now()))

    @router.get("/recurring")
    def recurring(request: Request, project: str | None = None, conn=Depends(get_conn)):
        ctx = recurring_ctx(conn, project)
        return page(request, conn, "recurring.html", nav="recurring",
                    v=digest(request, "partials/recurring_table.html", **ctx),
                    tabs_v=digest(request, "partials/project_tabs.html", **ctx), **ctx)

    @router.get("/partials/recurring/tabs")
    def recurring_tabs(request: Request, project: str | None = None, conn=Depends(get_conn)):
        return poll(request, "partials/project_tabs.html", **recurring_ctx(conn, project))

    @router.get("/partials/recurring/switch")
    def recurring_switch(request: Request, project: str | None = None, conn=Depends(get_conn)):
        ctx = recurring_ctx(conn, project)
        return render(request, "partials/recurring_switch.html",
                      v=digest(request, "partials/recurring_table.html", **ctx),
                      tabs_v=digest(request, "partials/project_tabs.html", **ctx), **ctx)

    @router.get("/partials/recurring")
    def recurring_partial(request: Request, project: str | None = None, conn=Depends(get_conn)):
        return poll(request, "partials/recurring_table.html", **recurring_ctx(conn, project))

    @router.get("/tasks")
    def tasks(request: Request, project: str | None = None, top: str | None = None, conn=Depends(get_conn)):
        ctx = tasks_ctx(conn, project, top)
        return page(request, conn, "tasks.html", nav="tasks",
                    v=task_board_version(request, ctx),
                    tabs_v=digest(request, "partials/project_tabs.html", **ctx), **ctx)

    @router.get("/closed/{status}")
    def closed_tasks(request: Request, status: str, project: str | None = None,
                     number: int = Query(1, alias="page"), conn=Depends(get_conn)):
        """All the Done or Canceled tasks: the board only shows the latest few."""
        if status not in views.CLOSED_STATUSES:
            raise not_found()
        found = views.project_by_key(conn, project)
        closed = views.closed_list(conn, status, found["id"] if found else None, number)
        return page(request, conn, "closed.html", nav="tasks", closed=closed, project=found,
                    filter_qs=qs(project=found["key"] if found else None))

    @router.get("/partials/tasks/tabs")
    def tasks_tabs(request: Request, project: str | None = None, top: str | None = None, conn=Depends(get_conn)):
        return poll(request, "partials/project_tabs.html", **tasks_ctx(conn, project, top))

    @router.get("/partials/tasks/switch")
    def tasks_switch(request: Request, project: str | None = None, top: str | None = None,
                     conn=Depends(get_conn)):
        """Another project's board without a page load: the tab bar, plus the
        board and the New task button as out-of-band swaps."""
        ctx = tasks_ctx(conn, project, top)
        return render(request, "partials/task_switch.html",
                      v=task_board_version(request, ctx),
                      tabs_v=digest(request, "partials/project_tabs.html", **ctx), **ctx)

    @router.get("/partials/tasks/board")
    def tasks_board(request: Request, project: str | None = None, top: str | None = None, conn=Depends(get_conn)):
        return poll(request, "partials/task_board.html", **tasks_ctx(conn, project, top))

    @router.get("/partials/tasks/{status}")
    def tasks_partial(request: Request, status: str, project: str | None = None, top: str | None = None,
                      conn=Depends(get_conn)):
        if status not in views.STATUS_LABELS:
            raise not_found()
        ctx = tasks_ctx(conn, project, top)
        group = next(g for g in ctx["groups"] if g["status"] == status)
        return poll(request, "partials/task_group.html", group=group, **ctx)

    @router.get("/projects")
    def projects(request: Request, conn=Depends(get_conn)):
        return page(request, conn, "projects.html", nav="projects", cards=views.project_cards(conn))

    @router.get("/agents")
    def agents_page(request: Request, conn=Depends(get_conn)):
        return page(request, conn, "agents.html", nav="agents",
                    groups=agents.by_area(views.agent_cards(conn), lambda card: agents.field(card["agent"], "area")),
                    people=views.people_cards(conn))

    @router.get("/agents/new")
    def agent_new(request: Request, conn=Depends(get_conn)):
        form = {"name": "", "role": "", "color": str(len(agents.all_agents(conn)) % agents.COLORS),
                "model": "", "effort": "", "permission_mode": access.DEFAULT_MODE, "allowed_tools": "",
                "use_browser": 0, "instructions": "", "skip_review": 0}
        return agent_form_page(request, conn, form=form, errors={}, agent=None)

    @router.get("/agents/{agent_id}/edit")
    def agent_edit(request: Request, agent_id: int, conn=Depends(get_conn)):
        agent = agents.get(conn, agent_id)
        if agent is None:
            raise not_found()
        form = {k: ("" if agent[k] is None else agent[k]) for k in (*store.AGENT_FIELDS, *store.AGENT_EXTRA_FIELDS)}
        return agent_form_page(request, conn, form=form, errors={}, agent=agent)

    @router.get("/projects/new")
    def project_new(request: Request, conn=Depends(get_conn)):
        return page(request, conn, "project_form.html", nav="projects",
                    form={"name": "", "key": "", "repo": [], "label": [], "note": [], "brief": "",
                          "write_guide": "1"}, errors={})

    @router.get("/projects/{project_id}/edit")
    def project_edit(request: Request, project_id: int, conn=Depends(get_conn)):
        card = views.project_card(conn, project_id)
        if card is None:
            raise not_found()
        return page(request, conn, "project_edit.html", nav="projects", c=card, p=card["project"],
                    dv=views.delivery_view(conn, project_id))

    @router.get("/connections")
    def connections_index(request: Request, show: str = "", conn=Depends(get_conn)):
        """List connections first; keep old links to a prefilled form working."""
        if any(key in request.query_params for key in ("host", "kind", "server", "database", "add")):
            return RedirectResponse("/connections/new?" + urlencode(dict(request.query_params)), status_code=303)
        return connections_page(request, conn, show=show, editing=False)

    @router.get("/connections/new")
    def connection_new(request: Request, host: str = "", kind: str = "", server: str = "", database: str = "",
                         add: str = "", show: str = "", conn=Depends(get_conn)):
        """Create a connection, or prefill the form for a saved server or database."""
        host = host.strip().lower()[:100]
        known = {c["host"] for c in connections.listing(delivery.project_hosts(conn))} | set(connections.PUBLIC_HOSTS)
        if host not in known:  # a link from elsewhere must not name the host a pasted token is sent to
            host = ""
        kind = kind if kind in prhost.KINDS else (connections.kind_of(host) if host else None) or "github"
        # `server` names a saved server to change: its form comes back filled in
        chosen = next((dict(s, saved=True) for s in servers.listing(conn) if s["name"] == server), None)
        base = next((dict(d, saved=True) for d in servers.databases(conn) if d["name"] == database), None)
        add = add if add in ADD_TABS else ("server" if chosen else "database" if base else "repo")
        return connections_page(request, conn, form={"host": host, "kind": kind}, server=chosen, database=base,
                                add=add, show=show)

    @router.get("/partials/connections/howto")
    def connections_howto(request: Request, kind: str = "github", host: str = ""):
        return render(request, "partials/connections_howto.html", kind=kind if kind in prhost.KINDS else "github",
                      howto=connections.HOWTO, token_page=connections.token_page, host=host[:200])

    @router.get("/partials/project-guide/{project_id}")
    def project_guide_panel(request: Request, project_id: int, conn=Depends(get_conn)):
        """The guide panel of a project's page, polled while Claude writes."""
        card = views.project_card(conn, project_id)
        if card is None:
            raise not_found()
        return poll(request, "partials/project_edit_guide.html", c=card, p=card["project"])

    @router.get("/projects/{project_id}/guide.md")
    def project_guide_file(project_id: int, conn=Depends(get_conn)):
        """The guide in use, as a Markdown file to keep or to put in a repository."""
        found = guide.download(conn, project_id)
        if found is None:
            raise not_found()
        name, body = found
        return Response(body, media_type="text/markdown; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{name}"'})

    @router.get("/partials/key-hint")
    def key_hint(request: Request, name: str = ""):
        return render(request, "partials/key_hint.html", key=store.suggest_key(name) if name.strip() else "")

    @router.get("/partials/repo-input")
    def repo_input(request: Request):
        return render(request, "partials/repo_input.html", value="", label="", note="")

    @router.get("/partials/none")
    def nothing():
        return HTMLResponse("")

    # The folder picker. Read-only GETs behind the same Host check as every
    # page; they return directory names and paths only, inside home only.

    @router.get("/partials/picker")
    def picker(request: Request, target: str = "new", mode: str = "found"):
        return render(request, "partials/picker.html", t=pick_target(target),
                      mode="browse" if mode == "browse" else "found")

    @router.get("/partials/picker/found")
    def picker_found(request: Request, target: str = "new", q: str = ""):
        t = pick_target(target)
        scan = folders.cached_scan()
        needle = q.strip().lower()
        own = folders.own_folder()
        repos = sorted(scan["repos"], key=lambda p: p == own)  # VibeTrack's own folder goes last
        matched = [p for p in repos if needle in p.lower()] if needle else repos
        shown = [
            {"path": p, "name": Path(p).name, "parent": views.tilde(str(Path(p).parent)) + "/", "own": p == own}
            for p in matched[:PICK_SHOWN]
        ]
        return render(request, "partials/picker_found.html", t=t, q=q.strip(), shown=shown,
                      total=len(scan["repos"]), matched=len(matched), cut=scan["cut"],
                      budget=folders.SCAN_BUDGET_SEC, cap=folders.SCAN_CAP)

    @router.get("/partials/picker/browse")
    def picker_browse(request: Request, target: str = "new", path: str = ""):
        t = pick_target(target)
        try:
            listing = folders.browse(path)
        except folders.Refused as exc:
            return render(request, "partials/picker_browse.html", t=t, refused=str(exc), b=None)
        return render(request, "partials/picker_browse.html", t=t, refused=None, b=listing)

    @router.get("/partials/repo-pick")
    def repo_pick(request: Request, target: str = "new", path: str = "", label: str = ""):
        """A chosen folder, as a row of the New project form (prefilling an
        empty name and key on the first one) or in the project editor's add form."""
        t = pick_target(target)
        path = path.strip()
        if not path:
            raise not_found()
        if t != "new":
            return render(request, "partials/add_repo_form.html", p={"id": int(t)}, value=path, label=label)
        params = request.query_params
        prefill = {}
        if not any(v.strip() for v in params.getlist("repo")):
            folder = Path(path).name[:store.NAME_MAX]
            name = (params.get("name") or "").strip()
            if not name:
                prefill["name"] = folder
            if not (params.get("key") or "").strip():
                prefill["key"] = store.suggest_key(name or folder)
        return render(request, "partials/repo_pick.html", value=path, label="", note="", prefill=prefill)

    @router.get("/tasks/new")
    def task_new(request: Request, kind: str = "recurring", project: str | None = None,
                 status: str | None = None, agent: str | None = None, parent: str | None = None,
                 conn=Depends(get_conn)):
        if kind not in ("recurring", "once"):
            kind = "recurring"
        all_projects = views.projects(conn)
        # "Add subtask" on a task page: a one-off task in the parent's project
        parent_row = None
        if parent and parent.isdecimal() and len(parent) < 12:
            parent_row = queries.task_with_key(conn, int(parent), once_only=True)
        if parent_row is not None:
            kind, project = "once", parent_row["key"]
        chosen = views.project_by_key(conn, project) or (all_projects[0] if all_projects else None)
        picked = agents.get(conn, int(agent)) if agent and agent.isdecimal() and len(agent) < 12 else None
        follows = agents.for_project(conn, chosen["id"] if chosen else None)
        form = {
            "project_id": chosen["id"] if chosen else None, "repo_id": None, "title": "",
            "prompt": "", "schedule": "", "model": "", "allowed_tools": "",
            "timeout_sec": "",  # empty: the project's own limit (store.project_timeout)
            "start_active": kind == "once" and status == "in_progress",
            "start_status": "backlog" if kind == "once" and status == "backlog" else None,
            "assignee_id": (picked or follows)["actor_id"] if (picked or follows) else None,
            "agent_picked": picked is not None,
            "priority": str(parent_row["priority"]) if parent_row else str(store.DEFAULT_PRIORITY),
            "due": "", "depends_on": "",
            "parent": views.task_ref(parent_row) if parent_row else "",
        }
        return task_form_page(request, conn, kind=kind, form=form, errors={}, task=None)

    @router.get("/partials/task-lookup")
    def task_lookup(request: Request, project_id: int | None = None, q: str = "", exclude: int | None = None,
                    open_only: int = 0, conn=Depends(get_conn)):
        """Suggestions for the Parent task and Depends on fields: tasks of the
        chosen project matching what was typed (a number, a ref or part of a title)."""
        rows = store.lookup_tasks(conn, project_id, q[:80], exclude, bool(open_only)) if project_id else []
        return render(request, "partials/task_lookup.html", tasks=views.related(rows), q=q.strip())

    @router.get("/partials/repo-field")
    def repo_field(request: Request, project_id: int | None = None, conn=Depends(get_conn)):
        repos = views.repos(conn, project_id) if project_id else []
        html = render_text(request, "partials/repo_field.html", repos=repos, selected=None, only="")
        if project_id:
            # the Result choice names the project's way, so it follows the project too
            html += render_text(request, "partials/delivery_field.html", oob=True, chosen="",
                                project_way=views.project_way(conn, project_id), errors={})
        return HTMLResponse(html)

    @router.get("/logos/{name}")
    def logo_file(name: str):
        """A project logo: a PNG we drew or an SVG we rebuilt (logos.py),
        named by its content, so the browser may keep it for good."""
        path = logos.file_path(name)
        if path is None or not path.is_file():
            raise not_found()
        return FileResponse(path, media_type=logos.media_type(name),
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    @router.get("/attachments/{attachment_id}/{name}")
    def attachment_file(attachment_id: int, name: str, conn=Depends(get_conn)):
        """An attached file. Only real raster images are shown in the page;
        anything else is sent as a download, so an uploaded HTML or SVG file
        can never run in the dashboard's origin."""
        row = queries.attachment_row(conn, attachment_id)
        if row is None:
            raise not_found()
        if row["archived_at"]:
            # the original is gone; its preview (always WebP or JPEG we made) stands in
            thumb = attachments.thumb_path(row)
            if thumb is None or not thumb.is_file() or row["mime"] not in attachments.IMAGE_TYPES:
                raise not_found()
            data = thumb.read_bytes()
            return FileResponse(thumb, media_type=attachments.sniff_image(data) or "application/octet-stream")
        path = attachments.file_path(row).resolve()
        if not path.is_file() or not path.is_relative_to(attachments.root().resolve()):
            raise not_found()
        if row["mime"] in attachments.IMAGE_TYPES:
            return FileResponse(path, media_type=row["mime"])
        return FileResponse(path, media_type="application/octet-stream", filename=row["name"])

    @router.get("/tasks/{task_id}")
    def task_page(request: Request, task_id: int, conn=Depends(get_conn)):
        detail = views.task_detail(conn, task_id)
        if detail is None:
            raise not_found()
        feed = views.feed(conn, task_id)
        nav = "recurring" if detail["task"]["kind"] == "recurring" else "tasks"
        return page(
            request, conn, "task.html", nav=nav, d=detail, feed=feed,
            left_running=[] if detail["active"] else leftovers.for_task(conn, task_id),
            v_pr=digest(request, "partials/pull_request.html", t=detail["task"], pr=detail["pull_request"],
                        way=detail["delivery_way"]),
            v_feed=digest(request, "partials/feed.html", d=detail, feed=feed),
            v_runbox=digest(request, "partials/runbox.html", d=detail),
            v_composer=digest(request, "partials/composer_bar.html", d=detail),
            v_subtasks=digest(request, "partials/task_subtasks.html", d=detail),
        )

    @router.get("/partials/tasks/{task_id}/feed")
    def feed_partial(request: Request, task_id: int, limit: int = views.FEED_PAGE, conn=Depends(get_conn)):
        detail = views.task_detail(conn, task_id)
        if detail is None:
            raise not_found()
        limit = max(views.FEED_PAGE, min(limit, 1000))
        return poll(request, "partials/feed.html", d=detail, feed=views.feed(conn, task_id, limit))

    @router.get("/partials/tasks/{task_id}/composer")
    def composer_partial(request: Request, task_id: int, conn=Depends(get_conn)):
        """The composer's buttons, which follow the task (a run starts or ends)."""
        detail = views.task_detail(conn, task_id)
        if detail is None:
            raise not_found()
        return poll(request, "partials/composer_bar.html", d=detail)

    @router.get("/partials/tasks/{task_id}/subtasks")
    def subtasks_partial(request: Request, task_id: int, conn=Depends(get_conn)):
        """The subtasks list, which follows the tasks (one is added or finishes)."""
        detail = views.task_detail(conn, task_id)
        if detail is None:
            raise not_found()
        return poll(request, "partials/task_subtasks.html", d=detail)

    @router.get("/partials/tasks/{task_id}/runbox")
    def runbox_partial(request: Request, task_id: int, conn=Depends(get_conn)):
        detail = views.task_detail(conn, task_id)
        if detail is None:
            raise not_found()
        return poll(request, "partials/runbox.html", d=detail)

    @router.get("/partials/tasks/{task_id}/pull-request")
    def pull_request_partial(request: Request, task_id: int, conn=Depends(get_conn)):
        """The task's pull or merge request, polled while it is live (the stage moves by itself)."""
        task = queries.task_row(conn, task_id)
        if task is None:
            raise not_found()
        return poll(request, "partials/pull_request.html", t=task,
                    pr=delivery.for_task(conn, task_id) if task["kind"] == "once" else None,
                    way=delivery.way(conn, task), mrs=delivery.merge_request_tasks(conn, task))

    @router.get("/partials/tasks/{task_id}/merge")
    def merge_state_partial(request: Request, task_id: int, conn=Depends(get_conn)):
        """The task's place in the merge queue, polled while the queue works on it."""
        task = queries.task_row(conn, task_id)
        if task is None:
            raise not_found()
        run = runchanges.latest_run(conn, task_id)
        state = views.merge_state(conn, task_id, None)
        return poll(request, "partials/merge_state.html", t=task, m=state, branch=run["branch"] if run else "")

    @router.get("/tasks/{task_id}/edit")
    def task_edit(request: Request, task_id: int, conn=Depends(get_conn)):
        task = queries.task_row(conn, task_id)
        if task is None:
            raise not_found()
        form = {k: ("" if task[k] is None else str(task[k])) for k in (
            "project_id", "repo_id", "title", "prompt", "schedule", "model",
            "allowed_tools", "timeout_sec", "permission_mode")}
        form["project_id"], form["repo_id"] = task["project_id"], task["repo_id"]
        form["use_browser"] = task["use_browser"]
        form["repo_only"] = "1" if task["repo_only"] else ""
        follows = agents.for_task(conn, task)
        form["assignee_id"] = task["assignee_id"] or (follows["actor_id"] if follows else None)
        form["agent_picked"] = task["assignee_id"] is not None
        form["reviewer_id"] = task["reviewer_id"] or ""
        form["delivery"] = task["delivery"] or ""
        form["priority"] = str(task["priority"])
        form["due"] = due_input(task["due_at"])
        form["parent"] = store.ref_of(conn, task["parent_id"]) if task["parent_id"] else ""
        return task_form_page(request, conn, kind=task["kind"], form=form, errors={}, task=task)

    @router.get("/runs/{run_id}")
    def run_page(request: Request, run_id: int, conn=Depends(get_conn)):
        detail = views.run_detail(conn, run_id)
        if detail is None:
            raise not_found()
        log = runlog.load(detail["run"]["log_path"])
        nav = "recurring" if detail["task"]["kind"] == "recurring" else "tasks"
        return page(
            request, conn, "run.html", nav=nav, r=detail, log=log,
            v_head=digest(request, "partials/run_head.html", r=detail),
            v_log=digest(request, "partials/run_log.html", r=detail, log=log),
        )

    @router.get("/runs/{run_id}/files/{path:path}")
    def run_file_page(request: Request, run_id: int, path: str, view: str = "", conn=Depends(get_conn)):
        """A file of the run, shown in the dashboard: Markdown as a document,
        text as text, a picture, a video or a sound in the page."""
        detail = views.run_detail(conn, run_id)
        if detail is None:
            raise not_found()
        found, problem = None, None
        try:
            found = runfiles.read(conn, detail["run"], path)
        except runfiles.NotThere as exc:
            problem = str(exc)
        nav = "recurring" if detail["task"]["kind"] == "recurring" else "tasks"
        request.state.pdf_page = found is not None and found.kind == "pdf"
        return page(request, conn, "run_file.html", status=200 if found else 404, nav=nav, r=detail,
                    f=found, problem=problem, path=path, source=view == "source",
                    files=runfiles.linker(conn, detail["task"]["id"]))

    @router.get("/runs/{run_id}/raw/{path:path}")
    def run_file_raw(request: Request, run_id: int, path: str, conn=Depends(get_conn)):
        """The bytes of a picture, a video or a sound of the run, for the page
        above. Nothing else is sent as it is: an HTML or SVG file written by
        an agent can never run in the dashboard's origin."""
        run = queries.run_view(conn, run_id)
        if run is None:
            raise not_found()
        try:
            local, data, mime = runfiles.raw(conn, run, path)
        except runfiles.NotThere:
            raise not_found() from None
        if mime == "application/pdf":
            # The browser's PDF viewer shows it in the file's page; the
            # document gets no script and no other origin's frame.
            request.state.pdf = True
        if local is not None:
            return FileResponse(local, media_type=mime)
        return Response(data, media_type=mime)

    @router.get("/runs/{run_id}/download/{path:path}")
    def run_file_download(run_id: int, path: str, conn=Depends(get_conn)):
        """Any file of the run, to save: sent as an attachment, never shown."""
        run = queries.run_view(conn, run_id)
        if run is None:
            raise not_found()
        try:
            local, data, name = runfiles.download(conn, run, path)
        except runfiles.NotThere:
            raise not_found() from None
        if local is not None:
            return FileResponse(local, media_type="application/octet-stream", filename=name)
        return Response(data, media_type="application/octet-stream",
                        headers={"Content-Disposition": content_disposition(name)})

    @router.get("/partials/claude-banner")
    def claude_banner(request: Request, next: str = "/", conn=Depends(get_conn)):
        """The banner about Claude Code, polled while it is being installed or signed in."""
        back_to = next if next.startswith("/") and not next.startswith(("//", "/\\")) else "/"
        return render(request, "partials/claude_banner.html", claude=claudesetup.view(conn), claude_polled=True,
                      next_path=back_to)

    @router.get("/partials/runs/{run_id}/head")
    def run_head(request: Request, run_id: int, conn=Depends(get_conn)):
        detail = views.run_detail(conn, run_id)
        if detail is None:
            raise not_found()
        return poll(request, "partials/run_head.html", r=detail, oob=True)

    @router.get("/partials/runs/{run_id}/log")
    def run_log(request: Request, run_id: int, conn=Depends(get_conn)):
        detail = views.run_detail(conn, run_id)
        if detail is None:
            raise not_found()
        return poll(request, "partials/run_log.html", r=detail, log=runlog.load(detail["run"]["log_path"]))

    @router.get("/partials/scheduler")
    def scheduler_partial(request: Request, conn=Depends(get_conn)):
        return poll(request, "partials/scheduler.html", sched=views.scheduler_state(conn), oob=True)

    return router


# ------------------------------------------------------- shared contexts


def pick_target(value: str) -> str:
    """Where a picked folder goes: "new" (the New project form) or a project id."""
    if value == "new" or (value.isdecimal() and len(value) < 12):
        return value
    raise not_found()


def recurring_ctx(conn, project_key: str | None = None) -> dict:
    project = views.project_by_key(conn, project_key)
    rows = views.recurring(conn)
    if project:
        rows = [row for row in rows if row["task"]["project_id"] == project["id"]]
    all_projects = views.projects(conn)
    return {
        "rows": rows,
        "has_projects": bool(all_projects),
        "project": project,
        "projects": all_projects,
        "tabs": views.project_tabs(conn, "recurring"),
        "filter_qs": qs(project=project["key"] if project else None),
    }


def task_board_version(request: Request, ctx: dict) -> str:
    return digest(request, "partials/task_board.html", **ctx)


def due_input(epoch: int | None) -> str:
    """A due date as the form's date field shows it."""
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d") if epoch else ""


def tasks_ctx(conn, project_key: str | None, top: str | None = None) -> dict:
    """The board. `top` ("1"): only top-level tasks, subtasks hidden."""
    project = views.project_by_key(conn, project_key)
    top = top == "1"
    return {
        "groups": views.once_groups(conn, project["id"] if project else None, top),
        "project": project,
        "projects": views.projects(conn),
        "tabs": views.project_tabs(conn, "once"),
        "top": top,
        "filter_qs": qs(project=project["key"] if project else None, top="1" if top else None),
        # the other state of the "Top level only" switch
        "top_toggle_qs": qs(project=project["key"] if project else None, top=None if top else "1"),
        **views.agent_choices(conn),
    }


# A task's access can only restrict its agent's, so its modes read that way.
TASK_MODES = (
    ("auto", "Same as agent", "Runs with the agent's access. Tools picked below add to the agent's tools."),
    ("acceptEdits", "Edits only", "May edit files in the repository, even if the agent may do more. "
                                  "Anything else needs a sticker below."),
    ("default", "Locked", "Only the tools allowed below (here or on the agent) and the repository's "
                          "own allow rules; anything else is refused."),
)


def run_access_ctx(form: dict, modes=access.MODES) -> dict:
    checked, custom = access.split(form.get("allowed_tools"))
    return {
        "mode": form.get("permission_mode") or access.DEFAULT_MODE,
        "modes": [{"key": k, "label": label, "hint": hint} for k, label, hint in modes],
        "stickers": [{"key": k, "label": label, "checked": k in checked, "connector": k.startswith("mcp:")}
                     for k, label, _ in access.options()],
        "custom": custom,
        "browser": bool(store.flag(form.get("use_browser") or 0)),
    }


ADD_TABS = ("repo", "server", "database")
SHOW_TABS = ("all", "repos", "servers", "databases")


def connections_page(request: Request, conn, form=None, error=None, status: int = 200, server=None,
                     server_error=None, database=None, database_error=None, add: str = "repo", show: str = "all",
                     server_probe=None, database_probe=None, editing: bool = True):
    """`server` and `database` are those forms as they were sent (after an error), or the saved one being changed;
    `add` is the kind of connection the form shows, `show` the kind the list shows."""
    template = "connection_new.html" if editing else "connections.html"
    return page(request, conn, template, nav="connections", status=status, form=form or {},
                error=error, server=server or {}, server_error=server_error, database=database or {},
                database_error=database_error, add=add if add in ADD_TABS else "repo",
                show=show if show in SHOW_TABS else "all", server_probe=server_probe, database_probe=database_probe,
                **views.connections_ctx(conn))


def task_form_page(request: Request, conn, *, kind, form, errors, task, status=200, error=None):
    all_projects = views.projects(conn)
    repos = views.repos(conn, int(form["project_id"])) if form.get("project_id") else []
    nav = "recurring" if kind == "recurring" else "tasks"
    choices = views.agent_choices(conn)
    if not form.get("assignee_id"):
        # an older form (or none picked): the agent it names, else the project's
        agent = agents.get(conn, int(form["agent_id"])) if str(form.get("agent_id") or "").isdecimal() else None
        agent = agent or agents.for_project(conn, int(form["project_id"]) if form.get("project_id") else None)
        form = {**form, "assignee_id": choices["agent_actor"].get(agent["id"]) if agent else None}
    return page(request, conn, "task_form.html", status=status, nav=nav, kind=kind, form=form,
                errors=errors, task=task, projects=all_projects, repos=repos, error=error,
                project_way=views.project_way(conn, int(form["project_id"])) if form.get("project_id") else "local",
                run_access=run_access_ctx(form, TASK_MODES), **choices)


def agent_form_page(request: Request, conn, *, form, errors, agent, status=200):
    return page(request, conn, "agent_form.html", status=status, nav="agents", form=form,
                errors=errors, agent=agent, run_access=run_access_ctx(form),
                escalate_choices=views.escalation_choices(conn, agent), escalate_owner=actors.owner(conn))
