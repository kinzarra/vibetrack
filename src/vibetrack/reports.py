"""Where agents keep what they write for the owner, not for the product.

An SEO audit, a research note, a content plan: a file of that kind used to be
saved under `marketing/` in the task's repository, so it travelled with the
code (a branch, a pull request, the main branch of a backend). Every project
has a folder of its own for them instead, `<home>/reports/<KEY>/`: a run gets
it as one more working folder (`--add-dir`), is told to save such files
there, and the dashboard opens them like any file of the run (runfiles.py,
under the name `@reports/...`).
"""

from __future__ import annotations

import re
from pathlib import Path

from vibetrack import access, paths

FOLDER = "reports"
VIRTUAL = "@reports"  # how a file of this folder is named in the dashboard's addresses
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
NOTE = """\
# Where reports go
Anything you write for the owner and not for the product itself (a report, an audit, a plan, research, a draft of \
texts to review) is saved under {folder}, never in a repository: a repository holds only what ships. This replaces \
any rule or skill that says to save such a file in the repository (for example under `marketing/`): keep the same \
sub-folders and file names, under this folder. Name the file by its full path in your answer. Earlier reports of \
this project are there too: read them before repeating the work. Change a repository only when the task asks for a \
change of the product (code, pages, texts of the site)."""


def root() -> Path:
    return paths.home() / FOLDER


def folder(conn, project_id, make: bool = True) -> Path | None:
    """The project's reports folder (made when missing), or None for a project without a usable key."""
    row = conn.execute("SELECT key FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None or not KEY_RE.fullmatch(row["key"] or ""):
        return None
    path = root() / row["key"]
    if make:
        try:
            path.mkdir(mode=paths.PRIVATE_DIR, parents=True, exist_ok=True)
        except OSError:
            return None
    return path


def note(path: Path) -> str:
    return NOTE.format(folder=f"`{path}`")


def with_access(settings: dict, path: Path) -> dict:
    """An agent that may change files only under some paths (`Edit(marketing/**)`)
    may write its reports here as well; any other agent is left as it is."""
    place = str(path.resolve())
    if " " in place or not access.files_narrowed(settings.get("permission_mode"), settings.get("allowed_tools")):
        return settings
    rule = f"Edit(/{place}/**)"  # `//path` is an absolute path in a permission rule
    if rule in access.tokens(settings.get("allowed_tools")):
        return settings
    return {**settings, "allowed_tools": f"{settings['allowed_tools']} {rule}"}
