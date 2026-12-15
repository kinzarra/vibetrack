"""The About page: content from about.toml, the changelog, versions and the seen marker."""

import re
from pathlib import Path

import pytest

from conftest import logged_in

import vibetrack
from vibetrack import about, db
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
REPO_CHANGELOG = Path(__file__).parent.parent / "CHANGELOG.md"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    # A fake `claude` that only answers --version: no real CLI is started.
    launcher = tmp_path / "claude"
    # plain shell: starting Python here took over the 3 s limit on a busy machine now and then
    launcher.write_text("#!/bin/sh\necho '9.9.9 (Claude Code)'\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(launcher))
    monkeypatch.setattr(about, "_claude_version", None)
    return tmp_path


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def app(home):
    return create_app(PORT)  # the About router is part of the app


@pytest.fixture
def client(app):
    return logged_in(app, BASE)


@pytest.fixture
def token(app):
    return app.state.token


@pytest.fixture
def toml(tmp_path, monkeypatch):
    """Point the page at a temporary about.toml with the given text."""
    path = tmp_path / "about.toml"

    def write(text: str) -> Path:
        path.write_text(text)
        monkeypatch.setattr(about, "ABOUT_PATH", path)
        return path

    return write


# ------------------------------------------------------------------ page


def test_page_renders_with_default_about_toml(client):
    response = client.get("/about")
    assert response.status_code == 200
    html = response.text
    assert "Philipp Shayzhanov" in html
    assert f"v{vibetrack.__version__}" in html
    assert 'href="https://github.com/kinzarra/vibetrack/issues"' in html
    assert "Report a bug" in html and "Star on GitHub" in html
    assert 'href="https://www.youtube.com/@kinzarra"' in html
    assert 'href="https://www.youtube.com/@philipwhy"' in html
    assert "YouTube @philipwhy" in html
    assert 'href="https://www.linkedin.com/in/pshayzhanov/"' in html
    assert "How it works" in html and "What's new in" in html
    assert "Copy system info" in html
    stylesheet = re.search(r'<link rel="stylesheet" href="(/static/about\.css\?v=[0-9a-f]+)">', html)
    assert stylesheet and client.get(stylesheet.group(1)).status_code == 200


def test_empty_contacts_are_not_rendered(client):
    html = client.get("/about").text
    assert "mailto:" not in html
    assert "t.me" not in html
    assert "Support the project" not in html
    assert "Product Hunt" not in html
    assert 'class="about-bio"' not in html


def test_unsafe_values_are_dropped(client, toml):
    toml('''
[project]
repository = "javascript:alert(1)"
demo_video = "http://example.com/video"
[author]
name = "Ann"
github = "javascript:alert(1)"
x = "https://x.com/ann"
email = "not an email"
website = "https://exa mple.com"
youtube = [{ url = "data:text/html,hi", label = "Bad" }, "https://www.youtube.com/@ann"]
''')
    html = client.get("/about").text
    assert "javascript:" not in html
    assert "http://example.com" not in html and "data:text" not in html
    assert "mailto:" not in html and "not an email" not in html
    assert "exa mple" not in html
    assert 'href="https://x.com/ann"' in html
    assert 'href="https://www.youtube.com/@ann"' in html
    assert "Star on GitHub" not in html  # no repository left


def test_valid_email_becomes_mailto(toml):
    data = about.load_about(toml('[author]\nemail = "ann@example.com"\n'))
    assert data["contacts"] == [{"key": "email", "url": "mailto:ann@example.com", "text": "ann@example.com"}]


@pytest.mark.parametrize("text", ["[project\nname = ", "\x00\xff", "project = 5\nauthor = 'x'"])
def test_broken_toml_falls_back(client, toml, text):
    toml(text)
    response = client.get("/about")
    assert response.status_code == 200
    assert "VibeTrack" in response.text
    assert "Copy system info" in response.text


def test_missing_toml_falls_back(client, tmp_path, monkeypatch):
    monkeypatch.setattr(about, "ABOUT_PATH", tmp_path / "nope.toml")
    response = client.get("/about")
    assert response.status_code == 200
    assert about.PROJECT_DEFAULTS["tagline"] in response.text


def test_bio_is_escaped(client, toml):
    toml('[author]\nname = "<b>Ann</b>"\nbio = "<script>alert(1)</script>"\n')
    html = client.get("/about").text
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<b>Ann</b>" not in html


def test_about_loads_only_the_configured_avatar_by_default(client):
    response = client.get("/about")
    html = response.text
    for src in re.findall(r'\bsrc="([^"]*)"', html):
        assert (src.startswith("/") or src == "https://github.com/kinzarra.png?size=128"
                or src.startswith("https://www.youtube-nocookie.com/embed/")), src
    assert 'src="https://github.com/kinzarra.png?size=128"' in html
    assert "https://avatars.githubusercontent.com" in response.headers["Content-Security-Policy"]
    # the bundled About shows the demo Short, from YouTube's privacy-enhanced player only
    assert all(src.startswith("https://www.youtube-nocookie.com/embed/")
               for src in re.findall(r'<iframe[^>]*\bsrc="([^"]+)"', html))
    for tag in re.findall(r"<link\b[^>]*>", html):
        href = re.search(r'href="([^"]*)"', tag).group(1)
        assert href.startswith("/"), tag
    assert "@import" not in html and "style=" not in html


def test_youtube_demo_is_embedded_only_for_a_video_url(client, toml):
    toml('[project]\ndemo_video = "https://youtu.be/7cjVj1ZyzyE"\n')
    response = client.get("/about")
    assert 'src="https://www.youtube-nocookie.com/embed/7cjVj1ZyzyE"' in response.text
    assert "frame-src https://www.youtube-nocookie.com" in response.headers["Content-Security-Policy"]
    assert "frame-src" not in client.get("/about/releases").headers["Content-Security-Policy"]

    toml('[project]\ndemo_video = "https://www.youtube.com.example.org/watch?v=7cjVj1ZyzyE"\n')
    response = client.get("/about")
    assert "<iframe" not in response.text
    assert "frame-src" not in response.headers["Content-Security-Policy"]


# ------------------------------------------------------------- changelog

SAMPLE = """# Changelog

## [Unreleased]
- not shown

## [0.2.0] - 2026-11-30
_Second_

### Added
- Two `code` here
  continued line
### Security
- A custom group

## [0.10.0] - 2026-12-05
### Fixed
- Fixed one
### Added
- Added one

## [broken heading
- skipped item

## 0.3 - nope
- skipped too

## [0.1.0] - 2026-11-29
### Changed
- First

## [0.0.5] - 2026-11-01
_No items at all_

[0.2.0]: https://example.com
"""


def test_changelog_parsing():
    releases = about.parse_changelog(SAMPLE)
    assert [r["version"] for r in releases] == ["0.10.0", "0.2.0", "0.1.0"]
    newest = releases[0]
    assert newest["date"] == "2026-12-05" and newest["title"] == ""
    assert [g["name"] for g in newest["groups"]] == ["Added", "Fixed"]
    second = releases[1]
    assert second["title"] == "Second"
    assert [g["name"] for g in second["groups"]] == ["Added", "Security"]
    assert second["groups"][0]["items"][0] == [
        {"code": False, "text": "Two "}, {"code": True, "text": "code"},
        {"code": False, "text": " here continued line"},
    ]
    flat = str(releases)
    assert "skipped" not in flat and "not shown" not in flat


def test_changelog_never_raises():
    assert about.parse_changelog("") == []
    assert about.parse_changelog("## [1.0.0]\n### \n- x\n\x00") != []
    assert about.load_changelog(Path("/nonexistent/CHANGELOG.md")) == []


def test_repository_changelog_is_complete():
    releases = about.load_changelog(REPO_CHANGELOG)
    assert [r["version"] for r in releases] == ["0.10.0", "0.9.1", "0.9.0", "0.8.1", "0.8.0", "0.7.0", "0.6.0", "0.5.0", "0.4.0", "0.3.0", "0.2.0", "0.1.0"]
    assert releases[0]["title"] == "Every repository isolated for a run, a merge request per repository, database passwords in the Keychain"
    assert all(r["date"] and r["groups"] for r in releases)


def test_current_version_is_linked_from_about_and_highlighted_in_release_notes(client, monkeypatch):
    monkeypatch.setattr(vibetrack, "__version__", "0.3.0")
    html = client.get("/about").text
    assert "What's new in 0.3.0" in html and "Released <time" in html
    assert 'href="/about/releases?version=0.3.0"' in html
    assert 'class="release-content"' not in html

    response = client.get("/about/releases?version=0.3.0")
    assert response.status_code == 200 and ">Installed<" in response.text
    assert 'href="/about/releases?version=0.3.0" aria-current="page"' in response.text
    newest = client.get("/about/releases").text
    assert "Every repository isolated for a run, a merge request per repository, database passwords in the Keychain" in newest and ">Installed<" not in newest
    assert client.get("/about/releases?version=99.0.0").status_code == 404


def test_unknown_version_shows_latest_entry(client, monkeypatch):
    monkeypatch.setattr(vibetrack, "__version__", "0.0.1")
    html = client.get("/about").text
    assert "is-current" not in html
    assert "What's new in 0.10.0" in html
    assert "Released <time" not in html


# -------------------------------------------------------------- versions


def test_version_comparison():
    assert about.parse_version("0.4.0") == (0, 4, 0)
    assert about.parse_version("v1.2") == (1, 2, 0)
    assert about.parse_version("nonsense") is None
    assert about.is_newer("0.10.0", "0.9.0")
    assert not about.is_newer("0.4.0", "0.4.0")
    assert not about.is_newer("0.3.9", "0.4.0")
    assert about.is_newer("0.4.0", None)


def test_has_update_and_mark_seen(conn, monkeypatch):
    monkeypatch.setattr(vibetrack, "__version__", "0.4.0")
    assert about.seen_version(conn) is None
    assert about.has_update(conn)
    about.mark_seen(conn)
    assert about.seen_version(conn) == "0.4.0"
    assert not about.has_update(conn)
    monkeypatch.setattr(vibetrack, "__version__", "0.10.0")
    assert about.has_update(conn)


def test_seen_needs_post_with_token(client, token, conn, monkeypatch):
    monkeypatch.setattr(vibetrack, "__version__", "0.4.0")
    html = client.get("/about").text
    assert 'hx-post="/about/seen" hx-trigger="load"' in html
    assert about.seen_version(conn) is None  # GET changes nothing
    assert client.post("/about/seen").status_code == 403
    assert client.post("/about/seen", headers={"X-VT-Token": "wrong"}).status_code == 403
    assert client.post("/about/seen", headers={"X-VT-Token": token, "Origin": "https://evil.example"}).status_code == 403
    assert about.seen_version(conn) is None
    assert client.post("/about/seen", headers={"X-VT-Token": token}).status_code == 204
    assert about.seen_version(conn) == "0.4.0"
    assert not about.has_update(conn)


# ----------------------------------------------------------- system info


def test_system_info(home, monkeypatch):
    fake_home = home / "user"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("VIBETRACK_HOME", str(fake_home / ".vibetrack"))
    text = about.system_info()
    assert f"VibeTrack {vibetrack.__version__}" in text
    assert "Claude Code 9.9.9 (Claude Code)" in text
    assert "Data folder ~/.vibetrack" in text
    assert str(fake_home) not in text
    assert len(text.splitlines()) == 5


def test_claude_version_is_cached_and_falls_back(home, monkeypatch):
    assert about.claude_version() == "9.9.9 (Claude Code)"
    monkeypatch.setenv("VIBETRACK_CLAUDE_BIN", str(home / "missing-claude"))
    assert about.claude_version() == "9.9.9 (Claude Code)"  # cached
    monkeypatch.setattr(about, "_claude_version", None)
    assert about.claude_version() == "unknown"


def test_page_shows_system_info_without_home_path(client, home):
    html = client.get("/about").text
    assert "VibeTrack " + vibetrack.__version__ in html
    assert str(Path.home()) + "/" not in html


def test_about_is_in_the_nav_with_an_update_dot_until_seen(client, token):
    page = client.get("/tasks").text
    assert 'href="/about"' in page and "nav-dot" in page and f"VibeTrack v{vibetrack.__version__}" in page
    assert client.post("/about/seen", headers={"X-VT-Token": token}).status_code == 204
    assert "nav-dot" not in client.get("/tasks").text


def test_the_installer_is_valid_shell_and_never_asks_for_root():
    import subprocess
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "install.sh"
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    code = [line for line in script.read_text().splitlines() if not line.lstrip().startswith("#")]
    assert not any("sudo " in line for line in code)
    assert script.stat().st_mode & 0o111


def free_port() -> int:
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_open_says_why_the_dashboard_would_not_open(home, monkeypatch, capsys):
    import socket

    from vibetrack import cli, launchd
    port = free_port()
    monkeypatch.setenv("VIBETRACK_PORT", str(port))
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("the browser must not be opened"))

    monkeypatch.setattr(launchd, "is_loaded", lambda: False)
    assert "uv run vibetrack install" in cli.dashboard_problem()
    monkeypatch.setattr(launchd, "is_loaded", lambda: True)
    assert "restart --now" in cli.dashboard_problem() and "daemon.log" in cli.dashboard_problem()

    with socket.socket() as other:  # another program holds the port and is not VibeTrack
        other.bind(("127.0.0.1", port))
        other.listen(5)
        assert f"another program is using port {port}" in cli.dashboard_problem()
        with pytest.raises(SystemExit):
            cli.main(["open"])
    assert "The dashboard is not running" in capsys.readouterr().err


def test_open_goes_on_when_the_dashboard_answers(home, monkeypatch, capsys):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from vibetrack import cli

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("VIBETRACK_PORT", str(server.server_address[1]))
    opened = []
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: opened.append(cmd))
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(["open", url]))
    try:
        assert cli.dashboard_problem() is None
        cli.main(["open"])
    finally:
        server.shutdown()
    assert opened and "dashboard: http://127.0.0.1" in capsys.readouterr().out
