"""The folder picker: scanning and browsing a fake home, remote URLs, and the
picker's web endpoints. Never touches the real home directory."""

import os
import sys
from pathlib import Path

import pytest

from conftest import logged_in

from vibetrack import db, folders, paths, store
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    root = tmp_path / "user"
    root.mkdir()
    monkeypatch.setattr(paths, "user_home", lambda: root)
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "vt"))
    folders.clear_cache()
    yield root
    folders.clear_cache()


def make_repo(path: Path, config: str | None = None) -> Path:
    (path / ".git").mkdir(parents=True)
    if config is not None:
        (path / ".git" / "config").write_text(config)
    return path


@pytest.fixture
def client(fake_home):
    return logged_in(create_app(PORT), BASE)


# ------------------------------------------------------------------ scan


def test_scan_finds_repos_and_skips_what_it_must(fake_home, tmp_path):
    make_repo(fake_home / "code" / "api")
    make_repo(fake_home / "code" / "api" / "nested")             # inside a found repo
    make_repo(fake_home / "site")
    make_repo(fake_home / ".hidden" / "secret")                  # hidden folder
    make_repo(fake_home / "code" / ".cache" / "x")               # hidden at depth 2
    make_repo(fake_home / "work" / "node_modules" / "pkg")       # node_modules
    for protected in ("Documents", "Desktop", "Downloads", "Pictures", "Music", "Movies", "Library"):
        make_repo(fake_home / protected / "repo")
    outside = make_repo(tmp_path / "outside" / "repo")
    (fake_home / "link").symlink_to(outside.parent)                # symlink out of home
    make_repo(fake_home / "a" / "b" / "c" / "d4")                  # depth 4: found
    make_repo(fake_home / "a" / "b" / "c" / "d" / "e5")            # depth 5: too deep
    (fake_home / "a" / "b" / "c" / "file.txt").write_text("x")
    (fake_home / ".git").mkdir()                                   # a dotfiles repo in home itself

    result = folders.scan()
    found = sorted(Path(p).relative_to(fake_home).as_posix() for p in result["repos"])
    assert found == ["a/b/c/d4", "code/api", "site"]
    assert result["cut"] is None


def test_scan_cap_and_time_budget(fake_home):
    for index in range(5):
        make_repo(fake_home / f"r{index}")
    capped = folders.scan(cap=3)
    assert len(capped["repos"]) == 3 and capped["cut"] == "cap"
    assert folders.scan(budget_sec=-1) == {"repos": [], "cut": "time"}


# ---------------------------------------------------------------- browse


def test_browse_lists_folders_only_with_repo_badges(fake_home, tmp_path):
    make_repo(fake_home / "code" / "api")
    (fake_home / "code" / "notes").mkdir()
    (fake_home / "code" / "readme.md").write_text("hello")
    (fake_home / "code" / ".hidden").mkdir()
    (fake_home / "code" / "inside-link").symlink_to(fake_home / "code" / "notes")
    (tmp_path / "elsewhere").mkdir()
    (fake_home / "code" / "outside-link").symlink_to(tmp_path / "elsewhere")
    result = folders.browse("code")
    assert [(d["name"], d["repo"]) for d in result["dirs"]] == [
        ("api", True), ("inside-link", False), ("notes", False),
    ]
    assert result["crumbs"] == [("~", str(fake_home.resolve())), ("code", str((fake_home / "code").resolve()))]
    assert folders.browse("")["path"] == str(fake_home.resolve())
    assert folders.browse("~/code")["path"] == str((fake_home / "code").resolve())


@pytest.mark.parametrize("make_path", [
    lambda home, tmp: "..",                                    # traversal
    lambda home, tmp: "code/../../..",
    lambda home, tmp: str(tmp),                                # absolute path outside home
    lambda home, tmp: "/",
    lambda home, tmp: "escape",                                # symlink pointing outside
    lambda home, tmp: "code/file.txt",                         # a file
    lambda home, tmp: "no/such/folder",
])
def test_browse_refuses(fake_home, tmp_path, make_path):
    (fake_home / "code").mkdir()
    (fake_home / "code" / "file.txt").write_text("x")
    (tmp_path / "secret").mkdir()
    (fake_home / "escape").symlink_to(tmp_path / "secret")
    with pytest.raises(folders.Refused):
        folders.browse(make_path(fake_home, tmp_path))


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_browse_permission_error_is_readable(fake_home):
    locked = fake_home / "Documents"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = folders.browse("Documents")
    finally:
        locked.chmod(0o755)
    assert result["dirs"] == [] and "did not allow" in result["error"]


# ------------------------------------------------------------ remote URL


@pytest.mark.parametrize("raw, clean", [
    ("https://user:s3cret@github.com/u/r.git", "https://github.com/u/r.git"),
    ("https://s3cret@github.com/u/r.git", "https://github.com/u/r.git"),
    ("https://oauth2:s3cret@gitlab.example.com:8443/g/r", "https://gitlab.example.com:8443/g/r"),
    ("https://github.com/u/r.git?access_token=s3cret#frag", "https://github.com/u/r.git"),
    ("ssh://git:s3cret@github.com/u/r.git", "ssh://github.com/u/r.git"),
    ("git@github.com:u/r.git", "git@github.com:u/r.git"),
    ("s3cret@github.com:u/r.git", "github.com:u/r.git"),
    ("https://github.com/u/r", "https://github.com/u/r"),
    ("not a url", None),
    ("", None),
])
def test_clean_url_strips_credentials(raw, clean):
    assert folders.clean_url(raw) == clean
    assert "s3cret" not in (folders.clean_url(raw) or "")


@pytest.mark.parametrize("raw, link", [
    ("git@github.com:u/r.git", "https://github.com/u/r"),
    ("https://user:s3cret@github.com/u/r.git", "https://github.com/u/r"),
    ("ssh://git@github.com/u/r.git", "https://github.com/u/r"),
    ("http://github.com/u/r", None),
    ("file:///srv/repo.git", None),
    ("/srv/repo.git", None),
    ("https://github.com/u/r/../../x", None),
    ("javascript:alert(1)", None),
])
def test_web_url(raw, link):
    assert folders.web_url(raw) == link


CONFIG = """[core]
\trepositoryformatversion = 0
[remote "upstream"]
\turl = https://example.com/other.git
[remote "origin"]
\turl = https://me:s3cret@github.com/me/site.git
\tfetch = +refs/heads/*:refs/remotes/origin/*
"""


def test_origin_url_is_read_without_credentials_and_stored(fake_home, client):
    repo = make_repo(fake_home / "site", CONFIG)
    assert folders.origin_url(repo) == "https://github.com/me/site.git"
    assert folders.origin_url(make_repo(fake_home / "bare")) is None
    conn = db.connect()
    project = store.create_project(conn, "Site", "SITE", [str(repo)])
    stored = conn.execute("SELECT url FROM repos WHERE project_id = ?", (project,)).fetchone()["url"]
    assert stored == "https://github.com/me/site.git"
    page = client.get("/projects").text
    assert "s3cret" not in page
    assert 'href="https://github.com/me/site" target="_blank" rel="noopener noreferrer"' in page
    # A URL that cannot become an https link is shown as text.
    conn.execute("UPDATE repos SET url = '/srv/site.git'")
    page = client.get(f"/projects/{project}/edit").text
    assert "/srv/site.git" in page and 'href="/srv/site.git"' not in page
    conn.close()


def test_worktree_git_file_is_followed(fake_home):
    main = make_repo(fake_home / "main", CONFIG)
    worktree_meta = main / ".git" / "worktrees" / "wt"
    worktree_meta.mkdir(parents=True)
    (worktree_meta / "commondir").write_text("../..")
    wt = fake_home / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {worktree_meta}\n")
    assert folders.origin_url(wt) == "https://github.com/me/site.git"


# ------------------------------------------------------------- endpoints


def test_picker_endpoints(client, fake_home):
    make_repo(fake_home / "code" / "api")
    make_repo(fake_home / "code" / "web")
    (fake_home / "code" / "private.txt").write_text("do not show")
    for url in ("/partials/picker", "/partials/picker?mode=browse", "/partials/picker?target=5"):
        assert client.get(url).status_code == 200, url
    found = client.get("/partials/picker/found").text
    assert "api" in found and "web" in found and "2 repositories" in found
    filtered = client.get("/partials/picker/found?q=AP").text
    assert "api" in filtered and ">web<" not in filtered
    browse = client.get("/partials/picker/browse?path=code").text
    assert "api" in browse and "private.txt" not in browse and "Select this folder" in browse
    assert client.get("/partials/picker?target=../x").status_code == 404


@pytest.mark.parametrize("path", ["..", "../..", "/", "/etc", "code/../../.."])
def test_picker_browse_refuses_outside_home(client, fake_home, path):
    (fake_home / "code").mkdir()
    response = client.get("/partials/picker/browse", params={"path": path})
    assert response.status_code == 200
    assert "only folders inside your home directory" in response.text or "does not exist" in response.text
    assert "pick-list" not in response.text


def test_picker_needs_the_right_host_and_is_get_only(client, fake_home):
    assert client.get("/partials/picker/found", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/partials/picker/browse", headers={"Host": "evil.example:7878"}).status_code == 400
    assert client.post("/partials/picker/browse").status_code in (403, 405)


def test_scan_reports_a_cut(client, fake_home, monkeypatch):
    for index in range(3):
        make_repo(fake_home / f"r{index}")
    monkeypatch.setattr(folders, "SCAN_CAP", 2)
    monkeypatch.setattr(folders, "scan", lambda root: {"repos": [str(fake_home / "r0")], "cut": "time"})
    assert "stopped after" in client.get("/partials/picker/found").text


def test_pick_prefills_name_and_key_only_when_empty(client, fake_home):
    repo = make_repo(fake_home / "landing-page")
    first = client.get("/partials/repo-pick", params={"path": str(repo), "name": "", "key": ""}).text
    assert f'value="{repo}"' in first
    assert 'id="f-name"' in first and 'value="landing-page"' in first and 'value="LANDIN"' in first
    named = client.get("/partials/repo-pick", params={"path": str(repo), "name": "Mine", "key": "MY"}).text
    assert 'id="f-name"' not in named and 'id="f-key"' not in named
    second = client.get("/partials/repo-pick", params={"path": str(repo), "repo": "/x", "name": ""}).text
    assert 'id="f-name"' not in second
    card = client.get("/partials/repo-pick", params={"path": str(repo), "target": "3"}).text
    assert 'id="addrepo-3"' in card and f'value="{repo}"' in card


def test_vibetrack_own_folder_is_listed_last_and_named(client, fake_home, monkeypatch):
    own = make_repo(fake_home / "aaa-vibetrack")
    make_repo(fake_home / "code" / "site")
    monkeypatch.setattr(folders, "own_folder", lambda: str(own.resolve()))
    found = client.get("/partials/picker/found").text
    assert found.index(">site<") < found.index(">aaa-vibetrack<")  # shallowest first would put it on top
    assert "VibeTrack itself, not your project" in found


def test_a_click_on_the_drop_area_asks_the_mac_for_a_folder(client, fake_home, monkeypatch):
    token = client.app.state.token
    assert client.post("/folders/choose").status_code == 403  # no token
    monkeypatch.setattr(folders, "choose", lambda: "/Users/me/site")
    assert client.post("/folders/choose", headers={"X-VT-Token": token}).json() == {"path": "/Users/me/site"}
    monkeypatch.setattr(folders, "choose", lambda: None)  # cancelled
    assert client.post("/folders/choose", headers={"X-VT-Token": token}).json() == {"path": None}

    def none():
        raise folders.NoDialog

    monkeypatch.setattr(folders, "choose", none)  # not a Mac: the page falls back to the folder browser
    assert client.post("/folders/choose", headers={"X-VT-Token": token}).json() == {"unavailable": True}
    assert "Click to choose a folder" in client.get("/projects/new").text


def test_the_folder_dialog_reads_the_answer(monkeypatch):
    import subprocess
    monkeypatch.setattr(sys, "platform", "darwin")
    answers = iter([
        subprocess.CompletedProcess([], 0, "/Users/me/site/\n", ""),
        subprocess.CompletedProcess([], 1, "", "execution error: User canceled. (-128)"),
        subprocess.CompletedProcess([], 1, "", "no window server"),
    ])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(answers))
    assert folders.choose() == "/Users/me/site"
    assert folders.choose() is None
    with pytest.raises(folders.NoDialog):
        folders.choose()
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(folders.NoDialog):
        folders.choose()
