"""The dashboard login: a secret on disk, and sessions in the database.

Any local process can connect to 127.0.0.1, so knowing the port is not
enough. The secret lives in `~/.vibetrack/secret` (0600, readable by the
user only); `vibetrack open` opens `/login?t=<secret>`, which proves the
person at the terminal is the owner: it creates a row of `sessions` for the
owner (see `users.py`) and sets a cookie holding a random token (HttpOnly,
SameSite=Strict). The database keeps only the token's hash. Every other
request needs a cookie whose session exists and has not expired; its user is
the current user (`request.state.user`, see web/app.py).

A session lasts `TTL` from the last time it was used, and the daemon's
housekeeping deletes expired ones. The secret is kept across restarts (links
keep working) and replaced with `vibetrack secret --rotate`, which also
deletes every session, so every browser is logged out. The dashboard re-reads
the secret file when it changes, so a rotation takes effect without a restart.
The cookies of VibeTrack before sessions (an HMAC of the secret) are not
honored: each browser logs in once more.
"""

import hashlib
import hmac
import os
import json
import secrets
import sqlite3
import threading
from pathlib import Path

from vibetrack import db, paths

COOKIE = "vt_session"
TTL = 30 * 86400  # a session expires this long after it was last used
COOKIE_MAX_AGE = TTL
TOUCH_EVERY = 60  # seconds between writes of `last_seen_at` for one session
MAX_SESSIONS = 50  # per user; `vibetrack open` makes a new one each time
USER_AGENT_MAX = 300
SECRET_BYTES = 32
TOKEN_BYTES = 32

_lock = threading.Lock()
_cache: dict[str, tuple[tuple, str]] = {}


def _write_new(path: Path, value: str, replace: bool) -> None:
    """Write the secret to a private temporary file, then move it in place:
    a reader never sees a half-written secret. Without `replace`, an existing
    secret (created meanwhile by another process) wins."""
    tmp = path.with_name(f".secret-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        paths.write_private(tmp, (value + "\n").encode())
        if replace:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
    finally:
        tmp.unlink(missing_ok=True)


def form_token() -> str:
    """The token every form of the dashboard carries (see `require_token`
    in web/app.py). Derived from the secret, not made anew by each process:
    a page left open across a restart of the daemon keeps working, where a
    per-process token made its buttons fail until the page was reloaded.
    It changes when the secret does."""
    return hmac.new(secret().encode(), b"vibetrack form token", hashlib.sha256).hexdigest()


def secret() -> str:
    """The current secret, created on first use."""
    path = paths.secret_path()
    with _lock:
        try:
            st = path.stat()
        except FileNotFoundError:
            _write_new(path, secrets.token_urlsafe(SECRET_BYTES), replace=False)
            st = path.stat()
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
        cached = _cache.get(str(path))
        if cached and cached[0] == key:
            return cached[1]
        if st.st_mode & 0o077:
            paths.chmod_quietly(path, paths.PRIVATE_FILE)
        value = path.read_text(encoding="utf-8").strip()
        if len(value) < 32:
            # An empty or damaged file: start over with a fresh secret.
            value = secrets.token_urlsafe(SECRET_BYTES)
            _write_new(path, value, replace=True)
            st = path.stat()
            key = (st.st_ino, st.st_mtime_ns, st.st_size)
        _cache[str(path)] = (key, value)
        return value


def rotate(conn=None) -> str:
    """A new secret; every existing login and link stops working: the sessions
    go with the old secret. Without `conn` the database is opened here."""
    value = secrets.token_urlsafe(SECRET_BYTES)
    with _lock:
        _write_new(paths.secret_path(), value, replace=True)
        _cache.clear()
    if conn is not None:
        revoke_all(conn)
    else:
        own = db.connect()
        try:
            revoke_all(own)
        finally:
            own.close()
    return value


def valid_secret(sent: str | None) -> bool:
    return isinstance(sent, str) and hmac.compare_digest(sent.encode(), secret().encode())


LINKS_KEY = "login_links"
LINK_TTL = 10 * 60


def _links(conn, now: int) -> dict:
    try:
        data = json.loads(db.get_meta(conn, LINKS_KEY) or "{}")
    except ValueError:
        data = {}
    return {k: v for k, v in data.items() if isinstance(v, int) and v > now} if isinstance(data, dict) else {}


def new_link_token(conn, now: int | None = None, ttl: int = LINK_TTL) -> str:
    """A login token for one use within `ttl` seconds: what `vibetrack open`
    puts in the address, so a link left in the browser's history, a terminal
    or a chat logs nobody in later. Only its hash is stored."""
    now = db.now() if now is None else now
    token = secrets.token_urlsafe(TOKEN_BYTES)
    links = _links(conn, now)
    links[hash_token(token)] = now + ttl
    db.set_meta(conn, LINKS_KEY, json.dumps(links))
    return token


def use_link_token(conn, sent: str | None, now: int | None = None) -> bool:
    """True once for a token from `new_link_token` that has not expired."""
    if not isinstance(sent, str) or not sent:
        return False
    now = db.now() if now is None else now
    with db.tx(conn):
        links = _links(conn, now)
        if links.pop(hash_token(sent), None) is None:
            return False
        db.set_meta(conn, LINKS_KEY, json.dumps(links))
    return True


def login_url(port: int | None = None, conn=None) -> str:
    """A one-time login link (see `new_link_token`). Without `conn` the
    database is opened here."""
    secret()  # the data folder has its secret from the first link on (it still logs in old links)
    own = conn is None
    conn = db.connect() if own else conn
    try:
        token = new_link_token(conn)
    finally:
        if own:
            conn.close()
    return f"http://127.0.0.1:{port or paths.web_port()}/login?t={token}"


# ------------------------------------------------------------ sessions


def hash_token(token: str) -> str:
    """What the database keeps of a session token. The token is random and
    long, so a plain hash is enough: a copy of the database cannot be turned
    back into a cookie."""
    return hashlib.sha256(token.encode()).hexdigest()


def create(conn, user_id: int, user_agent: str | None = None, now: int | None = None) -> str:
    """A new session of a user; returns the token for the cookie (it is not
    stored: the database holds its hash). A user keeps at most `MAX_SESSIONS`
    sessions, the least recently seen go first."""
    now = db.now() if now is None else now
    token = secrets.token_urlsafe(TOKEN_BYTES)
    agent = (user_agent or "").strip()[:USER_AGENT_MAX] or None
    with db.tx(conn):
        conn.execute(
            "INSERT INTO sessions (user_id, token_hash, created_at, last_seen_at, expires_at, user_agent) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, hash_token(token), now, now, now + TTL, agent),
        )
        conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND id NOT IN "
            "(SELECT id FROM sessions WHERE user_id = ? ORDER BY last_seen_at DESC, id DESC LIMIT ?)",
            (user_id, user_id, MAX_SESSIONS),
        )
    return token


def lookup(conn, token: str | None, now: int | None = None):
    """The user (a `users` row) of a session token, or None for an unknown or
    expired token or a disabled user. A session in use is kept alive: its
    `last_seen_at` is set (at most once per `TOUCH_EVERY` seconds, so polling
    does not write on every request) and its expiry moves to `TTL` from now."""
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        return None
    now = db.now() if now is None else now
    row = conn.execute(
        "SELECT u.*, s.id AS session_id, s.last_seen_at AS session_seen FROM sessions s "
        "JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled_at IS NULL",
        (hash_token(token), now),
    ).fetchone()
    if row is None:
        return None
    if now - row["session_seen"] >= TOUCH_EVERY:
        try:
            conn.execute("UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE id = ?",
                         (now, now + TTL, row["session_id"]))
        except (sqlite3.Error, db.SchemaError):
            pass  # a busy or read-only database must not log anyone out: the next request tries again
    return row


def revoke_all(conn) -> int:
    """Log every browser of every user out. Returns how many sessions went."""
    return conn.execute("DELETE FROM sessions").rowcount


def prune(conn, now: int | None = None) -> int:
    """Delete the expired sessions (they no longer log anyone in); returns how many."""
    now = db.now() if now is None else now
    return conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,)).rowcount
