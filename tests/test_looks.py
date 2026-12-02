"""Looks: the icon an agent wears instead of its initial, and a project's
uploaded logo."""

import io
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from PIL import Image

from conftest import logged_in, plain_project

from vibetrack import agents, db, logos, roles, store
from vibetrack.web import views
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def home(tmp_path, monkeypatch):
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
def project(conn, home):
    repo = home / "repo"
    repo.mkdir()
    return plain_project(conn, "Site", "SITE", [str(repo)])


@pytest.fixture
def client(home):
    app = create_app(PORT)
    return logged_in(app, BASE), app.state.token


def other_project(conn, home) -> int:
    repo = home / "docs"
    repo.mkdir(exist_ok=True)
    return plain_project(conn, "Docs", "DOCS", [str(repo)])


def image(size=(600, 300), color=(20, 120, 220), kind="PNG") -> bytes:
    out = io.BytesIO()
    Image.new("RGBA" if kind == "PNG" else "RGB", size, color).save(out, kind)
    return out.getvalue()


# ------------------------------------------------------------------ icons


def test_the_icon_set_is_one_consistent_family():
    keys = [key for key, _, _ in agents.ICONS]
    assert len(keys) >= 24 and len(set(keys)) == len(keys)
    for key, label, markup in agents.ICONS:
        assert re.fullmatch(r"[a-z]+", key) and label and label[0].isupper()
        # inner SVG only, drawn in currentColor: the avatar's color shows through
        assert "<svg" not in markup and "script" not in markup and "style" not in markup
        assert not re.search(r"#[0-9a-fA-F]{3,6}", markup)
        svg = views.icon_svg(key)
        assert svg.startswith("<svg") and 'viewBox="0 0 24 24"' in svg and 'aria-hidden="true"' in svg
    assert views.icon_svg(None) == "" and views.icon_svg("nope") == ""


def test_an_agent_keeps_its_icon_and_unknown_ones_are_refused(conn):
    agent_id = store.create_agent(conn, "Builder", color=3, icon="rocket")
    assert agents.face(agents.get(conn, agent_id)) == {
        "name": "Builder", "initial": "B", "cls": "tag-3", "icon": "rocket"}
    store.update_agent(conn, agent_id, icon="")
    assert agents.get(conn, agent_id)["icon"] is None
    assert agents.face(agents.get(conn, agent_id))["icon"] is None
    with pytest.raises(store.Invalid) as info:
        store.update_agent(conn, agent_id, icon="<svg>")
    assert info.value.field == "icon"


def test_an_icon_removed_from_the_set_falls_back_to_the_initial():
    assert agents.avatar("Zed", 2, "retired-icon") == {"name": "Zed", "initial": "Z", "cls": "tag-2", "icon": None}
    assert agents.avatar(None, None)["name"] == "Claude"


def test_every_built_in_role_has_an_icon():
    for role in roles.builtin():
        assert role["icon"] in agents.ICON_KEYS, role["key"]


def test_the_form_offers_the_icons_and_saves_the_pick(conn, client):
    web, token = client
    form = web.get("/agents/new?blank=1").text
    assert form.count('name="icon"') == len(agents.ICONS) + 1  # every icon plus the initial
    assert 'data-look-preview' in form
    created = web.post("/agents", data={"_token": token, "name": "Scout", "color": "1", "icon": "compass",
                                        "permission_mode": "auto"}, follow_redirects=False)
    assert created.status_code == 303
    scout = store.find_agent(conn, "Scout")
    assert scout["icon"] == "compass"
    edit = web.get(f"/agents/{scout['id']}/edit").text
    assert 'value="compass" checked' in edit
    # a post without the picker (an older form) leaves the icon alone
    web.post(f"/agents/{scout['id']}", data={"_token": token, "name": "Scout", "color": "2",
                                              "permission_mode": "auto"}, follow_redirects=False)
    assert agents.get(conn, scout["id"])["icon"] == "compass"
    bad = web.post(f"/agents/{scout['id']}", data={"_token": token, "name": "Scout", "icon": "x",
                                                    "permission_mode": "auto"})
    assert bad.status_code == 422 and "pick one of the icons" in bad.text


def test_the_icon_shows_wherever_the_agent_does(conn, project, client):
    web, _ = client
    agent_id = store.create_agent(conn, "Pilot", color=5, icon="rocket")
    store.set_project_agent(conn, project, agent_id)
    pages = web.get("/agents").text + web.get("/").text
    assert pages.count("agent-face") and "has-icon" in pages
    assert agents.ICON_MARKUP["rocket"] in pages
    gallery = web.get("/agents/new").text
    assert agents.ICON_MARKUP["database"] in gallery  # the Backend role's icon


# ------------------------------------------------------------------ logos


def test_a_logo_is_redrawn_as_a_small_png(conn, project):
    name = store.set_project_logo(conn, project, image((900, 300), kind="JPEG"))
    assert logos.NAME.fullmatch(name)
    stored = Image.open(logos.file_path(name))
    assert stored.format == "PNG" and max(stored.size) == logos.SIDE and stored.size[0] > stored.size[1]
    assert store.get_project(conn, project)["logo"] == name


SVG_HEAD = b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 24 24">'


def test_an_svg_logo_is_rebuilt_without_anything_active(conn, project):
    dirty = (
        SVG_HEAD + b'<script>alert(1)</script><foreignObject><div/></foreignObject>'
        b'<image href="https://evil.example/x.png"/>'
        b'<g onclick="alert(1)" fill="red"><path d="M0 0h24v24z" style="fill:url(https://evil.example/a)"/>'
        b'<use xlink:href="#a"/><use xlink:href="https://evil.example/a.svg#b"/></g></svg>'
    )
    name = store.set_project_logo(conn, project, dirty)
    assert name.endswith(".svg") and logos.NAME.fullmatch(name)
    stored = logos.file_path(name).read_text()
    assert stored.startswith("<svg") and 'fill="red"' in stored and 'd="M0 0h24v24z"' in stored
    for gone in ("script", "foreignObject", "image", "onclick", "evil.example", "style="):
        assert gone not in stored
    assert 'xlink:href="#a"' in stored
    assert logos.media_type(name) == "image/svg+xml"


def test_an_svg_keeps_no_xml_base(conn, project):
    from vibetrack import logos
    out = logos.clean_svg(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1" xml:base="http://x.example/a.svg" '
                          b'xml:space="preserve"><path d="M0 0"/></svg>').decode()
    assert "x.example" not in out and "preserve" in out


def test_an_svg_without_a_viewbox_gets_one_from_its_size(conn, project):
    name = store.set_project_logo(conn, project, b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="48px" height="32"/>')
    stored = logos.file_path(name).read_text()
    assert 'viewBox="0 0 48 32"' in stored and "width=" not in stored


@pytest.mark.parametrize("data, message", [
    (b'<svg xmlns="http://www.w3.org/2000/svg"/>', "no size"),
    (b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1">&a;</svg>', "DOCTYPE"),
    (b'<svg viewBox="0 0 1 1"><path d="M0 0"/></svg>', "could not read"),
    (b"<svg xmlns=", "could not read"),
    (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1">' + b"<g>" * 5000 + b"</g>" * 5000 + b"</svg>", "nested too deeply"),
])
def test_an_unusable_svg_is_refused(conn, project, data, message):
    with pytest.raises(store.Invalid) as info:
        store.set_project_logo(conn, project, data)
    assert message in str(info.value)


@pytest.mark.parametrize("data, message", [
    (b"", "choose an image"),
    (b"<html><svg></svg></html>", "must be a PNG"),
    (b"\x89PNG\r\n\x1a\n" + b"broken", "could not read"),
])
def test_anything_but_a_readable_raster_image_is_refused(conn, project, data, message):
    with pytest.raises(store.Invalid) as info:
        store.set_project_logo(conn, project, data)
    assert message in str(info.value) and info.value.field == "logo"
    assert store.get_project(conn, project)["logo"] is None


def test_replacing_and_removing_a_logo_frees_its_file(conn, project, home):
    first = store.set_project_logo(conn, project, image(color=(255, 0, 0)))
    second = store.set_project_logo(conn, project, image(color=(0, 255, 0)))
    assert first != second and not logos.file_path(first).exists() and logos.file_path(second).exists()
    other = other_project(conn, home)
    assert store.set_project_logo(conn, other, image(color=(0, 255, 0))) == second  # shared content
    store.clear_project_logo(conn, project)
    assert logos.file_path(second).exists()  # the other project still uses it
    store.delete_project(conn, other)
    assert not logos.file_path(second).exists()


def test_the_edit_page_uploads_shows_and_removes_a_logo(conn, project, client, home):
    web, token = client
    other_project(conn, home)  # the project tab bar shows with two projects
    page = web.get(f"/projects/{project}/edit").text
    assert "Upload a logo" in page and 'enctype="multipart/form-data"' in page

    sent = web.post(f"/projects/{project}/logo", data={"_token": token, "next": f"/projects/{project}/edit"},
                    files=[("files", ("logo.png", image(), "image/png"))], headers={"HX-Request": "true"})
    assert sent.status_code == 200 and "Logo saved." in sent.text and "Replace the logo" in sent.text
    name = store.get_project(conn, project)["logo"]
    assert f'src="/logos/{name}"' in sent.text

    served = web.get(f"/logos/{name}")
    assert served.status_code == 200 and served.headers["content-type"] == "image/png"
    assert "immutable" in served.headers["cache-control"]
    assert web.get("/logos/..%2Fstate.db").status_code == 404
    assert web.get("/logos/" + "0" * 64 + ".png").status_code == 404

    for url in ("/projects", "/", "/tasks"):
        assert f"/logos/{name}" in web.get(url).text, url

    refused = web.post(f"/projects/{project}/logo", data={"_token": token},
                       files=[("files", ("x.svg", b"<svg/>", "image/svg+xml"))], headers={"HX-Request": "true"})
    assert refused.status_code == 422 and refused.headers["HX-Retarget"] == "#project-logo-status"
    assert store.get_project(conn, project)["logo"] == name

    removed = web.post(f"/projects/{project}/logo/delete", data={"_token": token},
                       headers={"HX-Request": "true"})
    assert removed.status_code == 200 and "Logo removed." in removed.text and "Upload a logo" in removed.text
    assert store.get_project(conn, project)["logo"] is None


def test_logo_changes_need_the_token(conn, project, client):
    web, _ = client
    sent = web.post(f"/projects/{project}/logo", files=[("files", ("logo.png", image(), "image/png"))])
    assert sent.status_code == 403
    assert store.get_project(conn, project)["logo"] is None


# -------------------------------------------------------------- migration


def test_a_database_at_the_previous_version_gets_the_look_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    previous = len(db.MIGRATIONS) - 1
    for script in db.MIGRATIONS[:previous]:
        db.apply_migration(old, script)
    old.execute(f"PRAGMA user_version = {previous}")
    old.execute("INSERT INTO projects (key, name, created_at) VALUES ('OLD', 'Old', 1)")
    old.close()
    conn = db.connect(path)
    assert conn.execute("SELECT icon FROM agents").fetchall()[0][0] is None
    assert conn.execute("SELECT logo FROM projects WHERE key = 'OLD'").fetchone()[0] is None
    conn.close()
