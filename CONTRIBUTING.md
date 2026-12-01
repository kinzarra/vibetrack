# Contributing

Thanks for helping. VibeTrack is small on purpose; please keep changes focused.

## Set up

```sh
uv sync                                   # Python 3.11+ and the dev dependencies
uv run pytest                             # the whole suite, in parallel: about 20 s
git config core.hooksPath .githooks       # secret scan and lint before every commit
```

The pre-commit hook needs [gitleaks](https://github.com/gitleaks/gitleaks)
(`brew install gitleaks`) and blocks the commit without it. It also runs
`uv run ruff check src tests` when Python files are staged and blocks the
commit on a finding.

## Lint and dead code

```sh
uv run ruff check src tests               # must report nothing; --fix removes unused imports
uv run vulture                            # unused code, 80% sure (config in pyproject.toml); must report nothing
```

The ruff rules are pinned in `pyproject.toml` (real errors only: unused
imports and variables, undefined names). Vulture at a lower confidence also
lists route handlers and other code reached through decorators; those are not
dead.

## Speed

`scripts/bench_dashboard.py` times Home, `/tasks`, `/agents` and one scheduler
tick on made-up data (`VIBETRACK_HOME=$(mktemp -d) uv run python
scripts/bench_dashboard.py 5000 500`). Each page should stay under 100 ms
there, and a tick must not read every run (`tests/test_queries.py` checks the
tick). Keep `status IN ('queued', 'running')` without an `ORDER BY` in
queries on `runs`: only that form uses the partial index.

## Tests

`uv run pytest` runs on every core (pytest-xdist, `-n auto --dist loadgroup`
in `pyproject.toml`): 1,010 tests in about 30 s instead of 2 minutes.

```sh
uv run pytest -n 0                        # one process, for a debugger, `-s` or `--pdb`
uv run pytest -p no:xdist -o addopts=""   # the same without the plugin
uv run pytest -k sigterm -n 0             # a few tests
uv run pytest --durations=15              # the slowest ones
```

Tests run side by side, so each one must keep to its own corner: files in
`tmp_path`, `VIBETRACK_HOME` and other environment through `monkeypatch`, a free
port from `free_port()` (never a fixed one), and no `launchctl` or
`~/Library/LaunchAgents` (an autouse fixture fails the test; use
`fake_launchd`) and never `~/.vibetrack`: the autouse fixture in `tests/conftest.py` gives each test a temporary
`VIBETRACK_HOME` and fails one that opens the live folder. A test that cannot run beside others gets
`@pytest.mark.xdist_group("name")`: the tests of one group run on one worker.
Do not wait with a real `sleep` for longer than a test needs; shorten the
timeout or tick instead.

To try the dashboard without touching your real data, use a separate folder
and port:

```sh
VIBETRACK_HOME=/tmp/vt-dev VIBETRACK_PORT=7979 uv run vibetrack web
VIBETRACK_HOME=/tmp/vt-dev VIBETRACK_PORT=7979 uv run vibetrack open
```

## Rules

- No secrets, tokens, personal paths or real data in code, tests or docs.
- User-facing text and code are in English.
- The dashboard's Content-Security-Policy allows no inline scripts or styles:
  no `<script>` blocks, no `style=` attributes, no `on...=` handlers, and never
  `|safe` in templates. Put behaviour in `static/app.js` and styles in
  `static/app.css`.
- Database changes are new migrations appended to `db.MIGRATIONS`; never edit
  an existing one.
- Every new migration is idempotent: it must apply to a database that already
  holds what it creates, because code of a branch may have run on the live
  database before the merge. Use `CREATE TABLE/INDEX IF NOT EXISTS`, and for a
  column `db.add_column_if_missing(conn, table, column, ddl)` inside a
  migration written as a function `fn(conn)` (an entry of `MIGRATIONS` may be
  SQL or such a function). The merge queue tries the migrations of a branch on a
  copy of the live database and refuses the merge when one fails.
- Everything that changes data goes through `store` (validation, `Invalid`).
  Everything the dashboard reads is SQL in `queries.py`; `web/*.py` runs no
  SQL (`tests/test_queries.py` fails on `.execute(` there).
- A task's status is `canceled`; a run's and a merge item's is `cancelled`
  (both are in `CHECK` constraints). Do not "fix" one to match the other.
- A dashboard test client logs in first: use `logged_in(app, base_url)` from
  `tests/conftest.py`.
- Add a test with every fix, and a line to `CHANGELOG.md` under `[Unreleased]`.
- Style: short functions with a docstring that says why, plain names, no
  dependencies without a good reason.
