"""Executes one run: a headless `claude -p` in the task's repository."""

import json
import re
import os
import queue
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from vibetrack import (
    access, actors, agents, attachments, db, delivery, deploys, keychain, mergequeue, paths, plans, repolock, reports, reviews, router,
    servers, siderepos, store, taskqueue, trust, usage, worktree,
)

MAX_ATTEMPTS = 3
RETRY_BACKOFF_SEC = 120
# How many times in a row an interrupted run is continued automatically. A
# limit, so a scheduler that keeps crashing cannot restart the agent forever.
MAX_CONTINUATIONS = 3
KILL_GRACE_SEC = 10
SUMMARY_LIMIT = 20000
BLOCKED_NO_REASON = "The agent reported it is blocked and gave no reason. Open the run to see what it did."
WORKTREES = paths.WORKTREES  # the data folder's sub-folder for run worktrees (paths.worktrees_dir)
# How long `cancel_run` waits for the process that owns a run to record the end.
CANCEL_WAIT_SEC = 15
ORPHAN_WAIT_SEC = 3
STOPPED_NOTE = "Run stopped by the user"
# What `execute` returns for a run left queued because another run holds one
# of its repositories (see repolock.py); the scheduler takes it on a later tick.
DEFERRED = "deferred"

# Tools that wait for a later turn; an unattended run has none (deny_rules).
UNATTENDED_TOOLS = ("ScheduleWakeup", "CronCreate", "Monitor")
# How long `claude` may stay up after its final message (a background task of
# its tools still running) before the run is closed by that message.
RESULT_GRACE = 30.0
# How long output is still read after `claude` itself has exited, while another
# process (an MCP server, a hook) keeps its output open.
EXIT_GRACE = 2.0
# The end of a run is written this many times, this far apart, before it counts
# as crashed: a database that is locked for a moment must not cost the result.
RECORD_TRIES = 3
RECORD_WAIT_SEC = 5.0
# A run stopped that way whose message has no RESULT line was not finished: the
# agent ended it to wait for its background task ("the render is going, I wait
# for the notification"). It is continued, not put in Review.
WAITED = "the agent ended its message to wait for a background task, which nothing resumes in an unattended run"
WAITED_NOTE = (
    "(This message comes from VibeTrack, not from the user.) Your last message ended while you were waiting for "
    "a background task of your tools, without the RESULT line. Nothing resumes you in this run: that background "
    "task was stopped with your message. Check where the work stands (a render or a deploy on a server may have "
    "gone on by itself), wait for what is left in the foreground (a loop with a Bash timeout of up to 10 "
    "minutes, repeated), finish the task and end with the RESULT line."
)

SYSTEM_NOTE = (
    "You are running unattended as a VibeTrack task: nobody can answer "
    "questions or approve prompts. Do the task, then finish with a short "
    "summary of the outcome. Write that summary, and every comment and report "
    "meant for the owner, in the language the task is written in. Work economically: read only the files the task "
    "needs, and while you iterate run only the tests that cover your change; "
    "run the full test suite once, before you finish. "
    "Your run ends with your final message: nothing wakes you up later. So "
    "wait for every command you need in the foreground (give a long test run "
    "or build a large Bash timeout, up to 10 minutes, or split it), never end a "
    "message while a background task of your tools is still running (a render "
    "or a deploy you wait for: poll it in the foreground, in a loop with a "
    "Bash timeout), and do not schedule wakeups. "
    "If the owner asks to start something and leave it up (a local server to "
    "look at the result, a preview), do it, never answer with steps to start "
    "it themselves: install what it needs, start it so that it outlives this "
    "run (`nohup <command> > <log file> 2>&1 &` in an ordinary shell command, "
    "not as a background task of your tools), wait until it answers, and give "
    "the address in your summary. The owner stops it on the Processes page. "
    "Data the owner gives you (attached files, exports, database rows, answers of "
    "their services) never goes into the repository: commit no data files (xlsx, "
    "csv, dumps, archives) and no real values from them in code, tests, fixtures, "
    "docs or commit messages; tests and examples use made-up values of the same "
    "shape. Never run `git push`: VibeTrack pushes your branch after it checked "
    "that the branch holds no such data. "
    "Commit your work to your branch and end with `RESULT: DONE`: then VibeTrack "
    "takes it further by itself. In a project that delivers by pull request it "
    "pushes the branch and opens (or updates) the pull request; otherwise the "
    "owner accepts it in Review and it is merged into the main branch. So never "
    "ask the owner to push, to open a pull request or to merge, never end with "
    "`RESULT: BLOCKED` for that, and never write that a pull request is missing "
    "because you cannot push or have no `gh`. The same goes for a deploy: a "
    "change of yours reaches production only after that merge, and a blocked "
    "run delivers nothing. When the rest of the task needs your change live (a "
    "rerun, a check on production), end with `RESULT: DONE`, and say in your "
    "summary what is to be done once it is deployed; never end blocked to wait "
    "for a deploy of your own branch. If a commit is refused, do not "
    "stop for it: leave the changes in your folder, VibeTrack commits what is "
    "left there when it takes the work further. "
    "End your final message with exactly one line: "
    "`RESULT: DONE` if the task was fully completed, or `RESULT: BLOCKED` if "
    "it was not (missing access or permissions, missing information, a step "
    "that failed). Never write DONE for work you could not do. If you were "
    "blocked by a missing tool or access, say which VibeTrack setting would "
    "fix it, by name: the \"Browser (Chrome)\" sticker for a website the "
    "user is signed in to, a connector sticker such as \"ahrefs\", the "
    "\"Shell\", \"Web\" or \"Edit files\" sticker, or the access mode. If an "
    "action was denied by the auto mode classifier (a command on a server, a "
    "production database), do not guess at the cause and do not look for "
    "another way to the same data: name the action and say that the owner can "
    "allow it in the project's \"Trusted actions\"."
)

# A person's notes on a plan, to the Product Owner session that wrote it.
PLAN_REPLY_NOTE = (
    "The person read your plan and wrote:\n\n{message}\n\n"
    "Answer with the revised plan: a short summary and exactly one ```json block "
    "in the same shape as before, then the RESULT line. Keep the plan in the "
    "language the epic is written in, unless the person asks for another."
)

# One run's log is the whole `claude` stream, which can hold base64 screenshots
# and whole files. A single event over LOG_LINE_MAX and anything past
# LOG_MAX_BYTES (characters, close enough) is left out of the file; the run's
# result event is always kept. The run itself is not affected.
LOG_MAX_BYTES = 32 * 1024 * 1024
LOG_LINE_MAX = 256 * 1024


class RunLog:
    """The log file of one run, with the size limits above. A file that cannot
    be written (a full disk) costs lines of the log, never the run."""

    def __init__(self, handle, limit: int | None = None, line_limit: int | None = None) -> None:
        self.handle = handle
        self.limit = LOG_MAX_BYTES if limit is None else limit
        self.line_limit = LOG_LINE_MAX if line_limit is None else line_limit
        self.size = 0
        self.skipped = 0
        self.skipped_chars = 0

    def write(self, line: str, essential: bool = False) -> None:
        if not essential and (len(line) > self.line_limit or self.size + len(line) > self.limit):
            self.skipped += 1
            self.skipped_chars += len(line)
            return
        try:
            self.handle.write(line)
            self.handle.flush()  # the run page follows the file while the run is live
        except OSError:
            self.skipped += 1
            self.skipped_chars += len(line)
            return
        self.size += len(line)

    def close(self) -> None:
        try:
            if self.skipped:
                note = {
                    "type": "vibetrack_note",
                    "text": f"{self.skipped} events ({self.skipped_chars // 1024} KB) are not in this log: "
                            "too large, past the size limit of a run log, or the disk was full.",
                }
                self.handle.write(json.dumps(note) + "\n")
        except OSError:
            pass
        finally:
            try:
                self.handle.close()
            except OSError:
                pass


# The line may carry a reason after the word ("RESULT: BLOCKED - no VIBETR-7").
VERDICT = re.compile(r"^[\s`*_>]*RESULT:\s*(DONE|BLOCKED)(?:\b.*)?$", re.IGNORECASE)


def split_verdict(text: str | None) -> tuple[str | None, str | None]:
    """Take the agent's `RESULT:` line off the end of its final message.
    Returns (outcome, text without that line); outcome is None if it is missing."""
    if not text:
        return None, text
    lines = text.rstrip().split("\n")
    for index in range(len(lines) - 1, max(len(lines) - 4, -1), -1):
        match = VERDICT.match(lines[index])
        if match:
            rest = "\n".join(lines[:index] + lines[index + 1:]).strip()
            return match.group(1).lower(), rest
        if lines[index].strip():
            break
    return None, text

# Set when the daemon itself was started from inside a Claude Code session;
# a child must not inherit its parent's session identity.
SESSION_ENV = (
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
)


def find_claude() -> str | None:
    override = os.environ.get("VIBETRACK_CLAUDE_BIN")
    if override:
        return override
    found = shutil.which("claude")
    if found:
        return found
    for candidate in ("~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        path = Path(candidate).expanduser()
        if path.exists():
            return str(path)
    return None


# VibeTrack runs on the user's Claude subscription login. A key that happens
# to be exported in the shell would silently switch unattended runs to paid
# API billing, so it is removed unless the user opts in.
API_KEY_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
USE_API_KEY_ENV = "VIBETRACK_USE_API_KEY"


def child_env() -> dict[str, str]:
    drop = set(SESSION_ENV)
    if os.environ.get(USE_API_KEY_ENV) != "1":
        drop.update(API_KEY_ENV)
    return {k: v for k, v in os.environ.items() if k not in drop}


def agent_env(project_id: int | None = None) -> dict[str, str]:
    """The environment of an agent's Claude process. It carries `VIBETRACK_AGENT_RUN=1`
    and the live data folder, so any VibeTrack code the agent runs (its own worktree's
    copy, a test) refuses to write to the live database; the MCP server, which
    is how the agent reports, is the one exception (see `db.allow_agent_writes`).
    A run of a project also gets the passwords of the databases it is given
    that the Keychain keeps (servers.run_env); the prompt names the variables."""
    kept = servers.run_env(project_id) if project_id is not None else {}
    return {**child_env(), **kept, db.AGENT_RUN_ENV: "1", db.LIVE_HOME_ENV: str(paths.home())}


def repos_note(repos: list[tuple[str, str | None]]) -> str | None:
    """For a project with several repositories: which folder is which. The
    first one is the working directory. Labels are user text, limited by
    `store.clean_label` to one short printable line, and given as data."""
    if len(repos) < 2:
        return None
    lines = ["This project has several repositories (labels are names the user gave them):"]
    for index, (path, label) in enumerate(repos):
        role = json.dumps(label, ensure_ascii=False) if label else "no label"
        where = " (working directory)" if index == 0 else ""
        lines.append(f"- {json.dumps(path, ensure_ascii=False)}: {role}{where}")
    return "\n".join(lines)


def other_folders(rows, place, root) -> list[tuple[str, str | None]]:
    """The project's folders after the working directory, as (path, label),
    the way the run gets them (`--add-dir`). A folder inside the git
    repository the run's worktree was made from (`place.top`; a monorepo with
    `backend` and `web` registered apart) is taken from the worktree `root`:
    the run then changes its own checkout, never the user's folder, and all
    of its work is in one branch. A folder below it that is a repository of
    its own (a submodule, a nested clone) is not in the worktree: it is used
    where it is, and held like that (`repolock.same_repository`)."""
    top = os.path.realpath(place.top) if place is not None and root is not None else None
    out: list[tuple[str, str | None]] = []
    for row in rows:
        path = row["path"]
        real = os.path.realpath(path)
        if top is not None and repolock.same_repository(real, top):
            path = os.path.normpath(os.path.join(str(root), os.path.relpath(real, top)))
        if all(path != seen for seen, _ in out):
            out.append((path, row["label"]))
    return out


SCOPE_NOTE = (
    "This task is limited to the working directory. Change, create and delete files only inside it. "
    "The project's other folders are given to you to read (an API, shared types, how something is "
    "built): leave them exactly as they are. If the task cannot be finished without a change outside "
    "the working directory, do not make that change: finish what belongs here, and say in your result "
    "exactly what is needed elsewhere and in which folder."
)


def scope_rules(cwd, root, others) -> list[str]:
    """Deny rules of a task limited to its own folder (`tasks.repo_only`):
    nothing outside the working directory may be edited. Inside the run's
    worktree `root` every entry beside the path down to `cwd` is denied by
    name (a rule for the whole worktree would deny `cwd` too: a deny rule
    beats any allow rule); the other folders are denied whole. Best effort,
    like `deny_rules`: a shell command can still write anywhere."""
    here = Path(cwd)
    rules: list[str] = []
    fenced = root is not None and Path(root) in here.parents
    if fenced:
        level = Path(root)
        for part in here.relative_to(root).parts:
            for entry in sorted(level.iterdir(), key=lambda e: e.name):
                if entry.name == part or set(entry.name) & set("()"):
                    continue
                rules.append(f"Edit(/{entry})")
                if entry.is_dir() and not entry.is_symlink():
                    rules.append(f"Edit(/{entry}/**)")
            level = level / part
    for folder in others:
        path = Path(folder)
        if path == here or path in here.parents or here in path.parents:
            continue
        if fenced and (path == Path(root) or Path(root) in path.parents):
            continue  # inside the worktree: denied above
        rules.append(f"Edit(/{path}/**)")
    return rules


def worktree_note(root: Path, branch: str, base: str) -> str:
    return (
        f"You are working in an isolated git worktree, {json.dumps(str(root))}, on the branch "
        f"{json.dumps(branch)}, made from commit {base[:12]}. It is not the user's own working copy: "
        "your changes stay here until the user reviews them. Stay on this branch (do not switch branches "
        "or push), and leave your work in the files here; committing it to this branch is fine."
    )


CONTINUE_NOTE = (
    "Continue this task from where you stopped. If you think it is already "
    "finished, check the result and say so.\n\nThe task:\n"
)
# The user's reply after reviewing the work, to the same session...
REPLY_NOTE = (
    "The user reviewed your work and replied:\n\n{message}\n\n"
    "Continue the task accordingly. End with the RESULT line as before."
)
# What the merge queue's message to the agent ends with (see mergequeue.py).
MERGE_END_NOTE = "\n\n(This message comes from VibeTrack's merge queue, not from the user.)"
# ...or, when that session cannot be resumed, to a fresh agent after the prompt.
PREVIOUS_LIMIT = 3000
# A run that continues work the subscription's usage limit cut off: the same
# session when it can be resumed, else a new agent that is told about the
# partial work (it is in the worktree when that was taken up again).
LIMIT_RESUME_NOTE = (
    "The subscription usage limit has been reset. Continue from where you stopped. "
    "If you think the task is already finished, check the result and say so."
)
LIMIT_FRESH_WORKTREE_NOTE = (
    "\n\nAn earlier agent worked on this task and was cut off by the subscription usage limit; "
    "its session cannot be continued. Its partial work is already in this worktree: run `git status` "
    "and `git diff --stat` (and `git log`) to see what is done, and continue from there instead of "
    "starting over."
)
LIMIT_FRESH_NOTE = (
    "\n\nAn earlier agent worked on this task and was cut off by the subscription usage limit; "
    "its session cannot be continued and its worktree is not available. Check what is already done "
    "before you start."
)


REVIEW_NOTE = """\
You are the reviewer of VibeTrack task {ref}: {title}. Review the work of {worker}; do not do it again and do not change any files.

The task:
{prompt}

What the agent reported:
{result}
{where}
Check that the work does what the task asks (read the changes, run the project's checks if that helps). Then give your verdict exactly once, with the VibeTrack MCP tool `review_task` (id "{ref}"):
- verdict "approve" when the task is done (a short comment is welcome);
- verdict "request_changes" with a body that says exactly what has to change: the text goes to {worker}, which continues the task.
(This message comes from VibeTrack, not from the user.) If the tool is not available, say so and end with `RESULT: BLOCKED`."""
REVIEW_WHERE = (
    "\nThe changes are on the branch {branch} (made from commit {base}); this folder is a checkout of it. "
    "`git diff {base}..HEAD` shows them.\n"
)


INTERACTIVE_NOTE = (
    "\n\nAn interactive Claude Code session worked on this task before you. "
    "Its last note:\n{note}"
)


def clip_previous(text: str) -> str:
    text = text.strip()
    return text[:PREVIOUS_LIMIT].rstrip() + " [cut]" if len(text) > PREVIOUS_LIMIT else text


def review_input(conn, run, task) -> str:
    """The prompt of a review run: the task, what its agent reported and where
    the changes are, and how to give the verdict."""
    ref = store.ref_of(conn, task["id"])
    work = conn.execute(
        "SELECT r.summary, r.error, r.branch, r.base_commit, a.name AS agent FROM runs r "
        "LEFT JOIN agents a ON a.id = r.agent_id WHERE r.task_id = ? AND r.trigger != 'review' "
        "AND r.status != 'queued' ORDER BY r.id DESC LIMIT 1", (task["id"],)).fetchone()
    note = conn.execute("SELECT c.body FROM comments c JOIN actors a ON a.id = c.actor_id "
                        "WHERE c.task_id = ? AND a.kind = 'agent' ORDER BY c.id DESC LIMIT 1", (task["id"],)).fetchone()
    result = (work["summary"] or work["error"]) if work else None
    result = clip_previous(result or (note["body"] if note else "") or "(nothing reported)")
    branch = conn.execute("SELECT branch, base_commit FROM runs WHERE task_id = ? AND branch IS NOT NULL "
                          "ORDER BY id DESC LIMIT 1", (task["id"],)).fetchone()
    where = REVIEW_WHERE.format(branch=branch["branch"], base=branch["base_commit"][:12]) if branch else ""
    return REVIEW_NOTE.format(ref=ref, title=task["title"], prompt=task["prompt"], result=result, where=where,
                              worker=(work["agent"] if work and work["agent"] else "the assignee"))


def run_input(conn, run, task, resume: bool, files_note: str, reused: bool = False, browser: bool = False) -> str:
    """What the run writes to the agent's stdin. `reused`: the run works in
    the worktree of the run it continues. `browser`: it has the browser."""
    if run["trigger"] == reviews.TRIGGER:
        return review_input(conn, run, task)
    if agents.field(run, "purpose") == deploys.PURPOSE:
        return deploys.prompt(conn, task, browser) + files_note  # the look at the live system after a deploy
    if agents.field(run, "purpose") == plans.PURPOSE and run["trigger"] != "limit":
        message = agents.field(run, "message")
        if resume and message:
            return PLAN_REPLY_NOTE.format(message=message)
        return plans.prompt(conn, task, message) + files_note
    if run["trigger"] == "limit":
        if resume:
            return LIMIT_RESUME_NOTE
        return task["prompt"] + files_note + (LIMIT_FRESH_WORKTREE_NOTE if reused else LIMIT_FRESH_NOTE)
    fixing = delivery.run_message(run, task, resume, files_note)
    if fixing is not None:
        return fixing  # the pull request watcher asks the agent to fix failing checks
    message = agents.field(run, "message")
    if mergequeue.is_merge_run(run) and message:
        # the merge queue asks the agent that did the task to settle something in its worktree
        return (message + MERGE_END_NOTE if resume
                else task["prompt"] + files_note + "\n\nYour changes were not merged yet:\n" + message + MERGE_END_NOTE)
    # A fresh agent after an interactive session gets that session's last note.
    # (`task` is the row read before this run claimed the task.)
    interactive = None if resume else store.interactive_note(conn, task)
    if not message:
        text = (CONTINUE_NOTE if resume else "") + task["prompt"] + files_note
        if interactive and interactive.strip():
            text += INTERACTIVE_NOTE.format(note=clip_previous(interactive))
        return text
    if resume:
        return REPLY_NOTE.format(message=message)
    text = task["prompt"] + files_note
    if interactive and interactive.strip():
        result = clip_previous(interactive)
    else:
        previous = conn.execute(
            "SELECT summary, error FROM runs WHERE task_id = ? AND id < ? AND trigger != 'review' "
            "AND (summary IS NOT NULL OR error IS NOT NULL) ORDER BY id DESC LIMIT 1",
            (task["id"], run["id"]),
        ).fetchone()
        result = clip_previous(previous["summary"] or previous["error"] or "") if previous else ""
    if result:
        return text + f"\n\nPrevious result:\n{result}\n\nThe user replied:\n{message}"
    return text + f"\n\nThe user added:\n{message}"


def deny_rules(task_id: int | None = None) -> list[str]:
    """Best-effort rules that keep an unattended run away from VibeTrack's own
    data and dashboard: the database, the login secret, the tokens of the
    connections (connections.py), run logs, other tasks' attachments, and shell commands that name the dashboard's address.

    These are Claude Code permission rules, not a sandbox: an agent with
    Shell can still reach the same files by another route (a script, a
    differently spelled path), and the Browser sticker drives the user's real
    Chrome, which is logged in to the dashboard. The task's own attachments
    stay readable, because the agent is asked to read them."""
    home = paths.home().resolve()
    root = "/" + str(home)  # `//path` is an absolute path in a permission rule
    rules = [
        f"Read({root}/vibetrack.db*)",
        f"Read({root}/secret*)",
        f"Read({root}/connections.json*)",  # the tokens for pull requests (connections.py)
        f"Read({root}/.connections-*)",  # one being written
        f"Read({root}/*.log)",
        f"Read({root}/*.log.*)",  # daemon.log.1, kept by housekeeping
        f"Read({root}/*.lock)",
        f"Read({root}/logs/**)",
    ]
    # Nothing in the data folder may be edited, except the worktrees: that is
    # where the run works, and a deny rule beats any allow rule, so a rule for
    # the whole folder would lock the agent out of its own checkout. Each
    # entry is denied by name instead, plus the files that appear while a run
    # is going (a rotated daemon log, the settings file, the logs folder).
    fixed = ("vibetrack.db*", "secret*", "connections.json*", ".connections-*", "*.log", "*.log.*", "*.lock",
             "settings.json*", "logs/**", "attachments/**")
    rules += [f"Edit({root}/{pattern})" for pattern in fixed]
    for entry in sorted(home.iterdir(), key=lambda e: e.name):
        if entry.name in (WORKTREES, reports.FOLDER):
            continue  # reports: the agents' own files for the owner (reports.py)
        rules.append(f"Edit({root}/{entry.name})")
        if entry.is_dir() and not entry.is_symlink():
            rules.append(f"Edit({root}/{entry.name}/**)")
    folder = home / "attachments"
    if folder.is_dir():
        # Files are shared by content (`<sha256>.<ext>`), so the folder is
        # readable and every file the task does not use is denied by name;
        # previews and the old per-task folders other than its own as well.
        own_dir = str(int(task_id)) if task_id is not None else None
        own = attachments.own_files(task_id) if task_id is not None else set()
        for entry in sorted(folder.iterdir(), key=lambda e: e.name):
            if entry.is_dir():
                if entry.name != own_dir:
                    rules.append(f"Read({root}/attachments/{entry.name}/**)")
            elif entry.name not in own:
                rules.append(f"Read({root}/attachments/{entry.name})")
    port = paths.web_port()
    for host in ("127.0.0.1", "localhost", "0.0.0.0"):
        rules.append(f"Bash(*{host}:{port}*)")
    rules += ["WebFetch(domain:127.0.0.1)", "WebFetch(domain:localhost)"]
    # Database passwords are in the login Keychain (keychain.py), and a run gets
    # only those of its project's databases, in its environment. `security` would
    # hand any of them out without asking, since it put them there: an agent
    # may not ask it, nor read the Keychain files.
    rules += ["Bash(*find-generic-password*)", "Bash(*find-internet-password*)", "Bash(*dump-keychain*)",
              f"Bash(*{keychain.SERVICE}*)", "Bash(*vibetrack.keychain*)", "Bash(*vibetrack import keychain*)",
              f"Read(/{Path.home().resolve()}/Library/Keychains/**)"]
    # Only VibeTrack pushes a run's branch, after it checked that the branch
    # holds none of the owner's data (datacheck.py); an agent never pushes.
    rules += ["Bash(git push:*)", "Bash(git push)"]
    # A run ends with the agent's final message (`claude --print`): nothing
    # wakes a scheduled wakeup or a cron job up, the process only hangs until
    # the time limit kills it.
    rules += [*UNATTENDED_TOOLS]
    return rules


def run_settings(task_id: int | None = None, deny: list[str] | None = None, trusted: str | None = None) -> str:
    """The `--settings` JSON of a run. Claude Code merges its deny list with
    the user's and the repository's, and a deny rule beats any allow rule.
    `deny` are the run's own rules on top (see `scope_rules`). `trusted` is
    the project's text for the safety check of the Auto mode (see trust.py);
    a deny rule still beats it."""
    settings: dict = {"permissions": {"deny": deny_rules(task_id) + list(deny or [])}}
    auto = trust.auto_mode(trusted)
    if auto:
        settings["autoMode"] = auto
    return json.dumps(settings, separators=(",", ":"), ensure_ascii=False)


def pick_model(conn, task, run, settings: dict, planning: bool) -> tuple[dict, str | None, str | None]:
    """The run's settings with a real model in place of "auto", the model and
    why it was picked (both recorded on the run; None when Claude Code's own
    default is used). A planning run reads only (see plans.py)."""
    if planning:
        settings = plans.run_settings(settings)
        explicit = agents.field(settings.get("agent"), "model") not in (None, "", router.AUTO)
        reason = "the Product Owner's model" if explicit else router.choose(conn, task, run, purpose="plan")[1]
        return settings, settings["model"], reason
    if settings.get("model") == router.AUTO:
        model, reason = router.choose(conn, task, run)
        return {**settings, "model": model}, model, reason
    if settings.get("model"):
        on_task = agents.field(task, "model") not in (None, "")
        return settings, settings["model"], "set on the task" if on_task else "the agent's model"
    return settings, None, None


# A command line holds about 1 MB on macOS, environment included, and the deny
# list grows with the attachments of all tasks: a longer one goes in a file.
SETTINGS_INLINE_MAX = 128 * 1024


def settings_value(settings: str, name: str) -> str:
    """What `--settings` gets: the JSON itself, or, when it is too long for a
    command line, the private file it is written to (in `logs`, which no
    agent may read or edit; housekeeping removes it with the old logs)."""
    if len(settings.encode()) <= SETTINGS_INLINE_MAX:
        return settings
    path = paths.logs_dir() / f"settings-{name}.json"
    paths.write_private(path, settings.encode())
    return str(path)


SKILL_PACK = Path(__file__).parent / "skill_pack"


def build_command(
    claude: str, task, session_id: str, extra_dirs: list[str], note: str | None = None,
    resume: bool = False, settings: dict | None = None, deny: list[str] | None = None,
    trusted: str | None = None,
) -> list[str]:
    """`settings` are the effective run settings from `agents.resolve`;
    without them the task's own settings are used. `deny` are permission
    rules of this run on top of the usual ones. `trusted` is what the
    project's owner lets agents do without asking (see trust.py).

    Values that come from the user go after `=` (`--model=x`), so a value can
    never be read as another flag; they are validated in `store` as well."""
    settings = settings or agents.plain(task)
    system = SYSTEM_NOTE
    for extra in (note, trust.prompt_note(trusted), agents.BROWSER_NOTE if settings["use_browser"] else None,
                  agents.role_note(settings)):
        if extra:
            system += "\n\n" + extra
    cmd = [
        claude,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        # the same agent continues its session, or a new one starts
        "--resume" if resume else "--session-id", session_id,
        "--name", f"vt-{task['id']}: {task['title']}"[:80],
        "--append-system-prompt", system,
        # Always explicit: without it a run would inherit `defaultMode` from
        # the user's or the repository's settings, possibly looser than ours.
        f"--permission-mode={access.cli_mode(settings['permission_mode'])}",
        "--settings=" + settings_value(run_settings(task["id"], deny, trusted), str(task["id"])),
    ]
    if settings["model"]:
        cmd.append(f"--model={settings['model']}")
    if settings["effort"]:
        cmd.append(f"--effort={settings['effort']}")
    if settings["allowed_tools"]:
        cmd.append(f"--allowed-tools={settings['allowed_tools']}")
    if settings["use_browser"]:
        cmd += ["--chrome"]
    if SKILL_PACK.is_dir():
        cmd.append(f"--plugin-dir={SKILL_PACK}")  # VibeTrack's own skills (roles.PACK), as `vibetrack:<name>`
    for directory in extra_dirs:
        cmd.append(f"--add-dir={directory}")
    return cmd


def kill_group(pid: int) -> None:
    """Terminate the child's whole process group (it runs in its own session)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig is signal.SIGTERM:
            deadline = threading.Event()
            for _ in range(KILL_GRACE_SEC * 10):
                try:
                    os.killpg(pid, 0)
                except (ProcessLookupError, PermissionError):
                    return
                deadline.wait(0.1)


class Registry:
    """Processes the daemon is running right now, so shutdown can stop them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: dict[int, subprocess.Popen] = {}

    def add(self, run_id: int, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[run_id] = proc

    def remove(self, run_id: int) -> None:
        with self._lock:
            self._procs.pop(run_id, None)

    def get(self, run_id: int) -> subprocess.Popen | None:
        with self._lock:
            return self._procs.get(run_id)

    def kill_all(self) -> None:
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            kill_group(proc.pid)


def execute(run_id: int, stopping: threading.Event, registry: Registry) -> str:
    """Run one queued run to completion. Returns the final status."""
    conn = db.connect()
    try:
        return _execute(conn, run_id, stopping, registry)
    finally:
        conn.close()


def prior_worktree(conn, session_id: str | None, place) -> dict | None:
    """The worktree of the run that owned `session_id`: where its session is
    kept and what a run that continues it works on. None if there is none, or
    it is not a worktree of the repository the run starts in now."""
    if not session_id or place is None:
        return None
    row = conn.execute(
        "SELECT worktree, branch, base_commit FROM runs WHERE session_id = ? AND worktree IS NOT NULL "
        "AND branch IS NOT NULL ORDER BY id DESC LIMIT 1", (session_id,),
    ).fetchone()
    if row is None or not row["branch"] or not row["base_commit"]:
        return None
    root = Path(row["worktree"])
    return {"root": root, "branch": row["branch"], "base": row["base_commit"],
            "cwd": worktree.cwd_in(root, place.prefix)}


def queue_worktree(conn, run, task_id: int, place) -> dict | None:
    """The worktree a run of the merge queue works in. A conflict or a failed
    check is settled in the merge worktree, where the merge is built (see
    mergequeue.py); a failed merge returned to the agent goes back to the
    worktree of the task's latest run with a branch. Either way, whether or
    not the agent's session can be continued there."""
    if place is None:
        return None
    if run["trigger"] == reviews.TRIGGER:
        # the reviewer reads the work where it was done (its branch, checked out again if the folder is gone)
        row = conn.execute(
            "SELECT id, worktree, branch, base_commit FROM runs WHERE task_id = ? AND branch IS NOT NULL "
            "AND base_commit IS NOT NULL AND trigger != 'review' ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return None
        root = Path(row["worktree"]) if row["worktree"] else worktree.run_dir(row["id"])
        return {"root": root, "branch": row["branch"], "base": row["base_commit"],
                "cwd": worktree.cwd_in(root, place.prefix), "shared": True}
    if agents.field(run, "purpose") in mergequeue.IN_MERGE_WORKTREE:
        root, branch = mergequeue.merge_place(conn, task_id)
        if not worktree.is_worktree_of(root, place.top):
            return None
        return {"root": root, "branch": branch, "base": worktree.head_commit(root),
                "cwd": worktree.cwd_in(root, place.prefix), "merge": True}
    row = conn.execute(
        "SELECT id, worktree, branch, base_commit FROM runs WHERE task_id = ? AND branch IS NOT NULL "
        "AND base_commit IS NOT NULL ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None:
        return None
    root = Path(row["worktree"]) if row["worktree"] else worktree.run_dir(row["id"])
    return {"root": root, "branch": row["branch"], "base": row["base_commit"],
            "cwd": worktree.cwd_in(root, place.prefix)}


def isolate(conn, run, task, project, place, prior, resume: bool, reuse: bool = False):
    """Gives the run its worktree and records it on the run. A run that
    continues a session goes back to that session's worktree (checked out
    again from its branch if the folder is gone); when that cannot be done it
    gets a new one, and a new session. A `prior` given with `resume` False
    (a new agent after the usage limit) takes up the same worktree with a new
    session. Returns (the folder `claude` starts in, the worktree, whether
    the session is continued). Raises WorktreeError
    when no worktree can be made: the run must not fall back to the user's
    own folder."""
    created = None
    if prior is not None:
        try:
            worktree.restore(place.top, prior["root"], prior["branch"])
            created = worktree.Created(prior["root"], prior["branch"], prior["base"], fresh=False)
        except worktree.WorktreeError:
            if reuse:
                raise  # a run of the merge queue never starts from scratch: the changes are in that branch
            resume = False
    if created is None:
        branch = worktree.branch_name(project["key"], task["number"], run["id"])
        # a `pr` project starts from the freshly fetched base (None: from HEAD, as before)
        created = worktree.create(place.top, worktree.run_dir(run["id"]), branch,
                                  delivery.fresh_start(conn, task, place.top))
    if prior is not None and (prior.get("merge") or prior.get("shared")) and not created.fresh:
        # The merge worktree is the queue's: the run records the folder it
        # worked in, not a branch of its own (Review keeps showing the task's
        # branch, and a later reply continues in the task's worktree).
        conn.execute("UPDATE runs SET worktree = ? WHERE id = ?", (str(created.root), run["id"]))
        return worktree.cwd_in(created.root, place.prefix), created, resume
    conn.execute(
        "UPDATE runs SET worktree = ?, branch = ?, base_commit = ? WHERE id = ?",
        (str(created.root), created.branch, created.base, run["id"]),
    )
    return worktree.cwd_in(created.root, place.prefix), created, resume


def discard_worktree(conn, run_id: int, created, repo=None) -> None:
    """Remove the worktree and the branch a run made for itself and take them
    off its record: a run that only read (a plan, a review) or never started
    has no changes to show, accept or merge in Review. A branch is named
    after the run that made it, so every record that names it is that run's
    or one that continued it. `repo`: for a folder that may be gone."""
    try:
        worktree.remove(created.root, repo=repo, branch=created.branch)
    except worktree.WorktreeError:
        pass
    conn.execute("UPDATE runs SET worktree = NULL, branch = NULL, base_commit = NULL "
                 "WHERE branch = ? AND task_id = (SELECT task_id FROM runs WHERE id = ?)", (created.branch, run_id))


def discard_reading(conn, run, created, prior, place) -> None:
    """A run that only reads (a plan, a check after a deploy) keeps no
    worktree and no branch, whatever folder it used: also one that continued
    a run cut off by a crash in that run's worktree (not fresh), and the
    worktree of that run when the continuation could not use it. Otherwise
    Review would offer to accept the branch."""
    if created is not None:
        discard_worktree(conn, run["id"], created, place.top)
    if prior is None or (created is not None and prior["branch"] == created.branch):
        return
    same = conn.execute("SELECT 1 FROM runs WHERE task_id = ? AND branch = ? AND purpose = ?",
                        (run["task_id"], prior["branch"], agents.field(run, "purpose"))).fetchone()
    if same is not None:
        discard_worktree(conn, run["id"], worktree.Created(prior["root"], prior["branch"], prior["base"]), place.top)


def settle_empty(created, place, outcome: str | None) -> str | None:
    """A run that ended ok without changing anything in its worktree: the
    worktree folder goes at once (the branch, which holds nothing, until the
    person closes the task or sends it back; see `runchanges.close_empty`),
    and an agent that gave no verdict is taken to have stopped: `blocked`.
    One that said DONE keeps it (some tasks are answers, not changes).
    The folder stays while something the agent started still runs from it (a
    local server it was asked to leave up): housekeeping removes it later.
    Returns the outcome."""
    try:
        empty = worktree.changes(place.top, created.base, created.branch, created.root).empty
    except worktree.WorktreeError:
        return outcome
    if not empty:
        return outcome
    if not worktree.processes_in(created.root):
        try:
            worktree.remove(created.root, repo=place.top)
        except worktree.WorktreeError:
            pass
    return outcome or "blocked"


def _execute(conn, run_id: int, stopping: threading.Event, registry: Registry) -> str:
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        return "missing"
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
    repo_rows = conn.execute(
        "SELECT id, path, label FROM repos WHERE project_id = ? "
        "ORDER BY (id = ?) DESC, id",
        (task["project_id"], task["repo_id"] or -1),
    ).fetchall()
    repos = [r["path"] for r in repo_rows]
    project = conn.execute(
        "SELECT key, allow_no_git, trust FROM projects WHERE id = ?", (task["project_id"],)
    ).fetchone()
    # A git repository gets its own worktree (see `isolate`); the session of an
    # earlier run lives under the folder that run worked in, so resuming looks
    # there. Nothing is created yet: that happens once the run is claimed.
    place = worktree.locate(repos[0]) if repos and Path(repos[0]).is_dir() else None
    wanted = run["resume_session"] if "resume_session" in run.keys() else None
    prior = prior_worktree(conn, wanted, place)
    merging = mergequeue.is_merge_run(run)
    reviewing = run["trigger"] == reviews.TRIGGER
    # a task with a live pull request keeps working on its branch (delivery.py)
    keeping = not (merging or reviewing) and place is not None and delivery.continues_branch(conn, run, task)
    if keeping:
        # a branch kept after its pull request was merged starts again from the fresh base first (delivery.py)
        delivery.restart_kept(conn, task, place)
    if merging or reviewing or keeping:
        # an epic with a live pull request works on its integration branch (delivery.py)
        target = (delivery.unit_worktree(conn, task, place) if keeping else None) or queue_worktree(
            conn, run, task["id"], place)
        if target is not None and target.get("merge") and wanted and prior is not None:
            # Claude Code keeps a session under the folder it ran in: a copy
            # lets the agent continue it in the merge worktree.
            agents.copy_session(wanted, str(prior["cwd"]), str(target["cwd"]))
        prior = target or prior
    session_cwd = (prior and prior["cwd"]) if place else (repos[0] if repos else None)
    resume = bool(wanted and session_cwd and agents.session_exists(wanted, session_cwd))
    session_id = wanted if resume else str(uuid.uuid4())
    log_path = paths.logs_dir() / f"run-{run_id}.jsonl"
    # The agent recorded when the run was queued; a run queued without one
    # gets the task's agent now.
    settings = agents.resolve(conn, task, agents.field(run, "agent_id"))
    agent_id = settings["agent"]["id"] if settings["agent"] is not None else None
    planning = agents.field(run, "purpose") == plans.PURPOSE
    verifying = agents.field(run, "purpose") == deploys.PURPOSE
    if verifying:
        settings = deploys.run_settings(settings)  # it reads and looks: no shell, no edits (deploys.py)
    settings, model, model_reason = pick_model(conn, task, run, settings, planning)

    # The claim and the check that the run's folders are free are one write
    # transaction (see repolock.py): the first repository is isolated when it
    # is in git (a worktree is made of it below), the others are changed in
    # place. A run that collides with another run stays queued for a later tick.
    only = bool(agents.field(task, "repo_only", 0)) and len(repos) > 1
    lock = repolock.arrange(repos, place.top if place is not None else None, only)
    cache = taskqueue.Seen()
    repolock.holds(conn, cache)  # asks git about the waiting runs' folders before the transaction, not in it
    cache.closed = True
    with db.tx(conn):
        try:
            blocked = repolock.blocker(run_id, (run["queued_at"], run_id), lock, repolock.holds(conn, cache)) is not None
        except taskqueue.Unseen:
            blocked = True  # a run queued this very moment: look again on the next tick
        if blocked:
            claimed = conn.execute("SELECT 1 FROM runs WHERE id = ? AND status = 'queued'", (run_id,)).fetchone()
            return DEFERRED if claimed else "skipped"
        claimed = conn.execute(
            "UPDATE runs SET status = 'running', started_at = ?, session_id = ?, log_path = ?, "
            "agent_id = COALESCE(agent_id, ?), repo_keys = ?, model = ?, model_reason = ? "
            "WHERE id = ? AND status = 'queued'",
            (db.now(), session_id, str(log_path), agent_id, lock.dumps(), model, model_reason, run_id),
        ).rowcount
    if not claimed:
        return "skipped"
    if stopping.is_set():
        return finish(conn, run, task, "interrupted", error="daemon is shutting down")
    if cancel_requested(conn, run_id):
        return finish(conn, run, task, "cancelled", error=STOPPED_NOTE)

    claude = find_claude()
    if claude is None:
        return finish(conn, run, task, "failed", error="Claude Code is not installed on this Mac (no `claude` command). Install it and sign in: the "
                                                         "dashboard says how at the top of every page.")
    if not repos:
        return finish(conn, run, task, "failed", error="project has no repository")
    cwd = repos[0]
    if not Path(cwd).is_dir():
        return finish(conn, run, task, "failed", error=f"repository not found: {cwd}")

    created, sides = None, []
    widens = writes_elsewhere(task, planning, verifying, reviewing, merging, only)
    if place is not None:
        was_resume = resume
        try:
            started = worktree.first_commit(place.top)  # a repository fresh from `git init`
            if started is not None:
                with db.tx(conn):
                    store.add_comment(
                        conn, task["id"],
                        f"The repository had no commits yet, and a run needs one to work from, so VibeTrack made the "
                        f"first commit in `{place.top}` ({started} file{'' if started == 1 else 's'}; files that "
                        "usually hold secrets, like `.env`, were left out). Nothing was pushed anywhere.",
                        actors.system_id(conn))
            # a run after the usage limit goes back to the worktree even when its
            # session is gone; a run of the merge queue always works where the merge is
            again = prior if resume or merging or reviewing or keeping or run["trigger"] == "limit" else None
            fixing = agents.field(run, "purpose") == delivery.PURPOSE
            cwd, created, resume = isolate(conn, run, task, project, place, again, resume, reuse=merging or fixing)
            if reviewing and created is not None and created.fresh:
                # the work's branch is gone: read in a throwaway folder, which leaves no branch of its own
                conn.execute("UPDATE runs SET branch = NULL, base_commit = NULL WHERE id = ?", (run_id,))
        except worktree.WorktreeError as exc:
            return finish(conn, run, task, "failed", error=f"cannot create a git worktree for this run: {exc}")
        if created is not None and widens:
            try:
                sides = siderepos.prepare(conn, run, task, [(r["path"], r["label"], r["id"]) for r in repo_rows[1:]],
                                          created, side_source(conn, run, created, again))
            except worktree.WorktreeError as exc:
                if created.fresh:
                    discard_worktree(conn, run_id, created)
                return finish(conn, run, task, "failed",
                              error=f"cannot create a git worktree of another repository for this run: {exc}")
        if was_resume and not resume:
            # the earlier session cannot be continued from here: a new one starts
            session_id = str(uuid.uuid4())
            conn.execute("UPDATE runs SET session_id = ? WHERE id = ?", (session_id, run_id))
    elif not project["allow_no_git"]:
        # Without git there is nothing to undo the agent's changes with, and
        # the folder would be changed directly. Only a project that allows it
        # in its settings runs here.
        return finish(conn, run, task, "failed", error=f"repository is not a git repository: {cwd}")

    # The first repository is the run's worktree; the others (`--add-dir`
    # below) are worktrees of their own when the run changes files
    # (siderepos.py), else the user's folders, read only. A folder of the
    # first one's git repository comes from the worktree instead
    # (`other_folders`), and a task limited to its own folder may change
    # nothing else (`SCOPE_NOTE`, `scope_rules`).
    # `repos_note` tells the agent which folder is which.
    others = other_folders(repo_rows[1:], place, created.root if created is not None else None)
    # the other repositories' own worktrees stand in for the user's folders (siderepos.py)
    by_path = {r["path"]: r["id"] for r in repo_rows[1:]}
    side_of = {s["repo_id"]: s for s in sides}
    user_folders = [path for path, _ in others if by_path.get(path) in side_of]
    others = [(side_of[by_path[path]]["cwd"], label) if by_path.get(path) in side_of else (path, label)
              for path, label in others]
    note = repos_note([(str(cwd), repo_rows[0]["label"])] + others)
    deny = None
    if sides:
        note = "\n\n".join(filter(None, [note, siderepos.note(sides)]))
        deny = siderepos.deny_user_folders(user_folders)
    elif created is not None and not (only or widens or planning or verifying or reviewing) and others:
        # a run of the merge queue or of a merge request task works on one branch: the rest is read only
        only = True
    if only:
        note = "\n\n".join(filter(None, [note, SCOPE_NOTE]))
        deny = scope_rules(cwd, created.root if created is not None else None, [path for path, _ in others])
    if verifying:
        # it only looks: no shell, no edit, whatever the user's or the repository's settings allow (deny beats allow)
        deny = (deny or []) + deploys.READ_ONLY
    if created is not None:
        note = "\n\n".join(filter(None, [note, worktree_note(created.root, created.branch, created.base)]))
    # What the project is: its guide, or the owner's notes until there is one
    # (see guide.py). Every run gets it, a planning or a review run as well.
    from vibetrack import guide  # guide builds on runner

    note = "\n\n".join(filter(None, [note, guide.prompt_note(conn, task["project_id"])])) or None
    # Attached screenshots and files: the agent gets their paths in the prompt
    # and read access to the folder that holds them (other tasks' files in it
    # are denied by `deny_rules`).
    files_note = attachments.prompt_note(conn, task["id"])
    extra_dirs = [path for path, _ in others if path != str(cwd)]
    extra_dirs += [str(attachments.root())] if attachments.live_rows(conn, task["id"]) else []
    # what the owner lets agents do without asking does not apply to a run that only looks
    trusted = None if verifying else servers.with_trust(task["project_id"], project["trust"])
    # Reports and plans for the owner are kept out of the repositories (reports.py).
    report_dir = None if verifying else reports.folder(conn, task["project_id"])
    if report_dir is not None:
        extra_dirs.append(str(report_dir))
        note = "\n\n".join(filter(None, [note, reports.note(report_dir)]))
        settings = reports.with_access(settings, report_dir)
    # A run that works on a one-off task hands on what it may not fix itself (store.FOLLOW_UP_NOTE);
    # a planning, review or deploy-check run has its own way to answer.
    handing = task["kind"] == "once" and not (planning or verifying or reviewing)
    note = "\n\n".join(filter(None, [note, store.inherited_note(conn, task),
                                       store.follow_up_note(conn, task) if handing else None])) or None
    cmd = build_command(claude, task, session_id, extra_dirs, note, resume, settings, deny, trusted)
    reused = created is not None and not created.fresh
    text = run_input(conn, run, task, resume, files_note, reused, settings["use_browser"])

    def not_started(status: str, error: str) -> str:
        """The run ends before its agent began: what was made for it goes."""
        siderepos.discard(conn, run_id, sides)
        if planning or verifying:
            discard_reading(conn, run, created, prior, place)
        elif created is not None and created.fresh:
            discard_worktree(conn, run_id, created)
        return finish(conn, run, task, status, error=error)

    if stopping.is_set():  # asked for while the worktree was made
        return not_started("interrupted", "daemon is shutting down")
    try:
        log = RunLog(paths.open_private(log_path, "w"))
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=agent_env(None if verifying else task["project_id"]),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return not_started("failed", f"cannot start claude: {exc}")

    seen = follow(conn, run_id, task, session_id, proc, log, text, stopping, registry)
    result, exit_code = seen.result, seen.exit_code
    # The process was ended by us after the agent's final message: that message
    # is the run's result, whatever ended the process.
    answered = (seen.answered and not result.get("is_error")
                and (seen.lingered or seen.timed_out or (stopping.is_set() and exit_code != 0)))

    # `finish` turns any non-ok end of a run the user asked to stop into `cancelled`.
    if answered:
        status, error = "ok", None
    elif seen.timed_out:
        status, error = "timeout", (
            f"killed after {task['timeout_sec']}s: the run took longer than the task's time limit. If the work "
            "needs more (a render, a long build), raise Timeout under Edit task, or the limit of the whole "
            "project under Projects, then reply to continue.")
    elif stopping.is_set() and exit_code != 0:
        status, error = "interrupted", "the scheduler stopped during the run; the agent continues in a new run"
    elif exit_code == 0 and result is not None and not result.get("is_error"):
        status, error = "ok", None
    else:
        error = (
            (result or {}).get("result")
            or (result or {}).get("subtype")
            or "\n".join(seen.tail)
            or f"claude exited with code {exit_code}"
        )
        # The subscription's limit is not the agent's failure: the work waits
        # for the reset and continues (`taskqueue.continue_limited`). An answer
        # that is not an error is the agent's own words, which may be about limits.
        own_words = result is not None and not result.get("is_error")
        status = "limited" if not own_words and taskqueue.hit_limit(error) else "failed"

    # What the run was refused (the safety check, or a tool nothing allows): the
    # task page shows it and offers to allow it for the project (see trust.py).
    patiently(lambda: conn.execute("UPDATE runs SET refused = ? WHERE id = ?",
                                   (trust.dumps(trust.refused(result)), run_id)))
    outcome, summary = split_verdict((result or {}).get("result")) if status == "ok" else (None, None)
    if (answered and outcome is None and task["kind"] == "once"
            and not (planning or reviewing or verifying or merging)):
        status, error, summary = "interrupted", WAITED, None
    said_blocked = outcome == "blocked"
    verdict = None
    if planning:
        # The Product Owner only reads: its plan is the result, not a branch.
        if status == "ok":
            outcome, summary = plans.ingest(conn, task, run_id, (result or {}).get("result"))
        discard_reading(conn, run, created, prior, place)
    elif reviewing:
        # the reviewer only reads too: a throwaway checkout goes, the work's own worktree stays
        if created is not None and created.fresh:
            discard_worktree(conn, run_id, created)
    elif verifying:
        # the look at the live system after a deploy only reads: its answer is the verdict, not a branch
        verdict, summary = deploys.verdict(summary) if status == "ok" else (None, None)
        discard_reading(conn, run, created, prior, place)
    elif status == "ok" and created is not None and not merging:
        outcome = settle_empty(created, place, outcome)
    ended = patiently(lambda: finish(
        conn,
        run,
        task,
        status,
        error=error,
        summary=summary,
        outcome=outcome,
        exit_code=exit_code,
        cost_usd=(result or {}).get("total_cost_usd"),
        said_blocked=said_blocked,
        verdict=verdict,
    ))
    if ended == "ok":
        try:
            # a `pr` project: the daemon pushes the work and opens (or updates) the pull request
            delivery.after_run(conn, run_id)
        except Exception as exc:  # noqa: BLE001 - delivery must never fail the run that is recorded already
            print(f"run {run_id}: could not queue its pull request: {exc!r}", flush=True)
    if sides:
        try:
            # the other repositories' changes: committed, and in a `pr` project a merge request task each
            siderepos.settle(conn, run_id)
        except Exception as exc:  # noqa: BLE001 - like delivery: the run is recorded already
            print(f"run {run_id}: could not settle its other repositories: {exc!r}", flush=True)
    return ended


@dataclass
class Followed:
    """What came of a run's process."""
    result: dict | None = None  # the last `result` event
    answered: bool = False  # nothing followed that event: it is the agent's final message
    exit_code: int | None = None
    timed_out: bool = False
    lingered: bool = False  # it stayed up after the final message and was stopped
    tail: deque = field(default_factory=lambda: deque(maxlen=20))  # the last lines that are not events


def follow(conn, run_id: int, task, session_id: str, proc, log: RunLog, text: str, stopping: threading.Event,
           registry: Registry) -> Followed:
    """Give the agent its input and read it to its end. Whatever happens here,
    the process is gone or its end was seen when this returns or raises: an
    agent nobody watches would work on with no time limit and no Stop."""
    seen = Followed()
    timed_out, lingered = threading.Event(), threading.Event()

    def stop(why: threading.Event) -> None:
        why.set()
        kill_group(proc.pid)

    timer = threading.Timer(task["timeout_sec"], stop, (timed_out,))
    timer.daemon = True
    # After its final message `claude --print` may stay up waiting for a
    # background task of its tools (a test suite started with
    # run_in_background): nobody resumes the agent, so the process would only
    # hang until the time limit. The run ends with that message: past
    # RESULT_GRACE the process is stopped and the run counts as finished.
    # A new turn (the agent going on after a notification) holds it off.
    linger: threading.Timer | None = None
    registry.add(run_id, proc)
    try:
        timer.start()
        if stopping.is_set():
            # `kill_all` may have looked before this process was there. Its pid is
            # not recorded: a reply it never read then goes with the next run.
            kill_group(proc.pid)
        else:
            if task["kind"] == "once":
                # The board shows this session as the agent on the task.
                conn.execute("UPDATE tasks SET claimed_at = ?, claimed_session = ? WHERE id = ?",
                             (db.now(), session_id, task["id"]))
            conn.execute("UPDATE runs SET pid = ? WHERE id = ?", (proc.pid, run_id))
        # A stop asked for before the pid was recorded found nothing to kill. The
        # pid is written first and the flag read second (`cancel_run` does the
        # opposite), so one of the two always sees the other.
        if cancel_requested(conn, run_id):
            kill_group(proc.pid)
        try:
            proc.stdin.write(text)
            proc.stdin.close()
        except OSError:
            pass
        with closing(output(proc, lambda: seen.answered or timed_out.is_set())) as lines:
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    log.write(line)
                    if line.strip():
                        seen.tail.append(line.rstrip())
                    continue
                kind = event.get("type") if isinstance(event, dict) else None
                log.write(line, essential=kind == "result")
                if kind == "result":
                    seen.result, seen.answered = event, True
                    if linger is not None:
                        linger.cancel()
                    linger = threading.Timer(RESULT_GRACE, stop, (lingered,))
                    linger.daemon = True
                    linger.start()
                elif kind == "assistant":
                    seen.answered = False
                    if linger is not None:
                        linger.cancel()
                        linger = None
                elif kind == "rate_limit_event":
                    record_usage(conn, event)
        seen.exit_code = proc.wait()
    except BaseException:
        kill_group(proc.pid)
        proc.wait()
        raise
    finally:
        timer.cancel()
        if linger is not None:
            linger.cancel()
        registry.remove(run_id)
        log.close()
    seen.timed_out, seen.lingered = timed_out.is_set(), lingered.is_set()
    return seen


def output(proc, enough):
    """The lines of the process until it closes its output, or until
    EXIT_GRACE after it exited: a process it started (an MCP server, a hook)
    may hold the output open long after. Such processes of its own group are
    stopped then; what is read from others is thrown away, by a thread that
    ends when they do. While lines still come after the exit they are read,
    unless `enough()` (the answer is there, or the time is up)."""
    lines: queue.Queue = queue.Queue(maxsize=1000)
    left = threading.Event()  # nobody reads the queue any more

    def hand_on(line: str | None) -> None:
        while not left.is_set():
            try:
                return lines.put(line, timeout=1)
            except queue.Full:
                continue

    def pump() -> None:
        try:
            for line in proc.stdout:
                hand_on(line)
        except (OSError, ValueError):
            pass
        finally:
            hand_on(None)
            proc.stdout.close()

    threading.Thread(target=pump, name=f"output-{proc.pid}", daemon=True).start()
    exited = None
    try:
        while True:
            try:
                line = lines.get(timeout=0.5)
            except queue.Empty:
                line = ""
            if line is None:
                return
            if line:
                yield line
            if proc.poll() is None:
                continue
            if exited is None or (line and not enough()):
                exited = time.monotonic()
            if time.monotonic() - exited >= EXIT_GRACE:
                kill_group(proc.pid)
                return
    finally:
        left.set()


def patiently(write):
    """Do `write` (the end of a run), again when the database is locked or
    the disk is full: RECORD_TRIES times, then the error goes on."""
    for left in range(RECORD_TRIES - 1, -1, -1):
        try:
            return write()
        except sqlite3.OperationalError:
            if not left:
                raise
            time.sleep(RECORD_WAIT_SEC)


def writes_elsewhere(task, planning, verifying, reviewing, merging, only) -> bool:
    """The run changes files and may change the project's other repositories:
    it gets worktrees of them (siderepos.py). One that only reads, a run of
    the merge queue, a merge request task's run and a task limited to its
    own folder do not."""
    return not (planning or verifying or reviewing or merging or only or agents.field(task, "delivers"))


def side_source(conn, run, created, again):
    """The run whose side worktrees a continued run takes up: the latest one
    that worked in the same first worktree."""
    if again is None or created is None or created.fresh:
        return None
    return conn.execute("SELECT side_worktrees FROM runs WHERE task_id = ? AND worktree = ? AND id != ? "
                        "AND side_worktrees IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (run["task_id"], str(created.root), run["id"])).fetchone()


def record_usage(conn, event) -> None:
    """Best effort: subscription usage must never affect the run."""
    try:
        seen = usage.from_event(event)
        if seen:
            usage.save(conn, seen)
    except Exception:  # noqa: BLE001 - a display nicety, never a failure
        pass


def cancel_requested(conn, run_id: int) -> bool:
    row = conn.execute("SELECT cancel_requested FROM runs WHERE id = ?", (run_id,)).fetchone()
    return bool(row and row["cancel_requested"])


def finish(conn, run, task, status: str, *, error=None, summary=None, exit_code=None,
           cost_usd=None, outcome=None, expect=db.ACTIVE, said_blocked: bool = True,
           verdict: str | None = None) -> str:
    """Record the end of a run. A run that is no longer in one of the `expect`
    states was ended by someone else already (a stop that came first, the
    scheduler's cleanup): nothing is written and its current status returned.

    A run the user asked to stop ends as `cancelled`, however the process
    ended (killed, timed out, scheduler stopping), unless the agent had
    already finished the work (`ok`). Nothing continues or retries it.

    A run that stopped on the usage limit (`limited`) leaves a one-off task
    In progress, not in Review: it continues when the limit resets (until it
    did so MAX_LIMIT_REPEATS times in a row: then a person looks). A
    planning run (an epic's Product Owner) always waits for a person in Review.

    A run whose agent reported `RESULT: BLOCKED` puts a one-off task in
    Blocked, with the agent's words as the reason. `said_blocked` is False for
    an outcome VibeTrack inferred (`settle_empty`: no verdict and no changes):
    the agent did not ask anyone anything, so that task waits in Review as
    before, where the empty result is shown.

    A look at the live system after a deploy (deploys.py) never moves the
    task here: its `verdict` does (`deploys.settle`)."""
    planning = agents.field(run, "purpose") == plans.PURPOSE
    verifying = agents.field(run, "purpose") == deploys.PURPOSE
    with db.tx(conn):
        current = conn.execute(
            "SELECT status, cancel_requested FROM runs WHERE id = ?", (run["id"],)
        ).fetchone()
        if current is None or current["status"] not in expect:
            return current["status"] if current else "missing"
        if current["cancel_requested"] and status != "ok":
            status, error, summary, outcome = "cancelled", STOPPED_NOTE, None, None
        finished_at = db.now()
        until = taskqueue.limit_until(conn, error, finished_at) if status == "limited" else None
        if status == "failed":
            until = finished_at  # judged not to be the limit, whatever its error says (`taskqueue.limit_pause`)
        conn.execute(
            "UPDATE runs SET status = ?, finished_at = ?, error = ?, summary = ?, "
            "exit_code = ?, cost_usd = ?, outcome = ?, limit_until = ? WHERE id = ?",
            (
                status,
                finished_at,
                (error or None) and str(error)[:SUMMARY_LIMIT],
                (summary or None) and str(summary)[:SUMMARY_LIMIT],
                exit_code,
                cost_usd,
                outcome,
                until,
                run["id"],
            ),
        )
        reviewed = run["trigger"] == reviews.TRIGGER
        worn_out = status == "limited" and not reviewed and taskqueue.limit_worn_out(conn, task["id"])
        continued = (status == "interrupted" and not reviewed
                     and continue_run(conn, run, WAITED_NOTE if error == WAITED else None))
        if reviewed and task["kind"] == "once":
            # a review run never moves the task: the verdict does (store.submit_review)
            store.settle_review_run(conn, run, task, status)
        elif verifying:
            if not continued:
                deploys.settle(conn, run, task, status, verdict, summary)
        elif status == "cancelled":
            # The task stays where it is (In progress for a one-off task: the
            # person decides what happens next, and a task back in To do
            # would be taken by the queue at once). The feed says why.
            conn.execute(
                "INSERT INTO comments (task_id, run_id, actor_id, author, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task["id"], run["id"], actors.system_id(conn), actors.SYSTEM_NAME, STOPPED_NOTE, db.now()),
            )
        elif task["kind"] == "once" and not continued and (status != "limited" or worn_out):
            # A run the agent finished (done, failed or timed out) waits for
            # the user in Review; only a person closes a task, unless the
            # agent may close tasks without review and the work is done.
            # A run the agent ended saying it is blocked (`ok` with the outcome
            # `blocked`) goes to Blocked instead, with the agent's words as
            # the reason: it needs someone to answer, not to check its work.
            # A failed or timed-out run is a fault of the run, not a question
            # for anyone, so it stays in Review.
            # A run interrupted too many times goes to Backlog, not To do:
            # the queue would start it again, and again.
            # Keep any status someone explicitly set while the run was active.
            reason, landing = None, None
            if worn_out:
                store.add_comment(conn, task["id"], f"The usage limit stopped this task {taskqueue.MAX_LIMIT_REPEATS} times "
                                  "in a row, so it is not continued by itself any more. Look at the error of its last "
                                  "run; a reply continues it.", actors.system_id(conn))
            if status == "interrupted":
                column = "backlog"
            elif status == "ok" and outcome == "blocked" and said_blocked and not planning:
                column = "blocked"
                reason = store.clean_reason(summary) or BLOCKED_NO_REASON
            elif (status == "ok" and outcome != "blocked" and not planning
                  and not agents.field(task, "delivers") and skips_review(conn, run, task)):
                # a merge request task (repomrs.py) closes when its merge request is merged, never by a run
                # a subtask of a pull request epic does not close with its work left on
                # the run's branch: it goes to the merge queue and closes once it lands
                landing = mergequeue.epic_landing(conn, task)
                column = "done" if landing is None else "review"
            else:
                column = "review"
            moved = conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ?, blocked_reason = ? "
                "WHERE id = ? AND status = 'in_progress'",
                (column, db.now(), reason, task["id"]),
            ).rowcount
            if moved and landing is not None:
                mergequeue.land_in_epic(conn, task, landing)
            elif moved and column == "review" and not planning:
                store.queue_review(conn, store.get_task(conn, task["id"]))
            if status == "ok" and outcome == "done" and not planning and not agents.field(task, "delivers"):
                # a project that merges by itself puts the finished work in the merge queue (not the work of a
                # merge request task: it goes to its merge request, and the task closes when that is merged)
                mergequeue.auto_enqueue(conn, run, task)
        plan_retry(conn, run, task, status, until if status == "limited" and not worn_out else None)
    return status


def process_is_ours(pid: int | None, session: str | None = None) -> bool:
    """Whether `pid` is still a `claude` started as a process group of its own
    (with `session`: the one of the run with that session).
    A pid can be reused by an unrelated program after the run ended."""
    if not pid:
        return False
    try:
        if os.getpgid(pid) != pid:  # runs start with `start_new_session=True`
            return False
    except OSError:
        return False
    from vibetrack import scheduler

    return scheduler.looks_like_claude(pid, session)


def cancel_run(conn, run_id: int, registry: Registry | None = None, wait: float = CANCEL_WAIT_SEC) -> str:
    """Stop a run for the user, from any process.

    * queued: it becomes `cancelled` at once and never starts;
    * running: the request is written to the run (`cancel_requested`) and its
      process group is killed. The process that owns the run (the daemon)
      sees it and records `cancelled`; this waits up to `wait` seconds for
      that. A run nobody owns any more (its process is gone and no daemon
      records the end) is closed here.

    Returns `cancelled`, or `stopping` if the owner has not recorded the end
    yet. Raises `store.NotFound` for an unknown run and `store.Invalid` for
    one that already ended."""
    flagged = conn.execute(
        "UPDATE runs SET cancel_requested = 1 WHERE id = ? AND status IN ('queued', 'running')", (run_id,)
    ).rowcount
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise store.NotFound(f"no run {run_id}")
    if not flagged:
        raise store.Invalid(f"run {run_id} already ended ({run['status']}), there is nothing to stop")
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
    if run["status"] == "queued":
        if finish(conn, run, task, "cancelled", error=STOPPED_NOTE, expect=("queued",)) == "cancelled":
            return "cancelled"
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()  # it just started
    proc = registry.get(run_id) if registry else None
    pid = proc.pid if proc else (run["pid"] if process_is_ours(run["pid"], run["session_id"]) else None)
    if pid:
        kill_group(pid)
    # With a process to kill, its owner records the end within moments. A
    # recorded pid that is not ours (gone, or reused) leaves nobody to do it
    # unless the owner is just noticing the exit: give it a short time.
    gone = pid is None and run["pid"] is not None
    deadline = time.monotonic() + (min(wait, ORPHAN_WAIT_SEC) if gone else wait)
    while True:
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run["status"] not in db.ACTIVE:
            return run["status"]
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    if run["status"] == "running" and run["pid"] and not process_is_ours(run["pid"], run["session_id"]):
        return finish(conn, run, task, "cancelled", error=STOPPED_NOTE, expect=("running",))
    return "stopping"


def skips_review(conn, run, task) -> bool:
    """Whether the run's agent (else the task's) closes tasks without review.
    Not when somebody picked a reviewer for the task or its project: that
    reviewer reviews."""
    if reviews.explicit(conn, store.get_task(conn, task["id"])) is not None:
        return False
    row = conn.execute(
        "SELECT a.* FROM runs r JOIN agents a ON a.id = r.agent_id WHERE r.id = ?", (run["id"],)
    ).fetchone() or agents.for_task(conn, task)
    return bool(agents.field(row, "skip_review", 0))


def continue_run(conn, run, note: str | None = None) -> bool:
    """A run cut off by the scheduler stopping (a restart, an update, a crash
    or a reboot) is not lost: a new run is queued at once that resumes the
    same Claude session, so the agent picks up where it stopped. It starts on
    the first tick of the next scheduler. Returns False past the limit."""
    chain = run["attempt"] if run["trigger"] == "retry" and run["resume_session"] else 0
    if chain >= MAX_CONTINUATIONS:
        return False
    # The row passed in may predate the claim that recorded the session and agent.
    session, agent_id, pid, message, queued_at, purpose = conn.execute(
        "SELECT session_id, agent_id, pid, message, queued_at, purpose FROM runs WHERE id = ?", (run["id"],)
    ).fetchone()
    # A user's reply that never reached the agent (cut off before Claude
    # started) travels on to the next run. The new run keeps the place in the
    # line of the run it continues: it finishes the work it left in the
    # repository before runs that were queued behind it start there.
    run_id = db.queue_run(conn, run["task_id"], "retry", chain + 1, run["scheduled_for"], agent_id,
                          resume_session=session, message=note or (message if pid is None else None),
                          queued_at=queued_at, purpose=purpose)
    return run_id is not None


def plan_retry(conn, run, task, status: str, limit_until: int | None = None) -> None:
    """Failed scheduled runs get retried with backoff; a timeout is not
    retried (it would most likely burn the same time and usage again).
    Interrupted runs are continued right away by `continue_run`. A run that
    stopped on the usage limit is tried again when the limit resets, with
    the attempt it had: the limit is not a failure and costs no attempt."""
    if task["kind"] != "recurring" or run["trigger"] == "manual":
        return
    if status == "limited" and limit_until is not None:
        retry_at, attempt = limit_until, run["attempt"]
    elif status == "failed" and run["attempt"] < MAX_ATTEMPTS:
        retry_at, attempt = db.now() + RETRY_BACKOFF_SEC * run["attempt"], run["attempt"] + 1
    else:
        return
    conn.execute(
        "UPDATE tasks SET retry_at = ?, retry_attempt = ? WHERE id = ?",
        (retry_at, attempt, task["id"]),
    )
