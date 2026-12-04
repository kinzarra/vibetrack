"""One-click agents: the built-in role library, the agent form's stickers,
skills, and importing Claude Code agents from local files and GitHub links.
No test touches the network or the real Claude Code config."""

import re
import io
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from conftest import logged_in

from vibetrack import access, agent_import, agents, db, roles, runner, store
from vibetrack.web import agent_routes
from vibetrack.web.app import create_app

PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
STATIC = Path(agent_routes.__file__).parent / "static"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return tmp_path


@pytest.fixture
def config(home):
    return home / "claude-config"


@pytest.fixture
def conn(home):
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def client(home):
    app = create_app(PORT)
    agent_routes.install(app)  # include_router, ahead of the older /agents/new page
    test_client = logged_in(app, BASE)
    test_client.token = app.state.token
    return test_client


@pytest.fixture
def net(monkeypatch):
    """A fake GitHub: maps URLs to responses and records every request."""
    fake = FakeOpener()
    monkeypatch.setattr(agent_import, "OPENER", fake)
    return fake


class FakeResponse:
    def __init__(self, url, body, headers=None):
        self.url, self.body, self.headers = url, io.BytesIO(body), headers or {}

    def read(self, n=-1):
        return self.body.read(n)

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self):
        self.routes, self.calls = {}, []

    def add(self, url, body=b"", headers=None, error=None, final_url=None):
        self.routes[url] = (body, headers, error, final_url)

    def open(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        assert timeout is not None and 0 < timeout <= agent_import.TIMEOUT_SEC
        if url not in self.routes:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        body, headers, error, final_url = self.routes[url]
        if error is not None:
            raise error
        return FakeResponse(final_url or url, body, headers)


def post(client, url, data, **kwargs):
    return client.post(url, data={"_token": client.token, **data}, follow_redirects=False, **kwargs)


def write_skill(folder: Path, name: str, title: str | None = None):
    (folder / name).mkdir(parents=True)
    head = f"---\nname: {title}\ndescription: x\n---\n" if title else ""
    (folder / name / "SKILL.md").write_text(head + "Body\n")


AGENT_MD = """---
name: code-reviewer
description: Reviews code for bugs and security issues. Use it after every change to the backend.
model: sonnet
tools: Read, Grep, Bash, Edit
color: red
---
You review code. Report findings with file and line.
"""


# ------------------------------------------------------------ the library


def test_builtin_roles_load_and_validate():
    library = roles.load()
    assert len(library) == 28
    titles = {r["role"] for r in library}
    for title in ("Backend engineer", "Frontend engineer", "UI/UX designer", "Code reviewer", "QA engineer",
                  "DevOps engineer", "SEO analyst", "Growth marketer: YouTube and SEO", "Researcher", "Copywriter", "Product manager", "Data analyst",
                  "Software architect", "Engineering team lead", "Junior developer", "Full-stack engineer", "Mobile engineer",
                  "Database engineer", "Security engineer", "Debugging engineer", "Technical writer", "UX designer",
                  "Brand designer", "Motion designer", "Landing page designer", "Social media manager",
                  "Video scriptwriter"):
        assert title in titles
    for r in library:
        lines = [line for line in r["instructions"].splitlines() if line.strip()]
        assert 8 <= len(lines) <= 15, r["key"]
        assert set(r["stickers"]) <= {"files", "shell", "web"}
        assert "mcp__" not in (r["allowed_tools"] or "") and agents.BROWSER_TOOLS not in (r["allowed_tools"] or "")
        assert r["use_browser"] == 0 and r["summary"]
        # the same validation as an agent made in the dashboard
        assert store.clean_agent_fields({k: r[k] for k in store.AGENT_FIELDS}) == {k: r[k] for k in store.AGENT_FIELDS}
    reviewer = roles.get("reviewer")
    assert reviewer["permission_mode"] == "default"
    assert not {"Edit", "Write"} & set(access.tokens(reviewer["allowed_tools"]))
    assert "never edit" in reviewer["instructions"]
    for key in ("architect", "team-lead"):
        lead = roles.get(key)
        assert (lead["model"], lead["effort"], lead["permission_mode"]) == ("opus", "high", "acceptEdits")
        assert not {"Bash", "Shell"} & set(access.tokens(lead["allowed_tools"]))
    assert "never edit application code" in roles.get("architect")["instructions"]
    assert "frontend-design" in roles.get("designer")["instructions"]
    brief = roles.get("brief")["instructions"]
    for word in ("Goal", "Audience", "Constraints", "Deliverables", "Acceptance criteria"):
        assert word in brief


@pytest.mark.parametrize("bad, message", [
    ('stickers = ["mcp:github"]', "stickers"),
    ('stickers = ["browser"]', "stickers"),
    ('model = "x y"', "model"),
    ('access = "bypassPermissions"', "access mode"),
    ('rules = "one line"', "8-15 lines"),
    ('area = "sales"', "area must be"),
])
def test_a_broken_library_fails_loudly(tmp_path, bad, message):
    good = {
        "key": '"x"', "area": '"engineering"', "name": '"X"', "role": '"Tester"', "summary": '"s"', "color": "1", "model": '"sonnet"',
        "effort": '"high"', "access": '"auto"', "stickers": '["files"]',
        "rules": '"""\n' + "\n".join(f"Rule {n}." for n in range(9)) + '\n"""',
    }
    key = bad.split(" = ")[0]
    good[key] = bad.split(" = ", 1)[1]
    path = tmp_path / "roles.toml"
    path.write_text("[[role]]\n" + "\n".join(f"{k} = {v}" for k, v in good.items()) + "\n")
    with pytest.raises(roles.BadLibrary, match=message):
        roles.load(path)


# ------------------------------------------------------------- the gallery


def test_gallery_is_the_first_screen_of_new_agent(client):
    page = client.get("/agents/new")
    assert page.status_code == 200
    for r in roles.builtin():
        assert f'href="/agents/new?role={r["key"]}"' in page.text
        assert r["role"] in page.text
    assert 'href="/agents/new?blank=1"' in page.text and "Start from scratch" in page.text
    assert 'href="/agents/import"' in page.text
    assert re.search(r'<link rel="stylesheet" href="/static/agents\.css\?v=[0-9a-f]{10}">', page.text)
    blank = client.get("/agents/new?blank=1").text
    assert 'action="/agents"' in blank and 'name="name" value=""' in blank
    agents_page = client.get("/agents").text
    assert 'href="/agents/new"' in agents_page and 'href="/agents/import"' in agents_page


def test_role_prefills_the_form(client, conn):
    store.create_agent(conn, "Reviewer")
    form = client.get("/agents/new?role=reviewer").text
    assert 'name="name" value="Reviewer 2"' in form
    assert 'name="role" value="Code reviewer"' in form
    assert 'name="permission_mode" value="default" checked' in form
    assert 'name="model_pick" value="opus" checked' in form
    assert 'name="effort" value="high" checked' in form
    assert "You are a code reviewer." in form
    assert 'name="tool_preset" value="files" checked' not in form
    assert "Bash(git diff *)" in form
    backend = client.get("/agents/new?role=backend").text
    assert 'name="tool_preset" value="files" checked' in backend and 'name="tool_preset" value="shell" checked' in backend
    assert 'value="browser" aria-describedby="browser-hint" checked' in backend  # on by default; the owner unticks it
    assert client.get("/agents/new?role=nope").status_code == 404


def test_creating_from_a_role_saves_it(client, conn):
    form = client.get("/agents/new?role=qa").text
    assert "You are a QA engineer." in form
    qa = roles.get("qa")
    response = post(client, "/agents", {
        "name": "QA", "role": qa["role"], "color": "4", "model_pick": "sonnet", "model": "",
        "effort": "medium", "permission_mode": "acceptEdits", "tool_preset": ["files", "shell"],
        "allowed_tools": "", "instructions": qa["instructions"], "skills_shown": "1",
    })
    assert response.status_code == 303
    row = conn.execute("SELECT * FROM agents WHERE name = 'QA'").fetchone()
    assert (row["model"], row["permission_mode"], row["instructions"], row["source"]) == (
        "sonnet", "acceptEdits", qa["instructions"], None)


# ------------------------------------------------------------- the form


def test_form_layout_does_not_stretch_the_rules_box(client):
    form = client.get("/agents/new?blank=1").text
    assert 'class="agent-rules-input" name="instructions" rows="18"' in form
    assert "task-editor-brief" not in form  # app.css flex-fills the textarea of that column
    assert 'class="panel form-main task-editor-panel agent-editor-who"' in form
    assert 'class="chips swatches agent-swatches"' in form
    css = (STATIC / "agents.css").read_text()
    rule = css[css.index(".agent-editor .agent-rules-input"):]
    rule = rule[:rule.index("}")]
    assert "flex: none" in rule and "resize: vertical" in rule
    assert "repeat(8, minmax(0, 1fr))" in css
    src = re.search(r'<script src="(/static/agents\.js\?v=[0-9a-f]{10})" defer></script>', form).group(1)
    assert client.get(src).status_code == 200


def test_model_chips_keep_the_model_field(client, conn):
    form = client.get("/agents/new?blank=1").text
    for value in ("", "fable", "opus", "sonnet", "haiku", "other"):
        assert f'name="model_pick" value="{value}"' in form
    assert 'name="model_pick" value="" checked' in form and 'id="a-model" name="model"' in form
    assert post(client, "/agents", {"name": "A", "model_pick": "opus", "model": "junk value"}).status_code == 303
    assert post(client, "/agents", {"name": "B", "model_pick": "other", "model": "claude-x-1[1m]"}).status_code == 303
    assert post(client, "/agents", {"name": "C", "model": "haiku"}).status_code == 303  # no chips: as before
    models = dict(conn.execute("SELECT name, model FROM agents").fetchall())
    assert (models["A"], models["B"], models["C"]) == ("opus", "claude-x-1[1m]", "haiku")
    bad = post(client, "/agents", {"name": "D", "model_pick": "other", "model": "x y"})
    assert bad.status_code == 422 and 'aria-invalid="true" aria-describedby="e-model"' in bad.text
    assert 'name="model_pick" value="other" checked' in bad.text
    edit = client.get(f"/agents/{store.find_agent(conn, 'B')['id']}/edit").text
    assert 'name="model_pick" value="other" checked' in edit and 'value="claude-x-1[1m]"' in edit


def test_role_and_rule_stickers(client, conn):
    form = client.get("/agents/new?blank=1").text
    for title in roles.titles():
        assert f'data-role="{title}" aria-pressed="false"' in form
    for _, group in roles.RULE_GROUPS:
        for rule in group:
            assert f'data-rule="{rule}" aria-pressed="false"' in form
    for name in ("Quality", "Safety", "Style"):
        assert f">{name}</span>" in form
    agent = store.create_agent(conn, "Wiz", "Wizard", instructions="Be kind.\nNever commit or push.")
    edit = client.get(f"/agents/{agent}/edit").text
    assert 'class="sticker is-custom" data-role="Wizard" aria-pressed="true"' in edit
    assert 'data-rule="Never commit or push." aria-pressed="true"' in edit
    assert 'data-rule="Ask before deleting files." aria-pressed="false"' in edit
    store.update_agent(conn, agent, role="QA engineer")
    edit = client.get(f"/agents/{agent}/edit").text
    assert 'data-role="QA engineer" aria-pressed="true"' in edit and "is-custom" not in edit


def own_skills() -> list[str]:
    """The user's skills, without VibeTrack's own pack."""
    return [name for name in roles.installed_skills() if not name.startswith(roles.PACK_PREFIX)]


def test_the_skill_pack_is_whole_and_every_role_finds_its_skills():
    """Every skill a built-in role names ships in VibeTrack's pack (but
    `frontend-design`, a plugin of the user's), and every skill of the pack
    is a readable SKILL.md named after its folder, in English."""
    pack = roles.pack_skills()
    folders = sorted(p.name for p in (roles.PACK / "skills").iterdir() if p.is_dir())
    assert pack == [roles.PACK_PREFIX + name for name in folders] and len(pack) >= 36
    assert json.loads((roles.PACK / ".claude-plugin" / "plugin.json").read_text())["name"] == "vibetrack"
    for name in folders:
        text = (roles.PACK / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        meta, body = agent_import.frontmatter(text)
        assert meta.get("name") == name and len(meta.get("description") or "") > 40, name
        assert 15 <= len(body.splitlines()) <= 120 and text.isascii(), name
        assert not any(word in text for word in ("Claude", "Anthropic")), name
    used = set()
    for role in roles.load():
        for skill in role["skills"]:
            if skill != "frontend-design":
                assert roles.PACK_PREFIX + skill in pack, (role["key"], skill)
                used.add(skill)
        assert role["skills"], role["key"]
    assert used == set(folders)  # no skill that no role uses


def test_a_run_loads_the_skill_pack():
    task = {"id": 1, "title": "t", "model": None, "allowed_tools": None, "permission_mode": None, "use_browser": 0}
    cmd = runner.build_command("claude", task, "s", [], settings={
        "model": None, "effort": None, "allowed_tools": None, "permission_mode": "auto", "use_browser": 0,
        "instructions": "", "name": None, "role": None})
    assert f"--plugin-dir={roles.PACK}" in cmd


def test_installed_skills_are_listed(config):
    write_skill(config / "skills", "pdf-tools")
    write_skill(config / "skills", "folder-name", title="named-skill")
    (config / "skills" / "not-a-skill").mkdir()
    write_skill(config / "skills", "bad", title="has spaces")
    plugin = config / "plugins" / "cache" / "mkt" / "design" / "1.0.0"
    write_skill(plugin / "skills", "frontend-design", title="frontend-design")
    off = config / "plugins" / "cache" / "mkt" / "off" / "1.0.0"
    write_skill(off / "skills", "hidden")
    (config / "plugins" / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
        "design@mkt": [{"scope": "user", "installPath": str(plugin)}],
        "off@mkt": [{"scope": "user", "installPath": str(off)}],
        "escape@mkt": [{"scope": "user", "installPath": "/"}],
    }}))
    (config / "settings.json").write_text(json.dumps({"enabledPlugins": {
        "design@mkt": True, "off@mkt": False, "escape@mkt": True}}))
    assert own_skills() == ["named-skill", "pdf-tools", "design:frontend-design"]
    assert roles.matching_skills(["frontend-design"], roles.installed_skills()) == ["design:frontend-design"]
    (config / "plugins" / "installed_plugins.json").write_text("{broken")
    assert own_skills() == ["named-skill", "pdf-tools"]


def test_no_skills_without_a_config(home):
    assert own_skills() == []


def test_skills_line_round_trips(client, conn, config):
    write_skill(config / "skills", "pdf-tools")
    write_skill(config / "skills", "tdd")
    form = client.get("/agents/new?blank=1").text
    assert 'name="skill" value="pdf-tools"' in form and 'name="skills_shown" value="1"' in form
    response = post(client, "/agents", {"name": "S", "instructions": "Be brief.", "skills_shown": "1",
                                        "skill": ["tdd", "pdf-tools"]})
    assert response.status_code == 303
    agent = store.find_agent(conn, "S")
    assert agent["instructions"] == "Be brief.\n\nUse these skills when relevant: tdd, pdf-tools."
    edit = client.get(f"/agents/{agent['id']}/edit").text
    assert 'name="skill" value="tdd" checked' in edit and 'name="skill" value="pdf-tools" checked' in edit
    assert ">Be brief.</textarea>" in edit  # the line lives in the checkboxes, not the text box
    post(client, f"/agents/{agent['id']}", {"name": "S", "instructions": "Be brief.", "skills_shown": "1",
                                            "skill": ["pdf-tools"]})
    assert agents.get(conn, agent["id"])["instructions"] == "Be brief.\n\nUse these skills when relevant: pdf-tools."
    post(client, f"/agents/{agent['id']}", {"name": "S", "instructions": "Be brief.", "skills_shown": "1"})
    assert agents.get(conn, agent["id"])["instructions"] == "Be brief."
    # a form without the skills block (CLI-made agents, old clients) keeps the text as typed
    post(client, f"/agents/{agent['id']}", {"name": "S", "instructions": "X.\nUse these skills when relevant: a."})
    assert agents.get(conn, agent["id"])["instructions"] == "X.\nUse these skills when relevant: a."
    # a skill that is no longer installed stays checked, so saving does not drop it
    edit = client.get(f"/agents/{agent['id']}/edit").text
    assert 'title="Not installed in your Claude Code"><input type="checkbox" name="skill" value="a" checked' in edit


def test_split_and_join_skills():
    assert roles.split_skills("A\n\nUse these skills when relevant: x, y:z.") == (["x", "y:z"], "A")
    assert roles.split_skills("Use these skills when relevant: not a name!.") == (
        [], "Use these skills when relevant: not a name!.")
    assert roles.join_skills("A\nUse these skills when relevant: old.", ["new", "new", "bad name"]) == (
        "A\n\nUse these skills when relevant: new.")
    assert roles.join_skills("", ["x"]) == "Use these skills when relevant: x."
    assert roles.join_skills("A", []) == "A"


def test_designer_prechecks_frontend_design_when_installed(client, config):
    form = client.get("/agents/new?role=designer").text
    assert 'value="frontend-design"' not in form and 'value="vibetrack:design-screen" checked' in form
    write_skill(config / "skills", "frontend-design")
    form = client.get("/agents/new?role=designer").text
    assert 'name="skill" value="frontend-design" checked' in form


# ------------------------------------------------------------- frontmatter


@pytest.mark.parametrize("text, meta, body", [
    ("Just a body.\n", {}, "Just a body."),
    ("---\nname: x\nno closing fence\n", {}, "---\nname: x\nno closing fence"),
    ("---\r\nname: a\r\ndescription: b\r\n---\r\nBody\r\nline 2\r\n", {"name": "a", "description": "b"},
     "Body\nline 2"),
    ("﻿---\nname: \"quoted: \\\"x\\\"\"\ndescription: 'it''s'\n---\nB", {"name": 'quoted: "x"', "description": "it's"},
     "B"),
    ("---\ntools: Read, Grep\n---\n", {"tools": "Read, Grep"}, ""),
    ("---\ntools: [Read, \"Bash\"]\n---\n", {"tools": ["Read", "Bash"]}, ""),
    ("---\ntools:\n  - Read\n  - Edit\nmodel: opus # strong\n---\n", {"tools": ["Read", "Edit"], "model": "opus"}, ""),
    ("---\nweird-key: 1\ncolor: blue\n  indented: skipped\nnot a pair\n---\nB", {"weird-key": "1", "color": "blue"}, "B"),
    ("---\ndescription: |\n  line one\n  line two\nname: n\n---\n", {"description": "line one\nline two", "name": "n"}, ""),
])
def test_frontmatter(text, meta, body):
    assert agent_import.frontmatter(text) == (meta, body)


def test_frontmatter_huge_body_is_fine_and_truncated_on_import(conn):
    body = "x" * 50000
    meta, parsed = agent_import.frontmatter("---\nname: big\n---\n" + body)
    assert meta == {"name": "big"} and parsed == body
    result = agent_import.to_form(conn, "---\nname: big\n---\n" + body, "big", "src")
    rules = result["form"]["instructions"]
    assert len(rules) <= agents.INSTRUCTIONS_MAX and rules.endswith("[Truncated by VibeTrack: the original was 50000 characters.]")
    assert any("cut to 8000" in n for n in result["notes"])
    store.clean_agent_fields({"instructions": rules})


def test_mapping_a_claude_code_agent(conn):
    store.create_agent(conn, "code-reviewer")
    result = agent_import.to_form(conn, AGENT_MD, "fallback", "https://github.com/o/r/blob/main/a.md")
    form = result["form"]
    assert form["name"] == "code-reviewer 2"
    assert len(form["role"]) <= agents.ROLE_MAX and form["role"].startswith("Reviews code for bugs")
    assert form["model"] == "sonnet" and form["permission_mode"] == "acceptEdits"
    checked, custom = access.split(form["allowed_tools"])
    assert checked == {"files", "shell"} and custom == "Read Grep"
    assert form["instructions"] == "You review code. Report findings with file and line."
    weird = agent_import.to_form(conn, "---\nmodel: x y\ntools: Bash(rm -rf *), mcp__s__t, WebFetch\n---\nB", "f", "s")
    assert weird["form"]["model"] == "" and weird["form"]["name"] == "f"
    assert access.split(weird["form"]["allowed_tools"]) == ({"web"}, "")
    assert any("Bash(rm -rf *)" in n and "mcp__s__t" in n for n in weird["notes"])
    assert agent_import.to_form(conn, "---\nmodel: inherit\n---\n", "f", "s")["form"]["model"] == ""


# ------------------------------------------------------------ local import


def test_local_import_lists_previews_and_creates(client, conn, config, home):
    (config / "agents").mkdir()
    (config / "agents" / "reviewer.md").write_text(AGENT_MD)
    (config / "agents" / "notes.txt").write_text("ignored")
    repo = home / "repo"
    (repo / ".claude" / "agents").mkdir(parents=True)
    (repo / ".claude" / "agents" / "qa.md").write_text("---\nname: qa-bot\ndescription: Tests things\n---\nTest it.")
    store.create_project(conn, "Site", "SITE", [str(repo)])

    page = client.get("/agents/import").text
    assert "code-reviewer" in page and "qa-bot" in page and "notes.txt" not in page
    assert "Tests things" in page and "Site" in page
    found = agent_import.local_files(conn)
    assert [f["file"] for f in found] == ["reviewer.md", "qa.md"]

    preview = client.get("/agents/import/preview", params={"path": found[0]["path"]})
    assert preview.status_code == 200
    assert "instructions for an agent that runs unattended" in preview.text
    assert "You review code." in preview.text and "Edits only" in preview.text
    assert client.get("/agents/import/preview", params={"path": str(home / "secret.md")}).status_code == 404
    assert client.get("/agents/import/preview", params={"path": "/etc/passwd"}).status_code == 404

    filled = post(client, "/agents/import/use", {
        "name": "code-reviewer", "role": "Reviews code", "model": "sonnet", "allowed_tools": "Bash Read",
        "instructions": "You review code.", "source": found[0]["path"], "note": "A note for you.",
    })
    assert filled.status_code == 200
    assert 'name="permission_mode" value="acceptEdits" checked' in filled.text
    assert agent_import.IMPORTED_NOTE in filled.text and "A note for you." in filled.text
    assert f'name="source" value="{found[0]["path"]}"' in filled.text
    assert 'name="tool_preset" value="shell" checked' in filled.text
    assert len(agents.all_agents(conn)) == 1  # nothing saved yet

    created = post(client, "/agents", {"name": "code-reviewer", "permission_mode": "acceptEdits",
                                       "instructions": "You review code.", "source": found[0]["path"]})
    assert created.status_code == 303
    row = store.find_agent(conn, "code-reviewer")
    assert row["source"] == found[0]["path"] and row["permission_mode"] == "acceptEdits"
    cards = client.get("/agents").text
    assert "Imported from" in cards and found[0]["path"] in cards
    # editing never changes where it came from
    post(client, f"/agents/{row['id']}", {"name": "renamed", "permission_mode": "auto"})
    assert agents.get(conn, row["id"])["source"] == found[0]["path"]


def test_oversized_local_file_is_refused(client, conn, config):
    (config / "agents").mkdir()
    (config / "agents" / "big.md").write_text("---\nname: big\n---\n" + "x" * (agent_import.FILE_MAX + 10))
    path = agent_import.local_files(conn)[0]["path"]
    response = client.get("/agents/import/preview", params={"path": path})
    assert response.status_code == 422 and "larger than 200 KB" in response.text


# ------------------------------------------------------------- link import


RAW = "https://raw.githubusercontent.com/o/r/main/agents/rev.md"
BLOB = "https://github.com/o/r/blob/main/agents/rev.md"
API = "https://api.github.com/repos/o/r/contents/agents?ref=main"
TREE = "https://github.com/o/r/tree/main/agents"


def test_link_to_a_file(client, conn, net):
    net.add(RAW, AGENT_MD.encode())
    response = post(client, "/agents/import/link", {"url": BLOB})
    assert response.status_code == 200 and net.calls == [RAW]
    assert "instructions for an agent that runs unattended" in response.text
    assert f'href="{BLOB}"' in response.text and "github.com/o/r/blob/main/agents/rev.md" in response.text
    assert "You review code." in response.text and "Create agent" in response.text
    assert f'name="source" value="{BLOB}"' in response.text
    filled = post(client, "/agents/import/use", {"name": "code-reviewer", "instructions": "x", "source": BLOB})
    assert 'name="permission_mode" value="acceptEdits" checked' in filled.text
    assert post(client, "/agents", {"name": "rev", "permission_mode": "acceptEdits", "source": BLOB}).status_code == 303
    assert store.find_agent(conn, "rev")["source"] == BLOB
    assert f'Imported from <a href="{BLOB}" rel="noopener noreferrer" target="_blank">github.com/o/r/blob' in (
        client.get("/agents").text)
    # a raw link works as is
    net.calls.clear()
    assert post(client, "/agents/import/link", {"url": RAW}).status_code == 200 and net.calls == [RAW]


def test_link_to_a_folder(client, net):
    listing = [
        {"name": "rev.md", "type": "file", "size": 100, "html_url": BLOB},
        {"name": "big.md", "type": "file", "size": 300000, "html_url": "https://github.com/o/r/blob/main/agents/big.md"},
        {"name": "README.txt", "type": "file", "size": 1, "html_url": "https://github.com/o/r/blob/main/README.txt"},
        {"name": "sub", "type": "dir", "size": 0, "html_url": "https://github.com/o/r/tree/main/agents/sub"},
        {"name": "evil.md", "type": "file", "size": 1, "html_url": "https://evil.example/x.md"},
    ] + [{"name": f"a{n}.md", "type": "file", "size": 1, "html_url": f"https://github.com/o/r/blob/main/a{n}.md"}
         for n in range(250)]
    net.add(API, json.dumps(listing).encode())
    response = post(client, "/agents/import/link", {"url": TREE})
    assert response.status_code == 200 and net.calls == [API]
    text = response.text
    assert "rev.md" in text and "Larger than 200 KB" in text
    assert "README.txt" not in text and "evil.example" not in text and ">sub<" not in text
    assert text.count("Preview</button>") == agent_import.LIST_MAX - 1  # big.md has no button
    assert "52 more files are not listed." in text


def test_link_errors_are_readable(client, net):
    response = post(client, "/agents/import/link", {"url": "https://github.com/o/r/blob/main/missing.md"})
    assert response.status_code == 422 and "Not found on GitHub" in response.text
    limited = urllib.error.HTTPError(API, 403, "Forbidden",
                                     {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000000"}, None)
    net.add(API, error=limited)
    response = post(client, "/agents/import/link", {"url": TREE})
    assert response.status_code == 422 and "limit for requests without a login is used up" in response.text
    net.add(RAW, error=urllib.error.URLError("timed out"))
    assert "did not answer within 15 seconds" in post(client, "/agents/import/link", {"url": BLOB}).text
    net.add(RAW, error=urllib.error.URLError("nodename nor servname provided"))
    assert "Could not reach GitHub" in post(client, "/agents/import/link", {"url": BLOB}).text


@pytest.mark.parametrize("url, message", [
    ("http://github.com/o/r/blob/main/a.md", "Only https://"),
    ("https://gitlab.com/o/r/-/blob/main/a.md", "Only links to github.com"),
    ("https://github.com.evil.example/o/r/blob/main/a.md", "Only links to github.com"),
    ("https://user@github.com/o/r/blob/main/a.md", "Only links to github.com"),
    ("https://github.com:8443/o/r/blob/main/a.md", "Only links to github.com"),
    ("file:///etc/passwd", "Only https://"),
    ("https://github.com/o/r/blob/main/script.sh", "Only Markdown"),
    ("https://github.com/o/r/blob/main/a%2F..%2Fb.md", "not allowed"),
    ("https://api.github.com/repos/o/r/contents/a.md", "github.com address"),
    ("", "Paste a link"),
])
def test_bad_links_are_refused_without_a_request(client, net, url, message):
    response = post(client, "/agents/import/link", {"url": url})
    assert response.status_code == 422 and message in response.text
    assert net.calls == []


def test_redirects_to_other_hosts_are_refused(client, net):
    handler = agent_import.SameHostsOnly()
    request = urllib.request.Request(RAW)
    with pytest.raises(agent_import.Refused):
        handler.redirect_request(request, None, 302, "Found", {}, "https://evil.example/x.md")
    with pytest.raises(agent_import.Refused):
        handler.redirect_request(request, None, 302, "Found", {}, "http://github.com/x.md")
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://raw.githubusercontent.com/o/r/x.md")
    # and the final address of a response is checked too
    net.add(RAW, AGENT_MD.encode(), final_url="https://evil.example/x.md")
    response = post(client, "/agents/import/link", {"url": BLOB})
    assert response.status_code == 422 and "Only links to github.com" in response.text


def test_oversized_files_are_refused(client, net):
    net.add(RAW, b"x" * (agent_import.FILE_MAX + 1))
    response = post(client, "/agents/import/link", {"url": BLOB})
    assert response.status_code == 422 and "larger than 200 KB" in response.text
    net.add(RAW, b"small", headers={"Content-Length": str(agent_import.FILE_MAX * 10)})
    response = post(client, "/agents/import/link", {"url": BLOB})
    assert response.status_code == 422 and "larger than 200 KB" in response.text


def test_import_posts_need_the_token(client, conn, net):
    net.add(RAW, AGENT_MD.encode())
    assert client.post("/agents/import/link", data={"url": BLOB}).status_code == 403
    assert client.post("/agents/import/link", data={"url": BLOB, "_token": "nope"}).status_code == 403
    assert client.post("/agents/import/use", data={"name": "x"}).status_code == 403
    assert client.post("/agents", data={"name": "x", "source": BLOB}).status_code == 403
    assert net.calls == [] and len(agents.all_agents(conn)) == 1
    # GETs never fetch
    client.get("/agents/import")
    client.get("/agents/import/use")
    assert net.calls == []


def test_imported_text_is_escaped(client, conn, net, config):
    evil = "---\nname: <b>x</b>\ndescription: <script>alert(1)</script>\n---\n<script>alert(2)</script>\n<img src=x onerror=alert(3)>"
    net.add(RAW, evil.encode())
    preview = post(client, "/agents/import/link", {"url": BLOB}).text
    (config / "agents").mkdir()
    (config / "agents" / "evil.md").write_text(evil)
    listing = client.get("/agents/import").text
    local = client.get("/agents/import/preview", params={"path": agent_import.local_files(conn)[0]["path"]}).text
    filled = post(client, "/agents/import/use", {"name": "<b>x</b>", "role": "<script>alert(1)</script>",
                                                 "instructions": "<script>alert(2)</script>", "source": BLOB}).text
    for text in (preview, listing, local, filled):
        assert "<script>alert" not in text and "<b>x</b>" not in text and "<img src=x" not in text
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in preview


def test_source_links_only_for_github():
    assert agent_import.source_link(BLOB) == {"label": "github.com/o/r/blob/main/agents/rev.md", "href": BLOB}
    assert agent_import.source_link("https://evil.example/x") == {"label": "https://evil.example/x", "href": None}
    assert agent_import.source_link("~/.claude/agents/a.md") == {"label": "~/.claude/agents/a.md", "href": None}
    assert agent_import.source_link(None) is None


# --------------------------------------------------------------- migration


def test_a_database_at_the_previous_version_gets_the_source_column(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    previous = len(db.MIGRATIONS) - 1
    for script in db.MIGRATIONS[:previous]:
        db.apply_migration(old, script)
    old.execute(f"PRAGMA user_version = {previous}")
    old.execute("INSERT INTO agents (name, created_at, updated_at) VALUES ('Old', 1, 1)")
    old.close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert [tuple(r) for r in conn.execute("SELECT name, source FROM agents ORDER BY id")] == [
        ("Claude", None), ("Old", None)]
    agent = store.create_agent(conn, "New", source="https://github.com/o/r/blob/main/a.md")
    assert agents.get(conn, agent)["source"] == "https://github.com/o/r/blob/main/a.md"
    with pytest.raises(store.Invalid):
        store.create_agent(conn, "Bad", source="x\ny")
    conn.close()


# ------------------------------------------- the older agent tests, installed


def test_existing_agent_flow_works_with_the_new_routes(client, conn):
    created = post(client, "/agents", {
        "name": "Backend", "role": "Backend engineer", "color": "3", "model": "sonnet", "effort": "high",
        "permission_mode": "acceptEdits", "tool_preset": ["shell", "browser"], "allowed_tools": "Read",
        "instructions": "Tests first.",
    })
    assert created.status_code == 303
    agent = store.find_agent(conn, "Backend")
    assert (agent["color"], agent["model"], agent["allowed_tools"], agent["use_browser"]) == (3, "sonnet", "Bash Read", 1)
    form = client.get(f"/agents/{agent['id']}/edit").text
    assert 'name="tool_preset" value="shell" checked' in form
    assert 'name="tool_preset" value="browser" aria-describedby="browser-hint" checked' in form
    assert 'name="effort" value="high" checked' in form and 'name="color" value="3" checked' in form
    assert 'name="model_pick" value="sonnet" checked' in form and "Tests first." in form
    assert client.get("/agents/99/edit").status_code == 404
    evil = store.create_agent(conn, "<b>x</b>", "<script>alert(1)</script>", instructions="<script>x</script>")
    for url in ("/agents", f"/agents/{evil}/edit", "/agents/new", "/agents/new?blank=1"):
        text = client.get(url).text
        assert "<script>alert" not in text and "<b>x</b>" not in text, url


def test_agents_roles_and_skills_are_grouped_by_direction(client, conn):
    """Every role and every skill of the pack has a direction; the Agents
    page, the gallery and the skills of the form show them in those groups."""
    assert {r["area"] for r in roles.load()} == {"engineering", "design", "marketing", "product"}
    grouped = [name for names in roles.SKILL_AREAS.values() for name in names]
    assert sorted(roles.PACK_PREFIX + n for n in grouped) == roles.pack_skills() and len(set(grouped)) == len(grouped)
    for title, area in (("Backend engineer", "engineering"), ("UI/UX designer", "design"), ("Copywriter", "marketing"),
                        ("Growth marketer: YouTube and SEO", "marketing"), ("Product Owner", "product"),
                        ("Technical writer", "engineering"), ("General", "general"), ("", "general")):
        assert agents.guess_area(title) == area, title
    made = store.create_agent(conn, "Pixel", role="Brand designer")
    assert agents.get(conn, made)["area"] == "design"  # nobody picked: from the role's title
    store.create_agent(conn, "Ada", role="Backend engineer", area="product")
    page = client.get("/agents").text
    assert page.index('id="agent-group-design"') < page.index('id="agent-group-product"')
    assert 'id="agent-group-marketing"' not in page  # an empty group is not shown
    gallery = client.get("/agents/new").text
    assert gallery.index('id="role-group-engineering"') < gallery.index('id="role-group-design"') \
        < gallery.index('id="role-group-marketing"') < gallery.index('id="role-group-product"') \
        < gallery.index('id="role-group-own"')
    form = client.get(f"/agents/{made}/edit").text
    assert 'name="area" value="design" checked' in form
    assert form.index('id="skills-design"') < form.index('id="skills-engineering"')  # the agent's own direction first
    assert 'value="vibetrack:brand-identity"' in form and ">brand-identity</span>" in form
    with pytest.raises(store.Invalid):
        store.update_agent(conn, made, area="sales")
    store.update_agent(conn, made, name="Pixel 2")  # the direction stays when it is not sent
    assert agents.get(conn, made)["area"] == "design"
