"""The About page: what VibeTrack is, who made it, the running version and
the changelog. Opening the page marks the version as seen with a POST
(GET never changes data), guarded by the same token as every other POST."""

from fastapi import APIRouter, Depends, Request, Response

from vibetrack import about
from vibetrack.web.app import get_conn, not_found, page, require_token

router = APIRouter()


def about_ctx() -> dict:
    version = about.current_version()
    releases = about.load_changelog()
    latest = next((r for r in releases if r["version"] == version), releases[0] if releases else None)
    return {
        **about.load_about(),
        "version": version,
        "latest": latest,
        "sysinfo": about.system_info(),
    }


@router.get("/about")
def about_page(request: Request, conn=Depends(get_conn)):
    ctx = about_ctx()
    video_id = about.youtube_video_id(ctx["project"]["demo_video"])
    avatar_url = about.github_avatar(ctx["contacts"])
    request.state.about_video = bool(video_id)
    request.state.about_avatar = bool(avatar_url and ctx["author"]["name"])
    from vibetrack.web.update_routes import about_status

    return page(request, conn, "about.html", nav="about", video_id=video_id, avatar_url=avatar_url,
                update_status=about_status(conn), **ctx)


@router.get("/about/releases")
def release_notes(request: Request, version: str | None = None, conn=Depends(get_conn)):
    releases = about.load_changelog()
    if version is not None:
        selected = next((release for release in releases if release["version"] == version), None)
        if selected is None:
            raise not_found()
    else:
        selected = releases[0] if releases else None
    return page(request, conn, "release_notes.html", nav="about", releases=releases, selected=selected,
                installed=about.current_version())


@router.post("/about/seen", dependencies=[Depends(require_token)])
def about_seen(conn=Depends(get_conn)):
    about.mark_seen(conn)
    return Response(status_code=204)
