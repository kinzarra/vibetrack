"""Updates from GitHub: a banner when a new release is out, and one button
that installs it.

A release is a GitHub release made from a `vX.Y.Z` tag (docs/RELEASING.md).
The daemon asks GitHub for the latest one about every six hours, in a
background thread so that a slow network never holds up the queue, and keeps
the answer in the meta table (`update_latest`). Nothing about the user goes
out: the request carries only `vibetrack/<version>` as its User-Agent.

**Update now** starts `vibetrack update --apply X.Y.Z` as a detached process
(its own session: it outlives the daemon's restart), which

  1. checks the checkout: a git repository VibeTrack runs from, on a branch,
     without uncommitted changes to tracked files and no merge in progress;
  2. fetches the release tag from GitHub over https (no credentials, no
     prompt) and checks that it carries that version;
  3. moves the branch to it, fast-forward only: local commits that are not
     in the release stop the update and nothing changes;
  4. runs `uv sync --frozen`; if that fails the branch goes back to where it
     was;
  5. asks for a soft restart (the `--wait` of restart.py): the daemon takes
     no new runs, waits for the agents that are working and restarts with the
     new code. No agent is cut off.

Each step is written to `update_progress`, which the banner polls; the
process's output goes to `~/.vibetrack/update.log`.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import vibetrack
from vibetrack import about, db, paths, restart, settings

LATEST_KEY = "update_latest"
DISMISSED_KEY = "update_dismissed"
PROGRESS_KEY = "update_progress"
DEFAULT_REPO = "kinzarra/vibetrack"
API = "https://api.github.com/repos/{repo}/releases/latest"
# Where the release tag is fetched from: https, so no key or password is needed.
CLONE_URL = "https://github.com/{repo}.git"
CHECK_EVERY_SEC = 6 * 3600
# After a failed check (offline, rate limit) the next one comes sooner.
RETRY_SEC = 3600
HTTP_TIMEOUT_SEC = 10
GIT_TIMEOUT_SEC = 120
SYNC_TIMEOUT_SEC = 600
# An update that has not finished by then is reported as stuck.
STUCK_SEC = 30 * 60
NOTES_LIMIT = 20000
PREFLIGHT_CACHE_SEC = 30

REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
TAG_RE = re.compile(r"v?(\d{1,4}\.\d{1,4}\.\d{1,4})")
VERSION_RE = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")

_check_lock = threading.Lock()
_preflight_cache: dict = {"at": 0.0, "value": None}


class UpdateError(RuntimeError):
    """An update that cannot start or did not finish; the text is for the user."""


# ------------------------------------------------------------ where from


def repo() -> str:
    """`owner/name` of the repository releases come from: `VIBETRACK_UPDATE_REPO`,
    else the GitHub repository in about.toml, else the official one."""
    override = (os.environ.get("VIBETRACK_UPDATE_REPO") or "").strip()
    if override:
        return override if REPO_RE.fullmatch(override) and ".." not in override else DEFAULT_REPO
    url = about.load_about()["project"]["repository"]
    parts = urlsplit(url) if url else None
    if parts and parts.hostname == "github.com":
        slug = parts.path.strip("/").removesuffix(".git")
        if REPO_RE.fullmatch(slug) and ".." not in slug:
            return slug
    return DEFAULT_REPO


def enabled() -> bool:
    return settings.lookup("update_check")[0] == 1


# ------------------------------------------------------------ the check


# The SSH keys allowed to sign release tags, in git's allowed-signers format
# ("<email> <key type> <key>" per line). Once it lists a key, an update only
# installs a tag signed by one of them (`git tag -s` with an SSH signing key):
# a stolen GitHub account cannot push code to every user. Empty: no check yet.
SIGNERS_FILE = Path(__file__).with_name("release_signers")


def signature_problem(root, tag: str) -> str | None:
    """Why the fetched tag must not be installed, or None. Checked only when
    `release_signers` lists a key."""
    try:
        signers = [line for line in SIGNERS_FILE.read_text().splitlines() if line.strip() and not line.startswith("#")]
    except OSError:
        signers = []
    if not signers:
        return None
    verified = git(root, "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={SIGNERS_FILE}",
                   "verify-tag", f"refs/tags/{tag}", timeout=20)
    if verified.returncode != 0:
        return f"the tag {tag} is not signed by a VibeTrack release key"
    return None


def parse_release(data: object, repo_slug: str) -> dict | None:
    """The fields we keep from GitHub's answer, checked: a `vX.Y.Z` tag, a
    page on github.com, plain-text notes of bounded size. None for a draft,
    a pre-release or anything that does not look like a release."""
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    match = TAG_RE.fullmatch(tag) if isinstance(tag, str) else None
    if not match:
        return None
    url = data.get("html_url")
    if not (isinstance(url, str) and about.safe_url(url) and url.startswith(f"https://github.com/{repo_slug}/")):
        url = f"https://github.com/{repo_slug}/releases/tag/{tag}"
    name, body, published = (data.get(k) for k in ("name", "body", "published_at"))
    return {
        "version": match.group(1),
        "tag": tag,
        "name": name[:200] if isinstance(name, str) else "",
        "notes": body[:NOTES_LIMIT] if isinstance(body, str) else "",
        "url": url,
        "published_at": published[:40] if isinstance(published, str) else "",
    }


def fetch_latest(repo_slug: str, etag: str | None = None) -> tuple[str, dict | None, str | None]:
    """Ask GitHub for the latest release: ("new", release, etag), ("same",
    None, etag) when nothing changed since `etag` (a 304, which GitHub does not
    count against the rate limit), ("none", None, None) when the repository
    has no release yet. Network and HTTP errors raise OSError."""
    request = Request(API.format(repo=repo_slug), headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"vibetrack/{vibetrack.__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    if etag:
        request.add_header("If-None-Match", etag)
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SEC) as response:
            raw = response.read(2 * 1024 * 1024)
            new_etag = response.headers.get("ETag")
    except HTTPError as exc:
        if exc.code == 304:
            return "same", None, etag
        if exc.code == 404:
            return "none", None, None
        if exc.code in (403, 429):
            raise OSError("GitHub's rate limit for this address is used up; the next check is in an hour") from exc
        raise OSError(f"GitHub answered {exc.code}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise OSError("GitHub's answer is not JSON") from exc
    return "new", parse_release(data, repo_slug), new_etag


def load_json(conn, key: str) -> dict | None:
    return restart.load_json(conn, key)


def latest(conn) -> dict | None:
    """What the last check stored: `{"release", "checked_at", "error", ...}`."""
    return load_json(conn, LATEST_KEY)


def due(conn, now: int | None = None) -> bool:
    state = latest(conn) or {}
    now = db.now() if now is None else now
    wait = RETRY_SEC if state.get("error") else CHECK_EVERY_SEC
    return now - int(state.get("checked_at") or 0) >= wait


def check(conn, force: bool = False) -> dict:
    """Check GitHub when a check is due (or `force`) and store the answer.
    A failed check keeps the release found before and records the error."""
    state = latest(conn) or {}
    if not force and not due(conn):
        return state
    slug = repo()
    # An answer for another repository (the setting changed) is not reused.
    same_repo = state.get("repo") == slug
    try:
        outcome, release, etag = fetch_latest(slug, state.get("etag") if same_repo else None)
    except (OSError, ValueError) as exc:
        state.update(checked_at=db.now(), error=str(exc)[:300] or exc.__class__.__name__)
    else:
        if outcome == "same" and same_repo:
            state.update(checked_at=db.now(), error=None)
        else:
            state = {"repo": slug, "release": release, "etag": etag, "checked_at": db.now(), "error": None}
    db.set_meta(conn, LATEST_KEY, json.dumps(state))
    _preflight_cache.update(at=0.0, value=None)
    return state


def maybe_check_async() -> bool:
    """For the daemon's tick: start a check in a background thread when one
    is due, enabled and not already running. True when one was started."""
    if not enabled() or _check_lock.locked():
        return False
    conn = db.connect()
    try:
        if not due(conn):
            return False
    finally:
        conn.close()

    def work() -> None:
        if not _check_lock.acquire(blocking=False):
            return
        try:
            connection = db.connect()
            try:
                state = check(connection)
                if state.get("error"):
                    print(f"update check failed: {state['error']}", flush=True)
            finally:
                connection.close()
        except Exception as exc:  # a check must never take the daemon down
            print(f"update check failed: {exc!r}", flush=True)
        finally:
            _check_lock.release()

    threading.Thread(target=work, name="update-check", daemon=True).start()
    return True


def available(conn) -> dict | None:
    """The latest release when it is newer than the version running here."""
    release = (latest(conn) or {}).get("release")
    if isinstance(release, dict) and about.is_newer(release.get("version"), about.current_version()):
        return release
    return None


# ------------------------------------------------------------ the checkout


def install_root() -> Path:
    """The folder VibeTrack runs from: the repository root of a git checkout
    (`src/vibetrack` is the package)."""
    return restart.package_dir().parent.parent


def git(root: Path, *args: str, timeout: int = GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": "", "LC_ALL": "C"}
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, env=env)


def find_uv() -> str | None:
    """`uv`, also where launchd's bare PATH does not look."""
    configured = os.environ.get("VIBETRACK_UV_BIN")
    if configured and os.access(configured, os.X_OK):
        return configured
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv",
                      Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def manual_steps(root: Path | None = None) -> str:
    root = root or install_root()
    return f"cd {about.short_home(root)} && git pull --ff-only && uv sync --frozen && uv run vibetrack install --wait"


def preflight(root: Path | None = None) -> str | None:
    """Why the update cannot be installed by the button, or None when it can."""
    root = root or install_root()
    try:
        if not (root / "pyproject.toml").is_file():
            return "VibeTrack is not running from a git checkout, so it cannot update itself"
        top = git(root, "rev-parse", "--show-toplevel", timeout=10)
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
            return "VibeTrack is not running from a git checkout, so it cannot update itself"
        if git(root, "symbolic-ref", "-q", "HEAD", timeout=10).returncode != 0:
            return "the VibeTrack folder is not on a branch (detached HEAD)"
        git_dir = git(root, "rev-parse", "--git-dir", timeout=10).stdout.strip()
        git_path = Path(git_dir) if Path(git_dir).is_absolute() else root / git_dir
        if any((git_path / name).exists() for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply")):
            return "the VibeTrack folder has an unfinished merge or rebase"
        dirty = git(root, "status", "--porcelain", "--untracked-files=no", timeout=30)
        if dirty.returncode != 0:
            return f"git status failed: {dirty.stderr.strip()[:200]}"
        changed = [line for line in dirty.stdout.splitlines() if line.strip()]
        if changed and all(line[3:].strip() == "uv.lock" for line in changed):
            # `uv sync` without --frozen (or another uv version) rewrote the lock
            # file: it is the release's to decide, so it goes back to it
            git(root, "checkout", "--", "uv.lock", timeout=10)
            changed = []
        if changed:
            return (f"the VibeTrack folder has uncommitted changes in {len(changed)} "
                    f"file{'s' if len(changed) != 1 else ''}; commit or stash them first")
    except FileNotFoundError:
        return "git is not installed"
    except subprocess.TimeoutExpired:
        return "git did not answer in time"
    if find_uv() is None:
        return "uv is not found (set VIBETRACK_UV_BIN to its path)"
    return None


def cached_preflight() -> str | None:
    """`preflight()` for page renders: asked at most every 30 seconds."""
    if _preflight_cache["at"] and time.monotonic() - _preflight_cache["at"] < PREFLIGHT_CACHE_SEC:
        return _preflight_cache["value"]
    value = preflight()
    _preflight_cache.update(at=time.monotonic(), value=value)
    return value


# ------------------------------------------------------------ progress


def progress(conn) -> dict | None:
    return load_json(conn, PROGRESS_KEY)


def pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def settle(conn, state: dict | None, now: int | None = None) -> dict | None:
    """A "running" update whose process is gone, or that runs far too long,
    is a failed one."""
    if not state or state.get("status") != "running":
        return state
    now = db.now() if now is None else now
    error = None
    if now - int(state.get("started_at") or 0) > STUCK_SEC:
        error = "the update did not finish within 30 minutes"
    elif state.get("pid") is not None and not pid_alive(state.get("pid")):
        error = "the update process ended unexpectedly"
    elif state.get("pid") is None and now - int(state.get("started_at") or 0) > 60:
        error = "the update process did not start"
    if error:
        state = {**state, "status": "failed", "error": f"{error}; see {log_path()}", "finished_at": now}
        db.set_meta(conn, PROGRESS_KEY, json.dumps(state))
    return state


def claim(conn, version: str) -> dict:
    """Mark an update to `version` as started, unless one is already running.
    Done in one write transaction, so two clicks cannot start two updates."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = settle(conn, progress(conn))
        if current and current.get("status") == "running":
            raise UpdateError(f"an update to {current.get('to')} is already running")
        state = {"status": "running", "step": "Starting", "from": about.current_version(), "to": version,
                 "pid": None, "started_at": db.now(), "finished_at": None, "error": None}
        db.set_meta(conn, PROGRESS_KEY, json.dumps(state))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return state


def write(conn, **changes) -> dict:
    state = {**(progress(conn) or {}), **changes}
    db.set_meta(conn, PROGRESS_KEY, json.dumps(state))
    return state


def log_path() -> Path:
    return paths.home() / "update.log"


def wanted(conn, version: str) -> dict:
    """The release the user asked for, refused when it is not the newer
    release the last check found (the page was old, or the input is bad)."""
    if not VERSION_RE.fullmatch(version or ""):
        raise UpdateError("no version to update to; reload the page")
    release = available(conn)
    if release is None or release["version"] != version:
        raise UpdateError(f"VibeTrack {version} is not the release to install any more; reload the page")
    return release


def spawn(version: str) -> int:
    """`vibetrack update --apply VERSION`, detached: its own session, so it is
    not stopped with the daemon it restarts."""
    log = open(log_path(), "ab")
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "vibetrack", "update", "--apply", version],
            cwd=str(install_root()), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    finally:
        log.close()
    return process.pid


def start(conn, version: str) -> dict:
    """**Update now**: check, claim and start the update in the background."""
    wanted(conn, version)
    reason = preflight()
    if reason:
        raise UpdateError(f"cannot update automatically: {reason}")
    state = claim(conn, version)
    try:
        pid = spawn(version)
    except OSError as exc:
        return write(conn, status="failed", error=f"the update could not start: {exc}", finished_at=db.now())
    # The process may already have written its own pid and steps.
    if (progress(conn) or {}).get("pid") is None:
        state = write(conn, pid=pid)
    return state


# ------------------------------------------------------------ the update


def sync(uv: str, root) -> str | None:
    """Install the dependencies of the checkout. None, or why it failed: a
    timeout is a failure like any other, and the update has to be undone."""
    try:
        done = subprocess.run([uv, "sync", "--frozen"], cwd=str(root), capture_output=True, text=True,
                              timeout=SYNC_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return f"uv did not finish in {SYNC_TIMEOUT_SEC} s"
    except OSError as exc:
        return str(exc)
    return None if done.returncode == 0 else (done.stderr.strip()[-300:] or f"exit code {done.returncode}")


def apply(conn, version: str, log=print) -> dict:
    """Install release `version` in this checkout (steps in the module doc).
    The progress must have been claimed already (`claim`). Returns the final
    progress; failures are recorded there, not raised."""
    root = install_root()
    write(conn, pid=os.getpid())

    def step(text: str) -> None:
        log(f"{text}...")
        write(conn, step=text)

    def fail(message: str) -> dict:
        log(f"update failed: {message}")
        return write(conn, status="failed", error=message, finished_at=db.now())

    try:
        release = wanted(conn, version)
        step("Checking the VibeTrack folder")
        reason = preflight(root)
        if reason:
            return fail(f"cannot update automatically: {reason}")
        tag, slug = release["tag"], repo()
        step(f"Downloading VibeTrack {version}")
        fetched = git(root, "fetch", "--no-tags", "--quiet", CLONE_URL.format(repo=slug),
                      f"+refs/tags/{tag}:refs/tags/{tag}")
        if fetched.returncode != 0:
            return fail(f"git fetch failed: {fetched.stderr.strip()[:300]}")
        shown = git(root, "show", f"refs/tags/{tag}:src/vibetrack/__init__.py", timeout=10)
        if shown.returncode != 0 or f'"{version}"' not in shown.stdout:
            return fail(f"the tag {tag} does not carry version {version}; nothing was changed")
        unsigned = signature_problem(root, tag)
        if unsigned:
            return fail(f"{unsigned}; nothing was changed")
        old_head = git(root, "rev-parse", "HEAD", timeout=10).stdout.strip()
        write(conn, old_head=old_head)
        step(f"Moving to VibeTrack {version}")
        merged = git(root, "merge", "--ff-only", "--quiet", f"refs/tags/{tag}")
        if merged.returncode != 0:
            return fail("the VibeTrack folder has commits that are not in the release, so it cannot move to it "
                        f"by itself; nothing was changed. Update by hand: {manual_steps(root)}")
        step("Installing dependencies")
        uv = find_uv()
        detail = sync(uv, root) if uv else "uv is not found"
        if detail is not None:
            back = git(root, "reset", "--keep", old_head)
            if back.returncode != 0:
                return fail(f"uv sync failed ({detail}), and the folder could not go back to {old_head[:12]}: "
                            f"{back.stderr.strip()[-300:]}. Update by hand: {manual_steps(root)}")
            again = sync(uv, root) if uv else None
            return fail(f"uv sync failed, VibeTrack stays at {about.current_version()}: {detail}"
                        + (f". Its dependencies could not be put back either ({again}): run uv sync in {root}"
                           if again else ""))
        step("Restarting")
        if restart.daemon_alive(conn):
            # The daemon restarts itself once no agent is working (none cut off).
            restart.request_soft(conn, f"update {version}")
            note = None
        else:
            note = "the scheduler is not running; start it with: vibetrack install"
        log(f"VibeTrack {version} is installed" + (f"; {note}" if note else ""))
        return write(conn, status="done", step="Installed", note=note, finished_at=db.now())
    except subprocess.TimeoutExpired as exc:
        return fail(f"{Path(str(exc.cmd[0])).name} did not finish in time")
    except (OSError, UpdateError) as exc:
        return fail(str(exc))


# ------------------------------------------------------------ the banner


def dismiss(conn) -> None:
    """The banner's "Later" and "Dismiss". A finished or failed update is
    cleared (after a failure the release is offered again, with the reason
    when the button cannot install it); otherwise the release is hidden until
    a newer one comes out."""
    state = progress(conn)
    if state and state.get("status") != "running":
        conn.execute("DELETE FROM meta WHERE key = ?", (PROGRESS_KEY,))
        _preflight_cache.update(at=0.0, value=None)
        return
    release = available(conn)
    if release:
        db.set_meta(conn, DISMISSED_KEY, release["version"])


def banner(conn) -> dict | None:
    """What the update banner shows, or None for no banner:

    * `running`: the update is going on (the banner polls);
    * `restarting`: installed, the daemon restarts (after the agents finish);
    * `updated`: this process runs the new version;
    * `failed`: the update stopped, with the reason;
    * `available`: a newer release, with `blocked` when the button cannot do it.
    """
    state = settle(conn, progress(conn))
    current = about.current_version()
    if (state and state.get("status") == "done"
            and (about.parse_version(state.get("to")) or (0,)) < (about.parse_version(current) or (0,))):
        state = None  # updated by hand since: that update is history, no restart is awaited
    if state:
        status = state.get("status")
        if status == "running":
            return {"state": "running", "to": state.get("to"), "step": state.get("step") or "Updating"}
        if status == "done":
            if state.get("to") == current:
                return {"state": "updated", "to": current}
            if not state.get("note"):
                return {"state": "restarting", "to": state.get("to"),
                        "working": restart.running_count(conn) if restart.pending(conn) else 0}
            return {"state": "installed", "to": state.get("to"), "note": state["note"]}
        if status == "failed":
            return {"state": "failed", "to": state.get("to"), "error": state.get("error") or "unknown error",
                    "manual": manual_steps()}
    release = available(conn)
    if release is None or db.get_meta(conn, DISMISSED_KEY) == release["version"]:
        return None
    blocked = cached_preflight()
    return {"state": "available", "release": release, "current": current, "blocked": blocked,
            "manual": manual_steps(), "working": len(restart.active_runs(conn))}
