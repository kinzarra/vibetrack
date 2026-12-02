"""Connections: the tokens VibeTrack uses for pull and merge requests, one per
host (see prhost.py, delivery.py).

They live in `<home>/connections.json`, private to the user (0600, written to
a temporary file and moved in place, like the login secret), never in the
database: a backup or a copy of the database for a migration check must not
carry them, and the runner denies every agent run Read and Edit of the file
(`runner.deny_rules`). The file holds, per host, the provider kind, the token
and when it was saved, and the last check of the connection (its result and
time, no token), so a page shows the state without going to the network.

Where a host's token comes from, in order: the one the owner saved here;
else the token of the matching command line when it is installed and logged
in (`gh auth token --hostname HOST`, `glab config get token --host HOST`),
so people who use those need no setup; else none.

A token never goes to a log, an error text, a database row, an agent's
environment or prompt, or a URL (see prhost.Client).
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.parse

from vibetrack import db, paths, prhost, store

FILE = "connections.json"
TOKEN_MAX = 500
CLI_TIMEOUT = 10
CLI_BINS = {"github": ("VIBETRACK_GH_BIN", "gh"), "gitlab": ("VIBETRACK_GLAB_BIN", "glab")}
SOURCES = ("saved", "cli", "none")
_guard = threading.Lock()

# How to make a token with the least rights, per provider: data for the Connections page.
HOWTO = {
    "github": {
        "title": "GitHub: a personal access token (classic) with the repo scope",
        "url": "https://github.com/settings/tokens/new",
        # the page opens with the name and the scope already chosen
        "prefill": {"description": "VibeTrack", "scopes": "repo"},
        "steps": [
            "Press the button below: GitHub opens the new token page with the name and the repo scope already filled in.",
            "Pick an expiration, press Generate token, copy it (GitHub shows it once) and paste it here.",
            "If an organization uses single sign-on, press Configure SSO next to the new token and authorize it.",
        ],
        "note": "Why a token: git pushes branches with your own login, but opening a pull request and reading its "
                "checks goes through GitHub's API, which does not accept that login. One classic token covers every "
                "repository you can push to, your own and your organizations'. A fine-grained token works too, but "
                "only for one owner and the repositories listed in it (Pull requests: write; Contents, Actions and "
                "Commit statuses: read). Actions: read also lets VibeTrack follow the deploy after a merge.",
    },
    "gitlab": {
        "title": "GitLab: a personal access token (Legacy) with the api scope",
        "url": "https://gitlab.com/-/user_settings/personal_access_tokens",
        # the page opens with the name and the scope already chosen
        "prefill": {"name": "VibeTrack", "scopes": "api"},
        "steps": [
            "Press the button below: GitLab opens the new token form with the name and the api scope already filled in.",
            "If GitLab asks which kind of token, choose Legacy token (not Fine-grained).",
            "Pick an expiry date, create the token, copy it (GitLab shows it once) and paste it here.",
        ],
        "note": "Why a token: git pushes branches with your own login, but opening a merge request and reading its "
                "pipelines (also the deploy after a merge) goes through GitLab's API, which does not accept that login.",
    },
}


PUBLIC_HOSTS = ("github.com", "gitlab.com")


def token_page(kind: str, host: str = "") -> str:
    """The address of the host's page that makes a token, with the name and
    the rights VibeTrack needs already chosen (`HOWTO[kind]["prefill"]`).
    `host` is for a company's own GitLab or GitHub; the public one otherwise."""
    how = HOWTO[kind]
    address = how["url"]
    public = urllib.parse.urlsplit(address).hostname
    try:
        host = clean_host(host) if host else ""
    except store.Invalid:
        host = ""
    if host and host not in PUBLIC_HOSTS:  # a company's own; a public host named with the other service is a slip
        address = address.replace(f"//{public}/", f"//{host}/", 1)
    return address + "?" + urllib.parse.urlencode(how["prefill"])


def path():
    return paths.home() / FILE


def load() -> dict:
    """The file as a dict {"hosts": {host: {...}}, "checks": {host: {...}}}; empty when missing or broken."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("hosts", {})
    data.setdefault("checks", {})
    return data


def _write(data: dict) -> None:
    """Private temporary file, then moved in place: a reader never sees half of it."""
    target = path()
    fd, tmp = tempfile.mkstemp(prefix=".connections-", dir=str(target.parent))
    try:
        os.fchmod(fd, paths.PRIVATE_FILE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def clean_host(host) -> str:
    value = str(host or "").strip().lower()
    for prefix in ("https://", "http://"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    value = value.rstrip("/")
    if value.startswith("www."):
        value = value[4:]
    if not prhost.HOST_RE.fullmatch(value) or "." not in value.split(":")[0]:
        raise store.Invalid("Enter the host name, like github.com or gitlab.example.com.", "host")
    return value


def clean_kind(kind) -> str:
    if kind not in prhost.KINDS:
        raise store.Invalid("Choose GitHub or GitLab.", "kind")
    return kind


def clean_token(token) -> str:
    value = str(token or "").strip()
    if not value:
        raise store.Invalid("Paste the token.", "token")
    if len(value) > TOKEN_MAX or any(c.isspace() or ord(c) < 32 for c in value):
        raise store.Invalid("That does not look like a token: it must be one line without spaces.", "token")
    return value


def kind_of(host: str) -> str | None:
    """The provider of a host: github.com and gitlab.com are known, any other
    host is what the owner saved for it (None: not connected)."""
    known = prhost.KNOWN_HOSTS.get(host)
    if known:
        return known
    entry = load()["hosts"].get(host) or {}
    return entry.get("kind") if entry.get("kind") in prhost.KINDS else None


def save(host, kind, token) -> str:
    """Save the token for a host (replacing one saved before). Returns the host.
    The check of the connection is cleared: the next one tests the new token."""
    host, kind, token = clean_host(host), clean_kind(kind), clean_token(token)
    known = prhost.KNOWN_HOSTS.get(host)
    if known and known != kind:
        raise store.Invalid(f"{host} is {'GitHub' if known == 'github' else 'GitLab'}.", "kind")
    with _guard:
        data = load()
        data["hosts"][host] = {"kind": kind, "token": token, "saved_at": db.now()}
        data["checks"].pop(host, None)
        _write(data)
    return host


def remove(host) -> None:
    host = clean_host(host)
    with _guard:
        data = load()
        data["hosts"].pop(host, None)
        data["checks"].pop(host, None)
        _write(data)


def cli_token(host: str, kind: str) -> str | None:
    """The token of `gh` / `glab` for the host, when that tool is installed and logged in."""
    env_name, name = CLI_BINS.get(kind, ("", ""))
    binary = os.environ.get(env_name) or shutil.which(name) if name else None
    if not binary:
        return None
    args = ["auth", "token", "--hostname", host] if kind == "github" else ["config", "get", "token", "--host", host]
    try:
        done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=CLI_TIMEOUT,
                              stdin=subprocess.DEVNULL, env={**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    token = done.stdout.strip() if done.returncode == 0 else ""
    try:
        return clean_token(token)
    except store.Invalid:
        return None


def token_for(host: str, kind: str | None = None) -> tuple[str | None, str]:
    """(token, source): source is "saved", "cli" or "none"."""
    entry = load()["hosts"].get(host) or {}
    if entry.get("token"):
        return entry["token"], "saved"
    kind = kind or kind_of(host)
    token = cli_token(host, kind) if kind else None
    return (token, "cli") if token else (None, "none")


def provider_for(remote: prhost.Remote) -> prhost.Provider:
    """The provider of a repository's host with its token. HostError when
    the host is unknown or there is no token."""
    kind = remote.kind or kind_of(remote.host)
    if kind is None:
        raise prhost.HostError(f"Connect {remote.host} on the Connections page first: VibeTrack does not know whether it is "
                               "GitHub or GitLab.")
    token, _source = token_for(remote.host, kind)
    if token is None:
        raise prhost.HostError(f"There is no token for {remote.host}. Add one on the Connections page"
                               + (", or log in with `gh auth login`." if kind == "github" else
                                  ", or log in with `glab auth login`."))
    return prhost.provider(kind, remote.host, token)


def check(host) -> dict:
    """Test the connection to a host now (a network call: from an action or
    the daemon, never while a page renders) and keep the result with its time.
    Returns what `status` shows."""
    host = clean_host(host)
    kind = kind_of(host)
    token, source = token_for(host, kind)
    result = {"ok": False, "login": None, "error": None, "source": source, "checked_at": db.now()}
    if kind is None:
        result["error"] = "Choose whether this host is GitHub or GitLab, and save a token."
    elif token is None:
        result["error"] = "There is no token for this host."
    else:
        try:
            login = prhost.provider(kind, host, token).whoami()
            result.update(ok=bool(login), login=login or None,
                          error=None if login else "The host did not say who the token belongs to.")
        except prhost.HostError as exc:
            result["error"] = ("The token was rejected." if exc.status == 401 else str(exc))
    with _guard:
        data = load()
        data["checks"][host] = result
        _write(data)
    return status_of(host, data)


def status_of(host: str, data: dict | None = None) -> dict:
    """A connection as the page shows it, from the file only: {"host", "kind",
    "word", "source", "saved_at", "ok", "login", "error", "checked_at"}. Never the token."""
    data = data or load()
    entry = data["hosts"].get(host) or {}
    seen = data["checks"].get(host) or {}
    kind = entry.get("kind") or prhost.KNOWN_HOSTS.get(host)
    return {"host": host, "kind": kind, "word": prhost.WORDS.get(kind or "", "pull request"),
            "source": "saved" if entry.get("token") else seen.get("source") or "none",
            "saved_at": entry.get("saved_at"), "ok": seen.get("ok"), "login": seen.get("login"),
            "error": seen.get("error"), "checked_at": seen.get("checked_at")}


def listing(extra_hosts=()) -> list[dict]:
    """Every connection: hosts with a saved token, hosts checked before, and
    `extra_hosts` (those the projects' repositories use). No network."""
    data = load()
    hosts = sorted(set(data["hosts"]) | set(data["checks"]) | {h for h in extra_hosts if h})
    return [status_of(host, data) for host in hosts]
