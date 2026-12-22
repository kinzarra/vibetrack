"""Files of a run opened in the dashboard: what may be read, and the links to them."""

import subprocess

import pytest

from vibetrack import runfiles
from vibetrack.web import markdown

FILES = frozenset({"docs/brief.md", "studio/briefs/show/brief.txt", "src/app.py", "a/status.json", "b/status.json"})


@pytest.mark.parametrize("path", ["/etc/passwd", "../x", "a/../../x", "-rf", "~/x", "a//b", ".git/config", "", "a\0b"])
def test_clean_refuses_paths_outside_the_repository(path):
    assert runfiles.clean(path) is None


def test_clean_keeps_a_plain_path():
    assert runfiles.clean("./docs/brief.md") == "docs/brief.md"


@pytest.mark.parametrize("text, path", [
    ("docs/brief.md", "docs/brief.md"),
    ("brief.md", "docs/brief.md"),          # the only file that ends so
    ("src/app.py:12", "src/app.py"),        # a line number
    ("src/app.py:12-40", "src/app.py"),
    ("status.json", None),                  # two files end so
    ("briefs", None),                       # a bare word
    ("studio/briefs/show/", "studio/briefs/show"),
    ("studio/briefs", "studio/briefs"),
    ("briefs/show", "studio/briefs/show"),  # the only folder that ends so
    ("show/", "studio/briefs/show"),
    ("nowhere/", None),
    ("uv run pytest", None),
    ("../docs/brief.md", None),
])
def test_match(text, path):
    assert runfiles.match(FILES, text) == path


def test_kinds():
    assert runfiles.kind_of("a/b.MD") == "markdown"
    assert runfiles.kind_of("out/final.mp4") == "video"
    assert runfiles.kind_of("x.png") == "image"
    assert runfiles.kind_of("x.svg") == "text"  # never sent as a picture
    assert runfiles.media_type("x.svg") is None
    assert runfiles.media_type("x.html") is None


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    top = tmp_path / "repo"
    (top / "docs").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(top))
    (top / "docs" / "brief.md").write_text("# Brief\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    (top / ".gitignore").write_text(".env\nout/\n")
    git(top, "add", "-A")
    git(top, "commit", "-q", "-m", "one")
    return top


def test_reads_from_the_branch(repo):
    src = runfiles.Source(repo, "main", None, "branch main")
    assert "docs/brief.md" in runfiles.listing(src)
    assert runfiles._blob(src, "docs/brief.md").startswith(b"# Brief")
    with pytest.raises(runfiles.NotThere):
        runfiles._blob(src, "docs/none.md")


def test_worktree_shows_new_files_but_not_ignored_secrets(repo):
    (repo / "new.txt").write_text("new")
    (repo / ".env").write_text("KEY=1")
    (repo / "out").mkdir()
    (repo / "out" / "final.mp4").write_bytes(b"\0\0")
    (repo / "out" / "notes.txt").write_text("x")
    (repo / "leak.md").symlink_to("/etc/hosts")
    src = runfiles.Source(repo, "HEAD", repo, "the run's working folder")
    assert runfiles._local(src, "new.txt") == (repo / "new.txt").resolve()
    assert runfiles._local(src, ".env") is None
    assert runfiles._local(src, "out/notes.txt") is None
    assert runfiles._local(src, "out/final.mp4") is not None  # a render is ignored on purpose
    assert runfiles._local(src, "leak.md") is None  # points outside the repository


def test_an_ignored_text_the_run_wrote_opens_but_secrets_and_older_files_stay_closed(repo):
    """A brief the agent put into an ignored folder on purpose (`studio/briefs/`)."""
    import os
    import time

    (repo / "out").mkdir()
    for name in ("publish.md", "old.md", "api-token.txt", "server.key"):
        (repo / "out" / name).write_text("x")
    (repo / "out" / ".env").write_text("KEY=1")
    now = time.time()
    os.utime(repo / "out" / "old.md", (now - 3600, now - 3600))  # there before the run
    src = runfiles.Source(repo, "HEAD", repo, "the run's working folder", window=(now - 600, now + 60))
    assert runfiles._local(src, "out/publish.md") is not None
    for closed in ("out/old.md", "out/api-token.txt", "out/server.key", "out/.env"):
        assert runfiles._local(src, closed) is None, closed
    assert runfiles._local(runfiles.Source(repo, "HEAD", repo, "x"), "out/publish.md") is None  # no window


def test_code_span_becomes_a_file_link():
    link = lambda text: "/runs/7/files/docs/brief.md" if text == "docs/brief.md" else None  # noqa: E731
    out = str(markdown.render("See `docs/brief.md` and `uv run x`.", link))
    assert '<a class="file-link" href="/runs/7/files/docs/brief.md"><code>docs/brief.md</code></a>' in out
    assert "<code>uv run x</code>" in out and out.count("<a ") == 1


def test_a_list_item_that_starts_with_a_file_name_links_it():
    """Agents list the files of a folder without backticks (YOLOMO-48):
    `- report-ru.md (texts for the channel)`."""
    known = {"report-ru.md", "cover-ru.png", "out/a.mp4"}
    link = lambda text: f"/runs/7/files/{text}" if text in known else None  # noqa: E731
    out = str(markdown.render("Files:\n- report-ru.md (texts)\n- cover-ru.png\n1. out/a.mp4, the video\n"
                              "- missing.md\n- Run report-ru.md again\n\nSee report-ru.md here.", link))
    for name in ("report-ru.md", "cover-ru.png", "out/a.mp4"):
        assert f'<a class="file-link" href="/runs/7/files/{name}"><code>{name}</code></a>' in out
    assert "<li>missing.md</li>" in out  # not a file of the run: left as it is
    assert out.count("<a ") == 3  # a name inside an item or in running text is not guessed at
    assert "<li>" + "x" * 50 + ".md</li>" in str(markdown.render("- " + "x" * 50 + ".md"))  # no linker: plain


def test_file_link_address_is_escaped():
    out = str(markdown.render("`a.md`", lambda text: '/x"><script>'))
    assert "<script>" not in out and "&quot;" in out


def test_table():
    out = str(markdown.render("| Screen | Voice |\n|:--|--:|\n| **A** | `b` \\| c |\n| only |\n\nafter"))
    assert "<th>Screen</th><th>Voice</th>" in out
    assert "<td><strong>A</strong></td><td><code>b</code> | c</td>" in out
    assert "<td>only</td><td></td>" in out and out.endswith("<p>after</p>")


def test_a_line_with_bars_alone_is_not_a_table():
    assert "<table>" not in str(markdown.render("a | b\n\nc"))
    assert "<table>" not in str(markdown.render("a | b\n---\nc"))
    assert "<b>" not in str(markdown.render("<b> | x\n|---|---|\n| <i> | y |"))


def test_a_report_is_read_like_a_person_reads_it(repo):
    """Files the agent left in the user's working copy (ignored renders), named
    relative to a folder the report named before."""
    art = repo / "cartoon" / "characters" / "grok" / "art"
    art.mkdir(parents=True)
    (art / "full.png").write_bytes(b"x")
    (art / "notes.txt").write_text("x")
    (repo / "cartoon" / "sketches").mkdir()
    (repo / "cartoon" / "sketches" / "stage.png").write_bytes(b"x")
    (repo / "cartoon" / "script.json").write_text("{}")
    (repo / ".gitignore").write_text(".env\nout/\ncartoon/**/art/\n")
    (repo / ".env").write_text("KEY=1")
    src = runfiles.Source(repo, "main", None, "branch main")
    seen: list[str] = []
    assert runfiles.on_disk(src, "cartoon/", seen) == "cartoon"
    seen.insert(0, "cartoon")
    assert runfiles.on_disk(src, "characters/grok/art/", seen) == "cartoon/characters/grok/art"
    seen.insert(0, "cartoon/characters/grok/art")
    assert runfiles.on_disk(src, "full.png", seen) == "cartoon/characters/grok/art/full.png"
    assert runfiles.on_disk(src, "notes.txt", seen) is None  # ignored and not media: closed
    assert runfiles.on_disk(src, "sketches/stage.png", seen) == "cartoon/sketches/stage.png"
    assert runfiles.on_disk(src, "script.json", seen) == "cartoon/script.json"  # new, not ignored
    assert runfiles.on_disk(src, ".env", seen) is None
    assert runfiles.on_disk(src, "characters/grok/art/pose-{1..8}.png", ["cartoon"]) == "cartoon/characters/grok/art"
    assert runfiles.on_disk(src, "cheer", seen) is None and runfiles.on_disk(src, "../x.png", seen) is None
    listed = runfiles.folder(src, "cartoon/characters/grok/art")
    assert [name for name, _, _ in listed.entries] == ["full.png"]
    assert "characters" in [name for name, _, _ in runfiles.folder(src, "cartoon").entries]


def test_the_runs_version_of_a_file_wins_over_the_users_copy(repo):
    (repo / "docs" / "brief.md").write_text("edited by the user, not committed")
    src = runfiles.Source(repo, "main", None, "branch main")
    assert runfiles._local(src, "docs/brief.md") is None  # read from the branch instead


def test_reports_live_outside_the_repository_and_open_in_the_dashboard(tmp_path, monkeypatch):
    from vibetrack import db, paths, reports, runner
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    conn = db.connect()
    conn.execute("INSERT INTO projects (key, name, created_at) VALUES ('SHOP', 'Shop', 1)")
    project_id = conn.execute("SELECT id FROM projects WHERE key = 'SHOP'").fetchone()["id"]
    kept = reports.folder(conn, project_id)
    assert kept == paths.home() / "reports" / "SHOP" and kept.is_dir()
    assert "never in a repository" in reports.note(kept) and str(kept) in reports.note(kept)
    # an agent held to its own paths may write there too; any other is left as it is
    seo = {"permission_mode": "default", "allowed_tools": "Edit(marketing/**) WebSearch"}
    assert reports.with_access(seo, kept)["allowed_tools"].endswith(f"Edit(/{kept.resolve()}/**)")
    assert reports.with_access(reports.with_access(seo, kept), kept) == reports.with_access(seo, kept)
    free = {"permission_mode": "auto", "allowed_tools": "Edit Write"}
    assert reports.with_access(free, kept) is free
    # the folder is not closed with the rest of the data folder
    assert not any("/reports" in rule for rule in runner.deny_rules(None))
    (kept / "marketing" / "seo").mkdir(parents=True)
    (kept / "marketing" / "seo" / "audit.md").write_text("# Audit\n")
    (kept / ".hidden").write_text("x")
    src = runfiles.Source(tmp_path, "HEAD", None, "your repository", reports=kept)
    assert runfiles.in_reports(src, f"{kept}/marketing/seo/audit.md:3") == "@reports/marketing/seo/audit.md"
    assert runfiles.in_reports(src, "marketing/seo/audit.md") == "@reports/marketing/seo/audit.md"
    assert runfiles.in_reports(src, f"{kept}/marketing") == "@reports/marketing"
    assert runfiles.in_reports(src, "marketing") is None and runfiles.in_reports(src, "/etc/passwd") is None
    assert runfiles._where(src, "@reports/marketing/seo/audit.md") == (
        (kept / "marketing/seo/audit.md").resolve(), "the project's reports")
    assert runfiles._where(src, "@reports/.hidden") is None and runfiles._report(src, "@reports/../x") is None
    listed = runfiles.folder(src, "@reports/marketing")
    assert listed.entries == (("seo", "@reports/marketing/seo", True),) and runfiles.is_folder(src, "@reports")


def test_a_link_keeps_the_code_in_its_words():
    html = markdown.inline("[`a.py` and more](https://x.example/)", lambda text: "/runs/1/files/a.py")
    assert html == ('<a href="https://x.example/" rel="noopener noreferrer" target="_blank">'
                    "<code>a.py</code> and more</a>")


def test_a_name_too_long_for_the_disk_is_no_file():
    assert runfiles.clean("docs/" + "\u044f" * 128) is None
    assert runfiles.clean("docs/" + "a" * 255) is not None


def test_a_link_to_a_closed_file_is_closed_too(repo):
    (repo / ".env").write_text("KEY=1\n")
    (repo / "x.png").symlink_to(".env")
    (repo / "y.png").symlink_to("docs/brief.md")
    src = runfiles.Source(repo, "HEAD", repo, "the run's working folder")
    assert runfiles._local(src, "x.png") is None
    assert runfiles._local(src, "y.png") == (repo / "docs" / "brief.md").resolve()


def test_a_huge_file_in_git_is_not_read_into_memory(repo, monkeypatch):
    src = runfiles.Source(repo, "HEAD", None, "the branch")
    assert runfiles._blob(src, "docs/brief.md").startswith(b"# Brief")
    monkeypatch.setattr(runfiles, "BLOB_LIMIT", 10)
    asked = []
    real = runfiles._cat
    monkeypatch.setattr(runfiles, "_cat", lambda src, path, what: asked.append(what) or real(src, path, what))
    with pytest.raises(runfiles.NotThere, match="too large"):
        runfiles._blob(src, "docs/brief.md")
    assert asked == ["-s"]
