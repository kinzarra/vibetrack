"""A git worktree per run, so an agent never changes the user's working copy.

A background run works in `<home>/worktrees/<run id>` on its own branch
(`vibetrack/<TASK-KEY>-run-<run id>`), created from the HEAD the repository
has at that moment. The user's folder keeps its files, its index and its HEAD;
what the agent did can be shown (`diff`), kept (the branch) or thrown away
(`remove`). The merge queue builds each merge in a worktree of its own too
(`<home>/worktrees/merge-<TASK-KEY>` on `merge/<TASK-KEY>`, see
mergequeue.py), so the user's folder only ever moves forward to a finished
commit.

What the agent does not get, because a worktree is a clean checkout of a
commit: the user's uncommitted changes, and files git ignores (`.env`,
`node_modules`, local settings).

Everything goes through the `git` command line, as `git -C <folder> ...`, with
no shell, a timeout and a cleaned environment. Every failure is a
`WorktreeError` whose message is fit to show on the run's page.
"""

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from vibetrack import paths

GIT_TIMEOUT = 60
# Checking out a big repository takes a while.
ADD_TIMEOUT = 300
DIFF_LIMIT = 2_000_000
# What the Review panel shows of a run: past either limit only the summary is
# shown, and the person is sent to the branch.
CHANGES_BYTES = 1_000_000
CHANGES_FILES = 300
CHANGES_TIMEOUT = 30
ERROR_LIMIT = 500
# Lines of `git status --short` the Review panel lists, and how much of a failed hook's output it shows.
STATUS_LINES = 20
HOOK_LIMIT = 2000
# Variables that point git at some other repository than the folder given with -C.
GIT_ENV_DROP = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)
BRANCH_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
# Used only for the commit that saves an abandoned worktree's changes; it must
# not depend on (or need) the user's git identity.
IDENTITY = ("-c", "user.name=VibeTrack", "-c", "user.email=vibetrack@localhost", "-c", "commit.gpgsign=false")


class WorktreeError(Exception):
    """Something git could not do; the message says what and why."""


class MergeBlocked(WorktreeError):
    """A merge that did not happen, nothing changed, and the person has a
    choice to make. `kind` is "dirty": the uncommitted changes of the working
    copy could not be saved (`files` are the first lines of `git status
    --short`, `total` how many there are, `detail` the output of the
    pre-commit hook that refused the WIP commit). `into` is the branch the
    merge was meant for."""

    def __init__(self, kind: str, message: str, files=(), total: int = 0, into: str = "", detail: str = ""):
        super().__init__(message)
        self.kind = kind
        self.files = list(files)
        self.total = total or len(self.files)
        self.into = into
        self.detail = detail


@dataclass(frozen=True)
class Location:
    """Where a folder sits in its git repository: the repository's top folder
    and the folder's path inside it ("" at the top)."""
    top: Path
    prefix: str


@dataclass(frozen=True)
class Created:
    root: Path  # the worktree's top folder
    branch: str
    base: str  # the commit it was made from
    fresh: bool = True  # False: the worktree of an earlier run, taken up again


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    # never wait for a password or a prompt, and read messages in English
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return env


def run_git(folder, *args: str, timeout: int = GIT_TIMEOUT, check: bool = True,
            git_dir: bool = False, exact: bool = False) -> subprocess.CompletedProcess:
    """`git -C <folder> <args>` (with `git_dir`: `git --git-dir=<folder> <args>`).
    `exact`: the output keeps its line ends (CRLF, a lone CR) as git gave them."""
    binary = shutil.which("git")
    if binary is None:
        raise WorktreeError("git not found in PATH")
    where = [f"--git-dir={folder}"] if git_dir else ["-C", str(folder)]
    try:
        done = subprocess.run(
            [binary, *where, *args], capture_output=True, timeout=timeout, env=git_env(), stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise WorktreeError(f"git {args[0]} timed out after {timeout}s in {folder}") from None
    except OSError as exc:
        raise WorktreeError(f"cannot run git: {exc}") from None
    done.stdout, done.stderr = _text(done.stdout, exact), _text(done.stderr, exact)
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()[:ERROR_LIMIT] or f"exit code {done.returncode}"
        raise WorktreeError(f"git {args[0]} failed in {folder}: {detail}")
    return done


def _text(raw: bytes, exact: bool) -> str:
    text = raw.decode("utf-8", errors="replace")
    return text if exact else text.replace("\r\n", "\n").replace("\r", "\n")


# One lock per repository: runs of one project start in threads of the daemon
# and would otherwise add their worktrees at the same time.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def repo_lock(top) -> threading.Lock:
    """The lock of the repository whose top folder (or `.git` folder) is given."""
    key = common_dir(top) or os.path.realpath(top)
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def locate(folder) -> Location | None:
    """The git repository a folder belongs to; None for a folder that is
    missing, is not in a repository, or is a bare one. A worktree or
    submodule (`.git` is a file) counts, and so does a folder inside a repository."""
    done = run_git(folder, "rev-parse", "--show-toplevel", "--show-prefix", check=False)
    if done.returncode != 0:
        return None
    lines = done.stdout.split("\n")
    if len(lines) < 2 or not lines[0]:
        return None
    return Location(Path(lines[0]), lines[1].rstrip("/"))


def prefix_on_disk(folder) -> str | None:
    """`locate(folder).prefix` without asking git: where the folder lies below
    the nearest one that has a `.git`. None when no folder above has one."""
    here = Path(os.path.realpath(folder))
    if not here.is_dir():
        return None
    top = next((up for up in (here, *here.parents) if (up / ".git").exists()), None)
    return None if top is None else "" if top == here else here.relative_to(top).as_posix()


def is_worktree_root(folder) -> bool:
    """`folder` is itself the top of a git working tree (not a folder that
    merely sits inside some repository)."""
    place = locate(folder)
    return place is not None and not place.prefix and os.path.realpath(place.top) == os.path.realpath(folder)


def common_dir(folder) -> str | None:
    """The repository's own `.git` folder as seen from a folder or one of its
    worktrees, resolved: the same for the repository and all its worktrees."""
    done = run_git(folder, "rev-parse", "--git-common-dir", check=False)
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return os.path.realpath(os.path.join(folder, done.stdout.strip()))


def head_commit(top) -> str:
    done = run_git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    if done.returncode != 0 or not done.stdout.strip():
        raise WorktreeError(f"the repository has no commits yet: {top}")
    return done.stdout.strip()


# Left out of the first commit VibeTrack makes for a new repository: files
# that usually hold secrets. They stay in the folder, untracked.
FIRST_COMMIT_SKIP = (".env", ".env.local", ".env.*.local", "*.pem", "*.key", "id_rsa", "id_ed25519")
FIRST_COMMIT_MESSAGE = "First commit: the files that were here before VibeTrack's first run"
FIRST_COMMIT_TIMEOUT = 300


def first_commit(top) -> int | None:
    """A repository that has no commits yet (a folder after `git init`) gets
    its first one, so that a run can have a worktree: a worktree is made from
    a commit. Everything in the folder that git does not ignore goes in,
    except files that usually hold secrets; an empty folder gets an empty
    commit. Nothing is pushed anywhere. Returns how many files were
    committed, or None when the repository already has a commit."""
    with repo_lock(top):
        if run_git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).returncode == 0:
            return None
        skip = [f":(exclude,glob)**/{name}" for name in FIRST_COMMIT_SKIP]
        run_git(top, "add", "--all", "--", ".", *skip, timeout=FIRST_COMMIT_TIMEOUT)
        files = len(run_git(top, "diff", "--cached", "--name-only", "-z").stdout.split("\0")) - 1
        run_git(top, *IDENTITY, "commit", "--quiet", "--no-verify", "--allow-empty", "-m", FIRST_COMMIT_MESSAGE,
                timeout=FIRST_COMMIT_TIMEOUT)
        return max(files, 0)


def branch_exists(top, branch: str) -> bool:
    return run_git(top, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0


def branch_name(project_key: str, number: int, run_id: int) -> str:
    """`vibetrack/<KEY>-<number>-run-<run>`, e.g. `vibetrack/VIBETR-22-run-31`
    (`number` is the task's number in its project)."""
    key = BRANCH_SAFE.sub("-", str(project_key)).strip("-.") or "task"
    return f"vibetrack/{key}-{int(number)}-run-{int(run_id)}"


def run_dir(run_id: int) -> Path:
    return paths.worktrees_dir() / str(int(run_id))


def merge_branch_name(ref: str) -> str:
    """`merge/<KEY>-<task>`: the branch the merge queue builds a merge on."""
    return "merge/" + (BRANCH_SAFE.sub("-", ref).strip("-.") or "task")


def merge_dir(ref: str) -> Path:
    """`<home>/worktrees/merge-<KEY>-<task>`: where that branch is checked out.
    Housekeeping leaves it alone (its name is not a run id)."""
    return paths.worktrees_dir() / ("merge-" + (BRANCH_SAFE.sub("-", ref).strip("-.") or "task"))


def fresh_worktree(repo_top, dest: Path, branch: str, start: str) -> None:
    """A worktree at `dest` on `branch`, (re)set to the commit `start`: the
    folder and the branch are made anew, whatever they held. Only a folder
    that is a worktree of this repository (or nothing) is replaced."""
    dest = Path(dest)
    if is_worktree_of(dest, repo_top):
        remove(dest, repo=repo_top)
    elif dest.exists():
        raise WorktreeError(f"{dest} is in the way: it is not a worktree of this repository")
    with repo_lock(repo_top):
        run_git(repo_top, "worktree", "prune", check=False)
        try:
            run_git(repo_top, "worktree", "add", "--quiet", "-B", branch, str(dest), start, timeout=ADD_TIMEOUT)
        except WorktreeError:
            forget(repo_top, dest)
            raise


def cwd_in(root: Path, prefix: str) -> Path:
    """The folder `claude` starts in: the worktree, or the same sub-folder of
    it when the project's folder is not the top of its repository."""
    return root / prefix if prefix else root


def is_worktree_of(root, repo_top) -> bool:
    """`root` exists and is a working tree of the repository at `repo_top`."""
    root = Path(root)
    if not root.is_dir():
        return False
    mine, theirs = common_dir(root), common_dir(repo_top)
    return mine is not None and mine == theirs


def create(repo_top, dest: Path, branch: str, start: str | None = None) -> Created:
    """A new worktree at `dest` on a new `branch`, from the current HEAD, or
    from the commit `start` (a freshly fetched base, see delivery.py)."""
    dest = Path(dest)
    with repo_lock(repo_top):
        base = start or head_commit(repo_top)
        if dest.exists():
            raise WorktreeError(f"worktree folder already exists: {dest}")
        if branch_exists(repo_top, branch):
            raise WorktreeError(f"branch already exists: {branch}")
        try:
            run_git(repo_top, "worktree", "add", "--quiet", "-b", branch, str(dest), base, timeout=ADD_TIMEOUT)
        except WorktreeError:
            # git removes what it made, but a timeout leaves it half done
            forget(repo_top, dest)
            raise
    return Created(dest, branch, base)


def restore(repo_top, dest: Path, branch: str) -> None:
    """Make the worktree of an earlier run available again at `dest`, where
    the session of that run is kept: as it is if it is still there, else
    checked out again from its branch. Raises if it cannot be done."""
    dest = Path(dest)
    with repo_lock(repo_top):
        if is_worktree_of(dest, repo_top):
            return
        if dest.exists():
            raise WorktreeError(f"{dest} is not a worktree of this repository")
        run_git(repo_top, "worktree", "prune", check=False)
        if not branch_exists(repo_top, branch):
            raise WorktreeError(f"branch {branch} no longer exists")
        try:
            run_git(repo_top, "worktree", "add", "--quiet", str(dest), branch, timeout=ADD_TIMEOUT)
        except WorktreeError:
            forget(repo_top, dest)
            raise


def forget(repo_top, dest: Path) -> None:
    """Remove a folder left by a failed `worktree add` and its git bookkeeping."""
    try:
        if Path(dest).is_dir():
            shutil.rmtree(dest)
    except OSError:
        pass
    run_git(repo_top, "worktree", "prune", check=False)


def diff(root, base: str, limit: int = DIFF_LIMIT) -> str:
    """Everything the run changed since `base`: its commits and what is
    still uncommitted, new files included (they are marked "intent to add" in
    the worktree's own index, which the user's repository never sees)."""
    run_git(root, "add", "--intent-to-add", "--all", check=False)
    done = run_git(root, "diff", "--no-color", "--no-ext-diff", base, "--")
    return done.stdout[:limit]


def save_changes(root, message: str) -> bool:
    """Commit what is uncommitted in a worktree to its branch (so removing the
    folder loses nothing). True if there was something to commit. Raises
    WorktreeError when something in the folder cannot be saved that way (git
    refuses to add it, a repository of its own inside the folder, no branch
    checked out): the caller must then keep the folder."""
    run_git(root, "add", "--all")
    nested = unsaved_repositories(root)
    if nested:
        for path in nested:  # not a link to a commit nobody else has
            run_git(root, "reset", "--quiet", "--", path, check=False)
        raise WorktreeError(
            f"{', '.join(nested)} in {root} is a git repository of its own, so its files cannot be saved in the "
            "task's branch. Remove the `.git` inside it (its files then belong to the branch) or the whole folder")
    unchanged = run_git(root, "diff", "--cached", "--quiet", check=False).returncode == 0
    if current_branch(root) is None and not (unchanged and run_git(
            root, "for-each-ref", "--count=1", "--contains", "HEAD", "refs/heads").stdout.strip()):
        raise WorktreeError(f"{root} has no branch checked out (a rebase or a checkout that was not finished?), so "
                            "its changes cannot be saved in the task's branch")
    if unchanged:
        return False
    run_git(root, *IDENTITY, "commit", "--quiet", "--no-verify", "-m", message)
    return True


def unsaved_repositories(root) -> list[str]:
    """Paths of git repositories inside a worktree whose content would be lost
    with the folder: the branch only records a commit id for them. A submodule
    is one of them only while it holds changes or commits its remote lacks."""
    listed = run_git(root, "ls-files", "--stage", "-z").stdout.split("\0")
    links = [entry.split("\t", 1)[1] for entry in listed if entry.startswith("160000 ")]
    links = [path for path in links if (Path(root) / path / ".git").exists()]
    if not links:
        return []
    known = run_git(root, "config", "--file", ".gitmodules", "-z", "--get-regexp", r"^submodule\..*\.path$",
                    check=False).stdout.split("\0")
    modules = {entry.split("\n", 1)[1] for entry in known if "\n" in entry}
    return [path for path in links if path not in modules or _only_here(Path(root) / path)]


def _only_here(module: Path) -> bool:
    """The submodule holds changes, or commits that are on none of its remote branches."""
    if run_git(module, "status", "--porcelain").stdout.strip():
        return True
    return bool(run_git(module, "rev-list", "--max-count=1", "HEAD", "--not", "--remotes").stdout.strip())


def processes_in(root) -> list[int]:
    """Processes still running from inside a worktree: a server the agent
    started for the owner (`uvicorn` from the folder's virtualenv, `vite`
    from its node_modules) and left running when its run ended. Their
    command line names the folder. While there are any, the folder is not
    cleaned away under them. Never raises: [] when `ps` cannot tell."""
    try:
        inside = os.path.realpath(str(root)) + os.sep
        done = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True, text=True,
                              timeout=10, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in done.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and int(pid) != os.getpid() and (inside in command or str(root) + os.sep in command):
            found.append(int(pid))
    return found


def remove(root, repo=None, branch: str | None = None) -> None:
    """Delete a worktree's folder and git's record of it. With `branch`, the
    branch goes too (discarding the run); without it the branch stays, with
    everything the agent committed. `repo` is needed only when the folder is
    already gone or broken; otherwise the repository is found from the worktree."""
    root = Path(root)
    git_dir = common_dir(root) if root.is_dir() else None
    if git_dir is None and repo is not None:
        git_dir = common_dir(repo)
    if git_dir is not None:
        with repo_lock(git_dir):
            done = run_git(git_dir, "worktree", "remove", "--force", str(root), check=False, git_dir=True)
            if done.returncode != 0 and root.is_dir():
                shutil.rmtree(root, ignore_errors=True)
            run_git(git_dir, "worktree", "prune", check=False, git_dir=True)
            if branch:
                run_git(git_dir, "branch", "-D", branch, check=False, git_dir=True)
    elif root.is_dir():
        shutil.rmtree(root, ignore_errors=True)
    if root.exists():
        raise WorktreeError(f"cannot remove worktree folder: {root}")


# ------------------------------------------------------- what a run changed


@dataclass(frozen=True)
class FileChange:
    path: str
    added: int
    deleted: int
    binary: bool = False


@dataclass(frozen=True)
class Changes:
    """What a run changed since its base commit. `diff` is empty when it is
    `too_big` (more than CHANGES_FILES files or CHANGES_BYTES bytes); the
    per-file `files` are then still there, up to CHANGES_FILES of them."""
    files: tuple[FileChange, ...]
    count: int  # files changed in all, also those not listed
    added: int
    deleted: int
    diff: str = ""
    too_big: bool = False

    @property
    def empty(self) -> bool:
        return self.count == 0


def _capped_git(folder, *args: str, limit: int, timeout: int = CHANGES_TIMEOUT) -> tuple[str, bool]:
    """Output of `git -C <folder> <args>`, at most `limit` bytes of it: past
    that git is stopped and (text so far, True) is returned."""
    binary = shutil.which("git")
    if binary is None:
        raise WorktreeError("git not found in PATH")
    try:
        proc = subprocess.Popen([binary, "-C", str(folder), *args], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=git_env())
    except OSError as exc:
        raise WorktreeError(f"cannot run git: {exc}") from None
    timed_out = threading.Event()

    def stop() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    try:
        data = proc.stdout.read(limit + 1)
        big = len(data) > limit
        if big:
            proc.kill()
        proc.stdout.close()
        proc.wait()
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise WorktreeError(f"git {args[0]} timed out after {timeout}s in {folder}")
    if not big and proc.returncode != 0:
        raise WorktreeError(f"git {args[0]} failed in {folder} (exit code {proc.returncode})")
    return data[:limit].decode("utf-8", errors="replace"), big


def changes(repo_top, base: str, branch: str, root=None) -> Changes:
    """What the run on `branch` changed since `base`: its commits and, while
    its worktree `root` still exists, what is not committed there yet (new
    files included). Read-only as far as the user's repository goes. Raises
    WorktreeError if git cannot tell (the commit or the branch is gone)."""
    added = None
    if root is not None and is_worktree_of(root, repo_top):
        where, target = root, [base]
        # new files count: mark them "intent to add" in the worktree's own index
        added = run_git(root, "add", "--intent-to-add", "--all", check=False)
    else:
        if not branch_exists(repo_top, branch):
            raise WorktreeError(f"branch {branch} no longer exists")
        where, target = repo_top, [base, branch]
    flags = ["--no-color", "--no-ext-diff", "--no-renames"]
    # one line per file: "<added>\t<deleted>\t<path>\0", "-" for both when binary
    raw, _ = _capped_git(where, "diff", *flags, "-z", "--numstat", *target, "--",
                         limit=CHANGES_BYTES * 4)
    files = []
    for entry in filter(None, raw.split("\0")):
        added, _, rest = entry.partition("\t")
        deleted, _, path = rest.partition("\t")
        binary = added == "-"
        files.append(FileChange(path, 0 if binary else int(added), 0 if binary else int(deleted), binary))
    total_added = sum(f.added for f in files)
    total_deleted = sum(f.deleted for f in files)
    shown = tuple(files[:CHANGES_FILES])
    if len(files) > CHANGES_FILES:
        return Changes(shown, len(files), total_added, total_deleted, too_big=True)
    if not files:
        if added is not None and added.returncode != 0:
            # there may be new files git could not mark: "nothing changed" would let the folder be deleted
            raise WorktreeError(f"git could not look at the new files in {root}: "
                                f"{added.stderr.strip()[:ERROR_LIMIT] or 'git add failed'}")
        return Changes((), 0, 0, 0)
    text, big = _capped_git(where, "diff", *flags, *target, "--", limit=CHANGES_BYTES)
    if big:
        return Changes(shown, len(files), total_added, total_deleted, too_big=True)
    return Changes(shown, len(files), total_added, total_deleted, diff=text)


def changed_files(repo_top, base: str, branch: str, root=None) -> frozenset[str]:
    """The paths a run changed since `base`, names only (cheap: no diff text,
    nothing written). With its worktree `root` still there the working tree
    counts too (a running agent has not committed yet), new files included;
    else it is `git diff --name-only base..branch`. Raises WorktreeError if
    git cannot tell."""
    flags = ["--no-ext-diff", "--no-renames", "-z"]
    if root is not None and is_worktree_of(root, repo_top):
        raw, _ = _capped_git(root, "diff", "--name-only", *flags, base, "--", limit=CHANGES_BYTES)
        new, _ = _capped_git(root, "ls-files", "--others", "--exclude-standard", "-z", limit=CHANGES_BYTES)
        return frozenset(filter(None, (raw + "\0" + new).split("\0")))
    if not branch_exists(repo_top, branch):
        raise WorktreeError(f"branch {branch} no longer exists")
    raw, _ = _capped_git(repo_top, "diff", "--name-only", *flags, f"{base}..{branch}", "--", limit=CHANGES_BYTES)
    return frozenset(filter(None, raw.split("\0")))


# ------------------------------------------------------------------ merge


def current_branch(top) -> str | None:
    """The branch checked out in the user's working copy; None when HEAD is detached."""
    done = run_git(top, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return done.stdout.strip() or None if done.returncode == 0 else None


def operation_in_progress(top) -> str | None:
    """A merge, rebase, cherry-pick or revert the user has not finished."""
    for name, label in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"),
                        ("REVERT_HEAD", "revert"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase")):
        done = run_git(top, "rev-parse", "--git-path", name, check=False)
        path = Path(top) / done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None
        if path is not None and path.exists():
            return label
    return None


def is_ancestor(folder, ancestor: str, descendant: str) -> bool:
    """`ancestor` is `descendant` or one of its parents, grandparents, ..."""
    return run_git(folder, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def in_merge(folder) -> bool:
    """A merge is started and not finished in this working tree (MERGE_HEAD)."""
    return run_git(folder, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0


def in_revert(folder) -> bool:
    return run_git(folder, "rev-parse", "-q", "--verify", "REVERT_HEAD", check=False).returncode == 0


def abort_merge(folder) -> None:
    """Take back a merge this program started and did not finish: the files and
    the index go back to what they were before it, uncommitted changes of the
    user included (a merge never starts with some, see `merge_queue`)."""
    if in_merge(folder):
        if run_git(folder, "merge", "--abort", check=False).returncode != 0:
            run_git(folder, "reset", "--merge", check=False)
    if in_revert(folder):
        if run_git(folder, "revert", "--abort", check=False).returncode != 0:
            run_git(folder, "reset", "--merge", check=False)


def conflicted_files(folder) -> list[str]:
    """Files with unresolved conflicts in a working tree."""
    out = run_git(folder, "diff", "--name-only", "--diff-filter=U", "-z", check=False).stdout
    return [name for name in out.split("\0") if name]


def has_identity(top) -> bool:
    return all(run_git(top, "config", "--get", key, check=False).stdout.strip()
               for key in ("user.name", "user.email"))


def status_lines(top) -> list[str]:
    """`git status --short` without untracked files: what makes a merge refuse."""
    done = run_git(top, "status", "--short", "--untracked-files=no")
    return [line for line in done.stdout.split("\n") if line.strip()]


def commits_behind(top, base: str) -> int:
    """How many commits the branch checked out in `top` has that `base` lacks:
    how far main moved on since a run started. 0 if git cannot tell."""
    done = run_git(top, "rev-list", "--count", f"{base}..HEAD", check=False)
    try:
        return int(done.stdout.strip()) if done.returncode == 0 else 0
    except ValueError:
        return 0


STASH_TAG = "vibetrack-merge-"  # the message of a stash entry the merge queue made


def stash_entries(top) -> list[tuple[str, str]]:
    done = run_git(top, "stash", "list", "--format=%H %gs", check=False)
    return [tuple(line.split(" ", 1)) for line in done.stdout.split("\n") if " " in line]


class Parked:
    """The user's uncommitted changes, set aside for a merge (committed as a
    WIP commit, or stashed) and put back when it fails (see `park`)."""

    def __init__(self, top, mode: str, identity, before: str, tree: str = "", tag: str = "", sha: str = ""):
        self.top, self.mode, self.identity = top, mode, identity
        self.before, self.tree, self.tag, self.sha = before, tree, tag, sha

    def restore(self) -> str:
        """The working copy as it was before; returns a note if that failed."""
        if self.mode == "commit":
            run_git(self.top, "reset", "--quiet", "--mixed", self.before, check=False)
            run_git(self.top, "read-tree", self.tree, check=False)  # what was staged stays staged
            return ""
        return self._apply(after_merge=False)

    def finish(self) -> str:
        """After a good merge: stash mode puts the changes back on top of it.
        Returns a note for the feed ('' when nothing needs saying)."""
        if self.mode == "commit":
            return ""
        return self._apply(after_merge=True)

    def _apply(self, after_merge: bool) -> str:
        for flags in (("--index",), ()):
            done = run_git(self.top, "stash", "apply", "--quiet", *flags, self.sha, check=False)
            if done.returncode == 0:
                for index, (sha, _) in enumerate(stash_entries(self.top)):
                    if sha == self.sha:
                        run_git(self.top, "stash", "drop", "--quiet", f"stash@{{{index}}}", check=False)
                        break
                return ""
            # leave no half applied changes or conflict markers behind
            run_git(self.top, "reset", "--hard", "--quiet", "HEAD", check=False)
        reason = ("they conflict with the merged changes" if after_merge else "git could not apply them")
        return (f"Your uncommitted changes were not put back ({reason}); they are safe in the stash entry "
                f"\"{self.tag}\" ({self.sha[:12]}). Run `git stash list` to find it, then `git stash pop` "
                f"(or `git stash apply {self.sha[:12]}`) and resolve the conflicts yourself.")


def park(top, mode: str, wip_message: str, identity=None, tag: str | None = None) -> "Parked | None":
    """The one way VibeTrack saves the uncommitted changes of a working copy
    before it moves it (see mergequeue.py): `mode` "commit" makes a local
    commit `wip_message` of the tracked files (the user's pre-commit hook
    runs; when it refuses, nothing stays staged and `MergeBlocked` "dirty"
    says why, with the files and the hook's output), "stash" stashes them
    under the message `tag` (to be put back with `Parked.finish`). New,
    untracked files are never touched. Returns None when there is nothing to
    save. The caller holds `repo_lock`."""
    lines = status_lines(top)
    if not lines:
        return None
    into = current_branch(top) or "HEAD"
    identity = (() if has_identity(top) else IDENTITY) if identity is None else identity
    before = head_commit(top)
    if mode == "commit":
        tree = run_git(top, "write-tree").stdout.strip()
        run_git(top, "add", "--update")
        # no --no-verify: the user's pre-commit hook runs, and may refuse
        done = run_git(top, *identity, "commit", "--quiet", "-m", wip_message, check=False, timeout=ADD_TIMEOUT)
        if done.returncode != 0:
            run_git(top, "read-tree", tree, check=False)  # unstage what we staged
            output = ((done.stdout or "") + (done.stderr or "")).strip()[:HOOK_LIMIT]
            raise MergeBlocked(
                "dirty", f"the commit of your changes failed (a pre-commit hook?), nothing was merged: "
                f"{output or 'unknown error'}", lines[:STATUS_LINES], len(lines), into, detail=output or "git commit failed")
        return Parked(top, mode, identity, before, tree=tree)
    tag = tag or f"{STASH_TAG}{os.getpid()}-{time.time_ns()}"
    done = run_git(top, *identity, "stash", "push", "--quiet", "-m", tag, check=False)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()[:ERROR_LIMIT] or f"exit code {done.returncode}"
        raise WorktreeError(f"could not stash your changes, nothing was merged: {detail}")
    # the stash stack is shared with other sessions: find ours by its unique message
    sha = next((entry for entry, subject in stash_entries(top) if subject.endswith(tag)), None)
    return Parked(top, mode, identity, before, tag=tag, sha=sha) if sha else None
