"""Where pull requests live: GitHub (pull requests) and GitLab (merge
requests), over their HTTP APIs with the standard library only. See
delivery.py for what VibeTrack does with them, connections.py for the tokens.

Why HTTP and not the `gh` / `glab` command lines: neither has to be
installed, and GitLab works the same way as GitHub. Pushing stays plain
`git push` with the person's own git credentials; the API is only for the
pull request itself.

Both providers have one small interface (`Provider`): who the token belongs
to, the default branch, find / open / close a pull request, `view` it (state,
merge sha, checks, review, feedback), whether a feedback author is trusted,
the tail of a failed check's log, and what ran for a merged commit on the
base branch (`commit_runs`, see deploys.py).

The token: sent only in the `Authorization` header, only to the host it was
saved for (a redirect is followed without it, as GitHub's log downloads
need), never in a URL, an error text, a log or the database.
Every call has a timeout. A failure is a `HostError` whose message is a
sentence a person can read.

The API address is `https://api.github.com` for github.com,
`https://HOST/api/v3` for GitHub Enterprise and `https://HOST/api/v4` for
GitLab; `VIBETRACK_API_BASE_<HOST>` (the host in capitals, other characters
as `_`) replaces it, which is how the tests point it at a local stub.
"""

import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

HTTP_TIMEOUT = 30
LOG_LIMIT = 200_000  # bytes of a job log read at most (its tail is what matters)
READ_LIMIT = 5_000_000
PAGE_SIZE = 100  # entries of a list the hosts give at most per call
MAX_PAGES = 30
USER_AGENT = "vibetrack"
KINDS = ("github", "gitlab")
WORDS = {"github": "pull request", "gitlab": "merge request"}  # what the UI calls one
KNOWN_HOSTS = {"github.com": "github", "gitlab.com": "gitlab"}
GITHUB_TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
GITLAB_DEVELOPER = 30  # access level Developer; Maintainer 40, Owner 50
FAILED_CONCLUSIONS = ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR")
# After the merge a cancelled workflow run is not a failure: with `concurrency`
# the host cancels the older run when a newer push starts one (deploys.py).
RUN_FAILED_CONCLUSIONS = tuple(c for c in FAILED_CONCLUSIONS if c != "CANCELLED")
# GitLab pipelines after the merge that have not deployed and will not by
# themselves: a manual job, a delayed start, a resource another pipeline holds.
GITLAB_HELD = ("manual", "scheduled", "waiting_for_resource")
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::\d{1,5})?")
SCP_URL = re.compile(r"^(?:[\w.-]+@)?(?P<host>[A-Za-z0-9.-]+):(?!//)(?P<path>.+)$")


class HostError(Exception):
    """The host could not do what was asked; the message says why, for a
    person. `status` is the HTTP status (0 when there was no answer).
    `temporary`: the same call may work later (no network, a rate limit, a
    fault of the host), so the caller waits instead of giving up."""

    def __init__(self, message: str, detail: str = "", status: int = 0, temporary: bool = False) -> None:
        super().__init__(message)
        self.detail, self.status, self.temporary = detail, status, temporary


@dataclass(frozen=True)
class Remote:
    """A repository on a host: `host` ("github.com"), `slug` ("owner/name";
    GitLab: "group/sub/name") and `kind` ("github", "gitlab"; None when the
    host is not known yet)."""
    host: str
    slug: str
    kind: str | None


@dataclass(frozen=True)
class Opened:
    number: int
    url: str


@dataclass(frozen=True)
class Check:
    name: str
    state: str  # "pending", "passing" or "failing"
    ref: str = ""  # what `failed_log` needs (a job id)


@dataclass(frozen=True)
class Pipeline:
    """One thing the host ran for a commit on a branch: a GitHub Actions
    workflow run or a GitLab pipeline. `failed` names its failed jobs (their
    `ref` opens the log, see `failed_log`); `at` is when it last changed, as
    the host wrote it; `status` is the host's own word for it."""
    name: str
    # "pending", "passing", "failing", "cancelled" (the host stopped it, most
    # often for a newer run) or "held" (GitLab: waits for a manual step)
    state: str
    url: str = ""
    at: str = ""
    failed: tuple[Check, ...] = ()
    status: str = ""


@dataclass
class View:
    """A pull request as the host sees it now."""
    number: int
    url: str
    state: str  # "open", "merged" or "closed"
    head_sha: str
    merge_sha: str | None
    review: str = "none"  # "none", "approved" or "changes_requested"
    checks: list[Check] = field(default_factory=list)
    # reviews and comments, oldest first: {"id", "kind", "author", "author_id",
    # "association", "state", "body", "at", "path", "line"}
    feedback: list[dict] = field(default_factory=list)

    @property
    def checks_state(self) -> str:
        """One word for all checks: none, pending, passing or failing."""
        if not self.checks:
            return "none"
        states = {c.state for c in self.checks}
        if "failing" in states:
            return "failing"
        return "pending" if "pending" in states else "passing"


# ------------------------------------------------------------ remotes


def parse_remote(url: str | None, kind_of=None) -> Remote | None:
    """The host and repository an `origin` URL points at (ssh `git@host:a/b.git`,
    `ssh://git@host:22/a/b`, `https://[user@]host[:port]/a/b(.git)`); None for a
    local path or anything else. `kind_of(host)` names the provider of a host
    that is neither github.com nor gitlab.com (a saved connection)."""
    url = (url or "").strip()
    host = path = None
    parsed = urllib.parse.urlsplit(url) if "://" in url else None
    if parsed is not None and parsed.scheme in ("https", "http", "ssh", "git+ssh") and parsed.hostname:
        host = parsed.hostname.lower()
        if parsed.scheme in ("https", "http") and parsed.port:
            host = f"{host}:{parsed.port}"
        path = parsed.path
    elif parsed is None and (match := SCP_URL.match(url)) and "/" not in match["host"]:
        host, path = match["host"].lower(), match["path"]
    if not host or not path:
        return None
    slug = path.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    parts = [p for p in slug.split("/") if p]
    if len(parts) < 2 or any(p in (".", "..") for p in parts):
        return None
    if host.startswith("www."):
        host = host[4:]
    kind = KNOWN_HOSTS.get(host) or (kind_of(host) if kind_of else None)
    if kind == "github" and len(parts) != 2:
        return None
    return Remote(host, "/".join(parts), kind)


def api_base(kind: str, host: str) -> str:
    override = os.environ.get("VIBETRACK_API_BASE_" + re.sub(r"[^A-Z0-9]", "_", host.upper()))
    if override:
        return override.rstrip("/")
    if kind == "github":
        return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"
    return f"https://{host}/api/v4"


# ---------------------------------------------------------- transport


# The token is an "unredirected" header (`Client.raw`): urllib does not carry it
# to the address of a redirect, so a redirect to another host (GitHub's log
# downloads) gets no token.
_opener = urllib.request.build_opener()


def scrub(text: str, token: str | None) -> str:
    return text.replace(token, "[token]") if token else text


def rate_limited(status: int, headers, text: str) -> bool:
    """The host refuses for now because of too many calls. GitHub answers 403
    as well as 429 for that, with `x-ratelimit-remaining: 0`, `retry-after` or
    only a message; a 403 without any of them is a missing right."""
    if status == 429:
        return True
    get = headers.get if headers is not None else {}.get
    return status == 403 and (get("x-ratelimit-remaining") == "0" or bool(get("retry-after"))
                              or "rate limit" in text.lower())


class Client:
    """Calls to one host's API with one token."""

    def __init__(self, kind: str, host: str, token: str | None) -> None:
        self.kind, self.host, self.token = kind, host, token
        self.base = api_base(kind, host)

    def headers(self) -> dict:
        out = {"User-Agent": USER_AGENT}
        if self.kind == "github":
            out.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        else:
            out["Accept"] = "application/json"
        return out

    def raw(self, method: str, path: str, body: dict | None = None, query: dict | None = None,
            limit: int = READ_LIMIT) -> bytes:
        if not self.token:
            raise HostError(f"There is no token for {self.host}. Add one on the Connections page.")
        url = self.base + path + ("?" + urllib.parse.urlencode(query, doseq=True) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers=self.headers())
        if data is not None:
            request.add_header("Content-Type", "application/json")
        # never sent on to the address of a redirect (see `_opener`)
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with _opener.open(request, timeout=HTTP_TIMEOUT) as answer:
                return answer.read(limit)
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read(4000).decode("utf-8", "replace")
            except OSError:
                text = ""
            limited = rate_limited(exc.code, exc.headers, text)
            raise HostError(self.explain(exc.code, text, limited), scrub(text, self.token)[:2000], exc.code,
                            temporary=limited or exc.code >= 500) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise HostError(f"{self.host} could not be reached ({scrub(str(reason), self.token)[:200]}). "
                            "It is tried again.", temporary=True) from None

    def json(self, method: str, path: str, body: dict | None = None, query: dict | None = None):
        raw = self.raw(method, path, body, query)
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise HostError(f"{self.host} answered with something that is not JSON.", temporary=True) from None

    def pages(self, path: str, query: dict | None = None, key: str | None = None) -> list:
        """Every entry of a list, page after page (both hosts count pages from
        1 and give PAGE_SIZE entries at most); `key`: the field of the answer
        that holds the list. At most MAX_PAGES pages are read."""
        found: list = []
        for page in range(1, MAX_PAGES + 1):
            answer = self.json("GET", path, query={**(query or {}), "per_page": PAGE_SIZE, "page": page}) or {}
            part = (answer.get(key) if key else answer) or []
            found += part
            if len(part) < PAGE_SIZE:
                break
        return found

    def explain(self, status: int, text: str, limited: bool = False) -> str:
        """A sentence for a person; never the token."""
        low = text.lower()
        if status == 401:
            return f"{self.host} rejected the token. Save a new one on the Connections page."
        if limited or (status == 403 and "rate limit" in low):
            return f"{self.host} says the API rate limit is used up. It is tried again later."
        if status == 403:
            return f"The token for {self.host} lacks the rights for this. See the how-to on the Connections page."
        if status == 404:
            return (f"{self.host} does not know this repository or pull request, or the token cannot see it. A token "
                    "limited to chosen repositories must include this one: see the Connections page.")
        if status >= 500:
            return f"{self.host} has a fault of its own (HTTP {status}). It is tried again later."
        if "no commits between" in low:
            return "The branch has no commits that the base branch lacks, so there is nothing to open a pull request for."
        if status in (409, 422) and "already exists" in low:
            return "A pull request for this branch exists already."
        try:
            message = json.loads(text).get("message")
        except (ValueError, AttributeError):
            message = None
        message = scrub(str(message), self.token)[:300] if message else f"HTTP {status}"
        return f"{self.host} refused: {message}."


# ---------------------------------------------------------- providers


class Provider:
    """The interface both hosts implement."""

    kind = ""

    def __init__(self, host: str, token: str | None) -> None:
        self.host = host
        self.client = Client(self.kind, host, token)

    @property
    def word(self) -> str:
        return WORDS[self.kind]

    def whoami(self) -> str: ...  # the login the token belongs to

    def default_branch(self, slug: str) -> str: ...

    def find_open(self, slug: str, head: str) -> Opened | None: ...

    def open(self, slug: str, head: str, base: str, title: str, body: str) -> Opened: ...

    def view(self, slug: str, number: int) -> View: ...

    def trusted(self, slug: str, item: dict, me: str) -> bool: ...

    def failed_log(self, slug: str, check: Check) -> str: ...

    def close(self, slug: str, number: int, comment: str) -> None: ...

    def commit_runs(self, slug: str, sha: str, branch: str) -> list[Pipeline]: ...  # what ran for a pushed commit


class GitHub(Provider):
    kind = "github"

    def whoami(self) -> str:
        return str((self.client.json("GET", "/user") or {}).get("login") or "")

    def default_branch(self, slug: str) -> str:
        return str((self.client.json("GET", f"/repos/{slug}") or {}).get("default_branch") or "")

    def find_open(self, slug: str, head: str) -> Opened | None:
        owner = slug.split("/")[0]
        found = self.client.json("GET", f"/repos/{slug}/pulls", query={"head": f"{owner}:{head}", "state": "open"})
        if not found:
            return None
        return Opened(int(found[0]["number"]), str(found[0].get("html_url") or ""))

    def open(self, slug: str, head: str, base: str, title: str, body: str) -> Opened:
        made = self.client.json("POST", f"/repos/{slug}/pulls",
                                {"title": title, "head": head, "base": base, "body": body})
        return Opened(int(made["number"]), str(made.get("html_url") or ""))

    def action_checks(self, slug: str, head: str) -> list[Check]:
        """The checks of a commit read from its GitHub Actions runs: one per
        run, and for a failed run one per failed job (its id opens the log)."""
        found: list[Check] = []
        for run in self.client.pages(f"/repos/{slug}/actions/runs", {"head_sha": head}, "workflow_runs"):
            status, conclusion = (run.get("status") or "").upper(), (run.get("conclusion") or "").upper()
            name = str(run.get("name") or "workflow")
            if status != "COMPLETED":
                found.append(Check(name, "pending"))
            elif conclusion not in FAILED_CONCLUSIONS:
                found.append(Check(name, "passing"))
            else:
                failed = self.failed_jobs(slug, run["id"], name)
                found.extend(failed)
                if not failed:
                    found.append(Check(name, "failing"))
        return found

    def failed_jobs(self, slug: str, run_id: int, name: str) -> list[Check]:
        """The failed jobs of a finished Actions run (one check per job; its id opens the log)."""
        jobs = self.client.pages(f"/repos/{slug}/actions/runs/{int(run_id)}/jobs", {"filter": "latest"}, "jobs")
        return [Check(f"{name} / {job.get('name') or 'job'}", "failing", str(job["id"]))
                for job in jobs if (job.get("conclusion") or "").upper() in FAILED_CONCLUSIONS]

    def commit_runs(self, slug: str, sha: str, branch: str) -> list[Pipeline]:
        """Every workflow run GitHub Actions started for a push of `sha` to `branch`."""
        query = {"head_sha": sha, "event": "push", **({"branch": branch} if branch else {})}
        found = []
        for run in self.client.pages(f"/repos/{slug}/actions/runs", query, "workflow_runs"):
            if run.get("head_sha") not in (None, sha):
                continue
            status, conclusion = (run.get("status") or "").upper(), (run.get("conclusion") or "").upper()
            name = str(run.get("name") or "workflow")
            state = ("pending" if status != "COMPLETED" else
                     "cancelled" if conclusion == "CANCELLED" else
                     "failing" if conclusion in RUN_FAILED_CONCLUSIONS else "passing")
            failed = tuple(self.failed_jobs(slug, run["id"], name)) if state == "failing" and run.get("id") else ()
            found.append(Pipeline(name, state, str(run.get("html_url") or ""), str(run.get("updated_at") or ""),
                                  failed, (conclusion or status).lower()))
        return found

    def view(self, slug: str, number: int) -> View:
        pull = self.client.json("GET", f"/repos/{slug}/pulls/{int(number)}") or {}
        state = "merged" if pull.get("merged") or pull.get("merged_at") else (
            "closed" if pull.get("state") == "closed" else "open")
        head = str((pull.get("head") or {}).get("sha") or "")
        view = View(int(pull.get("number") or number), str(pull.get("html_url") or ""), state, head,
                    pull.get("merge_commit_sha") if state == "merged" else None)
        if state != "open":
            return view
        if head:
            try:
                runs = self.client.pages(f"/repos/{slug}/commits/{head}/check-runs", key="check_runs")
            except HostError as exc:
                # A fine-grained token may lack the Checks permission: the
                # runs of GitHub Actions (permission Actions, read) say the same.
                if exc.status not in (403, 404) or exc.temporary:
                    raise
                runs = []
                view.checks.extend(self.action_checks(slug, head))
            for item in runs:
                status, conclusion = (item.get("status") or "").upper(), (item.get("conclusion") or "").upper()
                word = ("pending" if status != "COMPLETED" else
                        "failing" if conclusion in FAILED_CONCLUSIONS else "passing")
                actions = ((item.get("app") or {}).get("slug") or "") == "github-actions"
                view.checks.append(Check(str(item.get("name") or "check"), word, str(item["id"]) if actions else ""))
            for item in self.client.pages(f"/repos/{slug}/commits/{head}/status", key="statuses"):
                state_word = (item.get("state") or "").upper()
                word = "failing" if state_word in FAILED_CONCLUSIONS else "passing" if state_word == "SUCCESS" else "pending"
                view.checks.append(Check(str(item.get("context") or "status"), word))
        # the reviews are read after the comments and before their line comments, so what is submitted between
        # two of these calls waits for the next look instead of being handed over in part, or twice
        for comment in self.client.pages(f"/repos/{slug}/issues/{int(number)}/comments"):
            view.feedback.append(self._item(comment, "comment", "created_at"))
        latest: dict[str, str] = {}
        sent: dict = {}  # review id -> when it was submitted ("" while it is only a draft)
        for review in self.client.pages(f"/repos/{slug}/pulls/{int(number)}/reviews"):
            sent[review.get("id")] = str(review.get("submitted_at") or "")
            login, state_word = (review.get("user") or {}).get("login") or "", (review.get("state") or "").upper()
            if state_word in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = state_word
            view.feedback.append(self._item(review, "review", "submitted_at"))
        if "CHANGES_REQUESTED" in latest.values():
            view.review = "changes_requested"
        elif "APPROVED" in latest.values():
            view.review = "approved"
        for comment in self.client.pages(f"/repos/{slug}/pulls/{int(number)}/comments"):
            item = self._item(comment, "line", "created_at")
            # a comment written as part of a review is seen by others only once the review is submitted: that
            # is its time, or one drafted before the last look and submitted after it would be passed over
            if comment.get("pull_request_review_id") is not None:
                review_at = sent.get(comment["pull_request_review_id"])
                item["at"] = max(item["at"], review_at) if review_at else ""
            view.feedback.append(item)
        view.feedback.sort(key=lambda f: f["at"])
        return view

    @staticmethod
    def _item(data: dict, kind: str, at: str) -> dict:
        user = data.get("user") or {}
        return {"id": f"{kind}-{data.get('id')}", "kind": kind, "author": str(user.get("login") or ""),
                "author_id": user.get("id"), "association": (data.get("author_association") or "").upper(),
                "state": (data.get("state") or "").upper(), "body": str(data.get("body") or ""),
                "at": str(data.get(at) or ""), "path": data.get("path") or "",
                "line": data.get("line") or data.get("original_line")}

    def trusted(self, slug: str, item: dict, me: str) -> bool:
        return bool(me) and item["author"] == me or item["association"] in GITHUB_TRUSTED

    def failed_log(self, slug: str, check: Check) -> str:
        if not check.ref:
            return ""
        return tail_bytes(self.client.raw("GET", f"/repos/{slug}/actions/jobs/{check.ref}/logs", limit=READ_LIMIT))

    def close(self, slug: str, number: int, comment: str) -> None:
        self.client.json("POST", f"/repos/{slug}/issues/{int(number)}/comments", {"body": comment})
        self.client.json("PATCH", f"/repos/{slug}/pulls/{int(number)}", {"state": "closed"})


class GitLab(Provider):
    kind = "gitlab"

    def __init__(self, host: str, token: str | None) -> None:
        super().__init__(host, token)
        self.levels: dict[tuple, int] = {}

    @staticmethod
    def project(slug: str) -> str:
        return "/projects/" + urllib.parse.quote(slug, safe="")

    def whoami(self) -> str:
        return str((self.client.json("GET", "/user") or {}).get("username") or "")

    def default_branch(self, slug: str) -> str:
        return str((self.client.json("GET", self.project(slug)) or {}).get("default_branch") or "")

    def find_open(self, slug: str, head: str) -> Opened | None:
        found = self.client.json("GET", self.project(slug) + "/merge_requests",
                                 query={"state": "opened", "source_branch": head})
        if not found:
            return None
        return Opened(int(found[0]["iid"]), str(found[0].get("web_url") or ""))

    def open(self, slug: str, head: str, base: str, title: str, body: str) -> Opened:
        made = self.client.json("POST", self.project(slug) + "/merge_requests",
                                {"source_branch": head, "target_branch": base, "title": title,
                                 "description": body, "remove_source_branch": True})
        return Opened(int(made["iid"]), str(made.get("web_url") or ""))

    def pipeline_failures(self, slug: str, pipeline_id: int) -> list[Check]:
        """The failed jobs of a pipeline that may not fail (one check per job; its id opens the log)."""
        jobs = self.client.pages(self.project(slug) + f"/pipelines/{int(pipeline_id)}/jobs", {"scope[]": "failed"})
        return [Check(str(j.get("name") or "job"), "failing", str(j.get("id") or "")) for j in jobs
                if not j.get("allow_failure")]

    def commit_runs(self, slug: str, sha: str, branch: str) -> list[Pipeline]:
        """Every pipeline GitLab ran for a push of `sha` to `branch`: not the
        scheduled, API, trigger or merge request pipelines of the same commit,
        which are not the deploy of the merge."""
        found = []
        query = {"sha": sha, "source": "push", **({"ref": branch} if branch else {})}
        for pipe in self.client.pages(self.project(slug) + "/pipelines", query):
            status = (pipe.get("status") or "").lower()
            state = ("passing" if status in ("success", "skipped") else
                     "failing" if status == "failed" else
                     "cancelled" if status == "canceled" else
                     "held" if status in GITLAB_HELD else "pending")
            failed = ()
            if status == "failed" and pipe.get("id"):
                failed = tuple(self.pipeline_failures(slug, pipe["id"]))
            found.append(Pipeline(f"pipeline {pipe.get('id') or ''}".strip(), state, str(pipe.get("web_url") or ""),
                                  str(pipe.get("updated_at") or ""), failed, status))
        return found

    def view(self, slug: str, number: int) -> View:
        where = self.project(slug) + f"/merge_requests/{int(number)}"
        mr = self.client.json("GET", where) or {}
        raw_state = mr.get("state") or ""
        # `locked` lasts only while GitLab merges it: still open, the next look sees how it ended
        state = raw_state if raw_state in ("merged", "closed") else "open"
        view = View(int(mr.get("iid") or number), str(mr.get("web_url") or ""), state, str(mr.get("sha") or ""),
                    merged_as(mr) if state == "merged" else None)
        if state != "open":
            return view
        pipeline = mr.get("head_pipeline") or mr.get("pipeline") or {}
        status = (pipeline.get("status") or "").lower()
        if status == "failed" and pipeline.get("id"):
            view.checks = self.pipeline_failures(slug, pipeline["id"]) or [Check("pipeline", "failing")]
        elif status:
            word = "passing" if status in ("success", "skipped", "manual") else (
                "failing" if status == "canceled" else "pending")
            view.checks = [Check("pipeline", word)]
        if mr.get("blocking_discussions_resolved") is False:
            view.review = "changes_requested"
        else:
            approvals = self.client.json("GET", where + "/approvals") or {}
            if approvals.get("approved") is True and approvals.get("approved_by"):
                view.review = "approved"
        for note in self.client.pages(where + "/notes", {"sort": "asc"}):
            if note.get("system"):
                continue
            author = note.get("author") or {}
            position = note.get("position") or {}
            view.feedback.append({
                "id": f"note-{note.get('id')}", "kind": "line" if position else "comment",
                "author": str(author.get("username") or ""), "author_id": author.get("id"), "association": "",
                "state": "", "body": str(note.get("body") or ""), "at": str(note.get("created_at") or ""),
                "path": position.get("new_path") or "", "line": position.get("new_line")})
        view.feedback.sort(key=lambda f: f["at"])
        return view

    def trusted(self, slug: str, item: dict, me: str) -> bool:
        if me and item["author"] == me:
            return True
        if item.get("author_id") is None:
            return False
        key = (slug, item["author_id"])
        if key not in self.levels:
            try:
                member = self.client.json("GET", self.project(slug) + f"/members/all/{int(item['author_id'])}") or {}
                self.levels[key] = int(member.get("access_level") or 0)
            except HostError as exc:
                if exc.status != 404:
                    raise
                self.levels[key] = 0
        return self.levels[key] >= GITLAB_DEVELOPER

    def failed_log(self, slug: str, check: Check) -> str:
        if not check.ref:
            return ""
        return tail_bytes(self.client.raw("GET", self.project(slug) + f"/jobs/{int(check.ref)}/trace"))

    def close(self, slug: str, number: int, comment: str) -> None:
        where = self.project(slug) + f"/merge_requests/{int(number)}"
        self.client.json("POST", where + "/notes", {"body": comment})
        self.client.json("PUT", where, {"state_event": "close"})


def merged_as(mr: dict) -> str | None:
    """The commit a merged GitLab merge request put on the target branch, the
    one the push pipeline runs for: the merge commit; without one (a
    fast-forward merge) the squash commit; without that either (a plain
    fast-forward) the merge request's own head."""
    return mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or mr.get("sha") or None


PROVIDERS = {"github": GitHub, "gitlab": GitLab}


def tail_bytes(raw: bytes, limit: int = LOG_LIMIT) -> str:
    return raw[-limit:].decode("utf-8", "replace")


def provider(kind: str, host: str, token: str | None) -> Provider:
    if kind not in PROVIDERS:
        raise HostError(f"Connect {host} on the Connections page first: VibeTrack does not know whether it is GitHub or GitLab.")
    return PROVIDERS[kind](host, token)
