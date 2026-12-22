"""Pages do not repeat the slow parts: git, and reading Claude Code's config."""

import json
import subprocess

import pytest

from vibetrack import access, db, delivery, runchanges, store, worktree
from vibetrack.web import runlog, views


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    connection = db.connect()
    yield connection
    connection.close()


def test_the_board_works_out_overlaps_once(conn, tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    folder.mkdir()
    project = store.create_project(conn, "Site", "SITE", [str(folder)])
    for status in ("todo", "in_progress", "review"):
        store.create_task(conn, project, status, "p", status=status)
    calls = []
    monkeypatch.setattr(runchanges, "overlaps", lambda c: calls.append(1) or {})
    views.once_groups(conn)
    assert len(calls) == 1


def test_connector_names_are_read_once_per_version_of_the_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    config = tmp_path / ".claude.json"
    assert access.connectors() == []
    config.write_text(json.dumps({"mcpServers": {"linear": {}}}))
    assert access.connectors() == ["linear"]
    reads = []
    real = json.loads
    monkeypatch.setattr(access.json, "loads", lambda text: reads.append(1) or real(text))
    assert access.connectors() == ["linear"] and reads == []
    config.write_text(json.dumps({"mcpServers": {"linear": {}, "sentry": {}}}))
    assert access.connectors() == ["linear", "sentry"]
    config.write_text("not json, and longer than it was before")
    assert access.connectors() == []


def test_project_hosts_asks_git_once_per_folder(conn, tmp_path, monkeypatch):
    folders = []
    for name, url in (("a", "git@github.com:me/a.git"), ("b", "https://gitlab.com/me/b.git"), ("c", None)):
        folder = tmp_path / name
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
        if url:
            subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", url], check=True)
        folders.append(str(folder))
    project = store.create_project(conn, "Site", "SITE", folders)
    conn.execute("UPDATE projects SET delivery = 'pr' WHERE id = ?", (project,))
    calls = []
    real = worktree.run_git
    monkeypatch.setattr(worktree, "run_git", lambda *a, **k: calls.append(a) or real(*a, **k))
    assert delivery.project_hosts(conn) == ["github.com", "gitlab.com"]
    assert len(calls) == 3


def test_a_line_separator_inside_a_message_does_not_cut_the_event(tmp_path):
    """JSON may hold U+2028 as it is; `splitlines` cut the event there and the page showed raw JSON."""
    log = tmp_path / "run.jsonl"
    event = {"type": "assistant", "message": {"content": [{"type": "text", "text": "one\u2028two\u0085three"}]}}
    log.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
    lines, cut = runlog.read_tail(log)
    events, _ = runlog.parse_lines(lines)
    assert not cut and events == [{"kind": "text", "text": "one\u2028two\u0085three"}]
