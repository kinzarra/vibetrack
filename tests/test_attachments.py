"""Attachments on disk: images made smaller, files stored once per content,
the old layout moved, and the originals of long-closed tasks archived."""

import io
import json
import random
import sys
import threading
from pathlib import Path

import pytest
from conftest import logged_in, plain_project
from PIL import Image, ImageDraw

from vibetrack import attachments, cli, db, housekeeping, launchd, mcp_server, runner, settings, store
from vibetrack.web.app import create_app

FAKE_CLAUDE = Path(__file__).parent / "fake_claude.py"
PORT = 7878
BASE = f"http://127.0.0.1:{PORT}"
DAY = 86400


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBETRACK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VIBETRACK_PORT", raising=False)
    for setting in settings.SETTINGS.values():
        monkeypatch.delenv(setting.env, raising=False)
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


def task(conn, project, title="t"):
    return store.create_task(conn, project, title, "look at the files")


def screenshot(width=2560, height=1600) -> bytes:
    """A Retina-sized screenshot-like PNG of about 2.5 MB: a gradient, a
    sidebar, coloured boxes, lines of text and a little noise."""
    rnd = random.Random(1)
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        draw.line([(0, y), (width, y)], fill=(240 - y * 30 // height, 244 - y * 20 // height, 250))
    draw.rectangle([0, 0, 360, height], fill=(32, 36, 48))
    for _ in range(400):
        x, y = rnd.randrange(380, width - 300), rnd.randrange(0, height - 40)
        draw.rounded_rectangle([x, y, x + rnd.randrange(80, 300), y + rnd.randrange(20, 120)], 8,
                               fill=tuple(rnd.randrange(60, 255) for _ in range(3)))
    for _ in range(500):
        x, y = rnd.randrange(0, width - 400), rnd.randrange(0, height - 20)
        draw.text((x, y), "".join(rnd.choice("abcdefghij klmnop QRSTUV 0123") for _ in range(40)), fill=(20, 20, 30))
    image = Image.blend(image, Image.effect_noise((width, height), 14).convert("RGB"), 0.008)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def png(size=(40, 30), color=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def stored_files() -> list[Path]:
    return sorted(p for p in attachments.root().iterdir() if p.is_file())


# ------------------------------------------------------------ compression


def test_a_retina_screenshot_is_stored_small_and_the_agent_gets_a_working_path(conn, project):
    data = screenshot()
    assert Image.open(io.BytesIO(data)).size == (2560, 1600) and len(data) > 2_000_000
    task_id = task(conn, project)
    store.add_attachment(conn, task_id, "Screenshot 2026-12-01.png", data)

    (row,) = attachments.rows(conn, task_id)
    path = attachments.file_path(row)
    assert row["size"] <= 400 * 1024 and row["original_size"] == len(data)
    assert path.stat().st_size == row["size"] and path.name == f"{row['sha256']}.webp"
    assert row["mime"] == "image/webp"
    with Image.open(path) as image:
        assert image.size == (1600, 1000)

    note = attachments.prompt_note(conn, task_id)
    assert str(path) in note and "Screenshot 2026-12-01.png" in note
    run_id = store.run_now(conn, task_id)
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    summary = conn.execute("SELECT summary FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
    assert str(path) in summary  # the fake claude echoes its prompt


def test_jpeg_fallback_when_webp_is_missing(monkeypatch):
    monkeypatch.setattr(attachments, "has_webp", lambda: True)
    data = screenshot(2000, 1200)
    monkeypatch.setattr(attachments, "has_webp", lambda: False)
    out, mime = attachments.compress(data)
    assert mime == "image/jpeg" and attachments.sniff_image(out) == "image/jpeg" and len(out) < len(data)
    with Image.open(io.BytesIO(out)) as image:
        assert max(image.size) == 1600


def test_gifs_animations_small_images_and_other_files_stay_as_they_are(monkeypatch):
    gif = io.BytesIO()
    frames = [Image.new("RGB", (2000, 2000), c) for c in ((255, 0, 0), (0, 255, 0))]
    frames[0].save(gif, "GIF", save_all=True, append_images=frames[1:])
    assert attachments.compress(gif.getvalue()) == (gif.getvalue(), "image/gif")

    animated = io.BytesIO()
    frames[0].save(animated, "PNG", save_all=True, append_images=frames[1:])  # APNG
    assert attachments.compress(animated.getvalue())[0] == animated.getvalue()

    small = png((300, 200))
    with monkeypatch.context() as patch:  # a conversion that would come out larger keeps the original
        patch.setattr(attachments, "_encode", lambda image, quality: (b"x" * (len(small) + 1), "image/webp"))
        assert attachments.compress(small) == (small, "image/png")

    broken = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    assert attachments.compress(broken) == (broken, "image/png")
    for text in (b"plain notes", b'{"log": 1}\n' * 1000):
        assert attachments.compress(text) == (text, None)


def test_the_size_limit_applies_to_the_file_as_sent(conn, project):
    task_id = task(conn, project)
    with pytest.raises(store.Invalid, match="larger than"):
        store.add_attachment(conn, task_id, "big.png", b"\x89PNG\r\n\x1a\n" + b"x" * attachments.MAX_BYTES)
    assert attachments.rows(conn, task_id) == []


# ------------------------------------------------------------ one copy per content


def test_the_same_file_is_stored_once_and_outlives_one_of_its_tasks(conn, project):
    first, second = task(conn, project, "a"), task(conn, project, "b")
    data = screenshot(1800, 1000)
    store.add_attachment(conn, first, "a.png", data)
    store.add_attachment(conn, second, "copy of a.png", data)
    store.add_attachment(conn, second, "notes.txt", b"the same notes")
    store.add_attachment(conn, first, "notes.md", b"the same notes")  # same bytes, other extension

    (a,), (b,) = [[r for r in attachments.rows(conn, t) if r["mime"]] for t in (first, second)]
    assert a["stored"] == b["stored"] and a["sha256"] == b["sha256"]
    assert len([p for p in stored_files() if p.suffix == ".webp"]) == 1
    (md,) = [attachments.file_path(r) for r in attachments.rows(conn, first) if r["name"] == "notes.md"]
    assert len(stored_files()) == 3  # the image, notes.txt and notes.md

    store.delete_task(conn, first)
    assert attachments.file_path(b).is_file()  # the second task still has it
    assert not md.exists()  # only the first task used it
    assert len(stored_files()) == 2

    store.delete_attachment(conn, b["id"])
    assert not attachments.file_path(b).exists()
    store.delete_task(conn, second)
    assert stored_files() == []


def test_deleting_a_project_keeps_files_another_project_uses(conn, project, home):
    other_repo = home / "other"
    other_repo.mkdir()
    other = plain_project(conn, "Other", "OTH", [str(other_repo)])
    data = png((300, 200))
    store.add_attachment(conn, task(conn, project), "x.png", data)
    keep = store.add_attachment(conn, task(conn, other), "x.png", data)
    store.delete_project(conn, project)
    assert attachments.file_path(store.get_attachment(conn, keep)).is_file()


# ------------------------------------------------------------ migration


def legacy(conn, task_id: int, name: str, data: bytes) -> int:
    """A row and a file the way versions before 0.5 stored them."""
    attachment_id = conn.execute(
        "INSERT INTO attachments (task_id, name, stored, mime, size, created_at) VALUES (?, ?, '', ?, ?, 1)",
        (task_id, name, attachments.sniff_image(data), len(data)),
    ).lastrowid
    stored = f"{attachment_id}-{name}"
    folder = attachments.task_dir(task_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / stored).write_bytes(data)
    conn.execute("UPDATE attachments SET stored = ? WHERE id = ?", (stored, attachment_id))
    return attachment_id


def test_old_attachments_move_to_the_shared_layout_without_loss(conn, project):
    first, second = task(conn, project, "a"), task(conn, project, "b")
    shot = screenshot(1700, 900)
    files = {
        legacy(conn, first, "shot.png", shot): shot,
        legacy(conn, second, "same shot.png", shot): shot,
        legacy(conn, second, "log.txt", b"line\n" * 100): b"line\n" * 100,
    }
    gone = legacy(conn, first, "lost.txt", b"x")
    (attachments.task_dir(first) / f"{gone}-lost.txt").unlink()
    before = {i: attachments.prompt_note(conn, t) for i, t in ((1, first), (2, second))}
    assert all("/attachments/" in note for note in before.values())

    result = attachments.migrate_files(conn)
    assert result == {"moved": 3, "missing": 1, "failed": 0}
    for attachment_id, data in files.items():
        row = store.get_attachment(conn, attachment_id)
        path = attachments.file_path(row)
        assert path.read_bytes() == data  # byte for byte: migration never recompresses
        assert path.parent == attachments.root() and row["size"] == len(data)
    assert not attachments.task_dir(second).exists()  # emptied and removed
    assert not attachments.task_dir(first).exists()
    assert len(stored_files()) == 2  # the two screenshots share one file
    assert store.get_attachment(conn, gone)["sha256"] is None  # left for a later look
    assert attachments.migrate_files(conn) == {"moved": 0, "missing": 1, "failed": 0}  # safe to run again


def test_a_failed_move_keeps_the_old_file(conn, project, monkeypatch):
    task_id = task(conn, project)
    attachment_id = legacy(conn, task_id, "a.txt", b"precious")
    old = attachments.task_dir(task_id) / f"{attachment_id}-a.txt"

    def broken(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(attachments, "write_atomic", broken)
        assert attachments.migrate_files(conn)["failed"] == 1
    assert old.read_bytes() == b"precious" and store.get_attachment(conn, attachment_id)["sha256"] is None
    assert str(old) in attachments.prompt_note(conn, task_id)  # still reaches the agent

    with monkeypatch.context() as patch:
        patch.setattr(attachments.db, "tx", broken)  # the copy is made, the row cannot be updated
        assert attachments.migrate_files(conn)["failed"] == 1
    assert old.read_bytes() == b"precious" and store.get_attachment(conn, attachment_id)["sha256"] is None

    assert attachments.migrate_files(conn)["moved"] == 1  # a later round finishes the job
    assert attachments.file_path(store.get_attachment(conn, attachment_id)).read_bytes() == b"precious"
    assert not old.exists()


def test_the_upgrade_adds_the_columns_and_closing_sets_closed_at(conn, project):
    task_id = task(conn, project)
    assert conn.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is None
    store.set_status(conn, task_id, "done")
    closed = conn.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
    assert closed and abs(closed - db.now()) < 5
    store.set_status(conn, task_id, "canceled")  # still closed: the date stays
    assert conn.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == closed
    store.set_status(conn, task_id, "todo")
    assert conn.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is None


# ------------------------------------------------------------ archive


def close_long_ago(conn, task_id: int, days: int) -> None:
    store.set_status(conn, task_id, "done")
    conn.execute("UPDATE tasks SET closed_at = ? WHERE id = ?", (db.now() - days * DAY, task_id))


def test_housekeeping_archives_long_closed_tasks_and_keeps_a_preview(conn, project):
    old, recent, active = task(conn, project, "old"), task(conn, project, "recent"), task(conn, project, "open")
    shot = screenshot(1800, 1100)
    store.add_attachment(conn, old, "shot.png", shot)
    store.add_attachment(conn, old, "notes.txt", b"notes for the old task")
    store.add_attachment(conn, recent, "shot.png", png((500, 400), (1, 2, 3)))
    shared = png((600, 400), (9, 9, 9))
    store.add_attachment(conn, old, "shared.png", shared)
    store.add_attachment(conn, active, "shared.png", shared)
    close_long_ago(conn, old, 61)
    close_long_ago(conn, recent, 10)
    old_paths = {r["name"]: attachments.file_path(r) for r in attachments.rows(conn, old)}

    out = housekeeping.run(conn)
    assert out["attachments"]["archived"] == 3

    rows = {r["name"]: r for r in attachments.rows(conn, old)}
    assert all(r["archived_at"] and r["kept_days"] == 61 for r in rows.values())
    assert not old_paths["shot.png"].exists() and not old_paths["notes.txt"].exists()
    assert old_paths["shared.png"].exists()  # the open task still uses it
    thumb = attachments.thumb_path(rows["shot.png"])
    assert thumb.is_file() and thumb.stat().st_size < 30 * 1024
    with Image.open(thumb) as image:
        assert max(image.size) <= attachments.THUMB_SIDE
    assert rows["notes.txt"]["thumb"] is None
    assert not any(r["archived_at"] for t in (recent, active) for r in attachments.rows(conn, t))

    note = attachments.prompt_note(conn, old)
    assert "/attachments/" not in note and str(thumb) not in note
    assert "shot.png" in note and "no longer available" in note and "does not bring them back" in note
    task_info = mcp_server.get_task(conn, str(old))["attachments"]
    assert all(a["archived"] and a["path"] is None for a in task_info)

    # opened again: the files do not come back, and the agent is told so
    store.set_status(conn, old, "todo")
    assert housekeeping.run(conn)["attachments"]["archived"] == 0
    assert "no longer available" in attachments.prompt_note(conn, old)
    run_id = store.run_now(conn, old)
    assert runner.execute(run_id, threading.Event(), runner.Registry()) == "ok"
    summary = conn.execute("SELECT summary FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
    assert "no longer available" in summary and "/attachments/" not in summary

    # deleting the last task that shows a preview deletes the preview
    store.delete_task(conn, old)
    assert not thumb.exists()


def test_attach_days_comes_from_the_settings_file_and_zero_keeps_everything(conn, project, monkeypatch):
    task_id = task(conn, project)
    store.add_attachment(conn, task_id, "a.txt", b"a")
    close_long_ago(conn, task_id, 20)
    assert housekeeping.attach_days() == 60
    assert housekeeping.run(conn)["attachments"]["archived"] == 0

    settings.save("attach_days", 0)
    close_long_ago(conn, task_id, 999)
    assert housekeeping.run(conn)["attachments"]["archived"] == 0

    settings.save("attach_days", 7)
    assert json.loads(settings.path().read_text()) == {"attach_days": 7}
    monkeypatch.setenv(housekeeping.ATTACH_DAYS_ENV, "0")  # the environment wins
    assert housekeeping.attach_days() == 0
    monkeypatch.setenv(housekeeping.ATTACH_DAYS_ENV, "nonsense")  # ignored
    assert housekeeping.attach_days() == 7
    assert housekeeping.run(conn)["attachments"]["archived"] == 1


def test_orphans_from_a_rolled_back_upload_are_swept(conn, project):
    task_id = task(conn, project)
    with pytest.raises(RuntimeError), db.tx(conn):
        store.add_attachment(conn, task_id, "a.txt", b"rolled back")
        raise RuntimeError
    (orphan,) = stored_files()
    assert attachments.sweep_orphans(conn) == 0  # young: might be an upload in flight
    assert attachments.sweep_orphans(conn, now=orphan.stat().st_mtime + 2 * 3600) > 0
    assert stored_files() == []


def test_launchd_carries_the_retention_settings(home, monkeypatch):
    monkeypatch.setenv("VIBETRACK_ATTACH_DAYS", "14")
    monkeypatch.setenv("VIBETRACK_LOG_DAYS", "bad")
    env = launchd.build_plist()["EnvironmentVariables"]
    assert env["VIBETRACK_ATTACH_DAYS"] == "14" and "VIBETRACK_LOG_DAYS" not in env


def test_status_and_config_commands(conn, project, capsys, monkeypatch):
    monkeypatch.setattr(launchd, "is_loaded", lambda: False)
    monkeypatch.setattr(cli.mcp_register, "is_registered", lambda: None)
    store.add_attachment(conn, task(conn, project), "a.txt", b"x" * 2048)
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "storage:   attachments 2 KB (0 B in closed tasks), logs" in out
    assert "attachments after a task closes 60 days" in out

    cli.main(["config", "attach_days", "30"])
    assert settings.days("attach_days") == 30
    cli.main(["config"])
    assert "attach_days    30" in capsys.readouterr().out
    cli.main(["config", "attach_days", "default"])
    assert settings.lookup("attach_days") == (60, "default")
    with pytest.raises(SystemExit):
        cli.main(["config", "attach_days", "-3"])


# ------------------------------------------------------------ the dashboard


@pytest.fixture
def client(home):
    app = create_app(PORT)
    return logged_in(app, BASE), app.state.token


def test_the_task_page_shows_the_stored_size_and_archived_previews(conn, project, client):
    web, token = client
    task_id = task(conn, project)
    shot = screenshot(1800, 1100)
    added = web.post(f"/tasks/{task_id}/attachments", data={"_token": token},
                     files=[("files", ("shot.png", shot, "image/png"))], headers={"HX-Request": "true"})
    assert added.status_code == 200
    (row,) = attachments.rows(conn, task_id)
    assert attachments.size_label(row["size"]) in added.text
    assert f"of {attachments.size_label(len(shot))}" in added.text  # what was sent

    image = web.get(f"/attachments/{row['id']}/shot.png")
    assert image.headers["content-type"] == "image/webp" and image.content == attachments.file_path(row).read_bytes()

    close_long_ago(conn, task_id, 75)
    housekeeping.run(conn)
    page = web.get(f"/tasks/{task_id}").text
    section = page.split('id="attachments"')[1].split("</section>")[0]
    assert "original deleted 75 days after the task was closed" in section
    assert "does not bring them back" in section
    preview = web.get(f"/attachments/{row['id']}/shot.png")
    assert preview.status_code == 200 and preview.headers["content-type"] == "image/webp"
    assert preview.content == attachments.thumb_path(store.get_attachment(conn, row["id"])).read_bytes()


def test_home_shows_storage_and_cleans_up_closed_tasks_now(conn, project, client):
    web, token = client
    closed, active = task(conn, project, "closed"), task(conn, project, "open")
    store.add_attachment(conn, closed, "a.txt", b"c" * 3000)
    store.add_attachment(conn, active, "b.txt", b"o" * 1000)
    store.set_status(conn, closed, "done")  # closed today: the age rule would keep it

    page = web.get("/").text
    assert 'id="storage-h"' in page and "Attachments" in page
    assert "3 KB of it in closed tasks" in page and 'hx-confirm="Delete the original attachments' in page

    assert web.post("/storage/clean", data={}, follow_redirects=False).status_code == 403  # token required
    done = web.post("/storage/clean", data={"_token": token, "next": "/"}, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/"
    (row,) = attachments.rows(conn, closed)
    assert row["archived_at"] and not attachments.file_path(row).exists()
    assert not attachments.rows(conn, active)[0]["archived_at"]
    assert "in closed tasks" not in web.get("/").text
