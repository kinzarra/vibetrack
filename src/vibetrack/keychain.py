"""Passwords of the owner's databases, kept in the login Keychain of this Mac.

The Connections page used to keep no password at all: a pasted connection
string was used for one check and dropped, and agents were told to look for
the password in the project's env files, where it often is not. Now the
password goes to the Keychain (service `dev.vibetrack.database`, the
database's name as the account), never to a file of VibeTrack, and a run of
a project the database is given to gets it in its environment (runner.py).

`security` is driven through its interactive mode on stdin, with the password
as hex (`-X`): it never shows up in a process list or a shell history. What
is kept is the password in base64 (`b64:` first): `security -w` prints a
password with other than plain ASCII characters as hex, and a password that
is itself hex could not be told apart.
Tests set `VIBETRACK_KEYCHAIN_FILE`, and the passwords then live in that JSON
file instead.
"""

import base64
import binascii
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from vibetrack import paths, store

SERVICE = "dev.vibetrack.database"
FAKE_ENV = "VIBETRACK_KEYCHAIN_FILE"
TIMEOUT = 10
PREFIX = "b64:"
NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


NOT_FOUND = 44  # `security` exits with it when there is no such item


def service() -> str:
    """The Keychain is one for the whole Mac: a copy of VibeTrack with a data
    folder of its own (a trial, a development copy) keeps its passwords apart,
    or saving `shop` there would replace the live one."""
    home = paths.home().resolve()
    if home == (Path.home() / ".vibetrack").resolve():
        return SERVICE
    return f"{SERVICE}.{hashlib.sha256(str(home).encode()).hexdigest()[:12]}"


def _fake() -> Path | None:
    value = os.environ.get(FAKE_ENV)
    return Path(value) if value else None


def _fake_load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _account(name: str) -> str:
    if not name or not set(name) <= NAME_OK:
        raise store.Invalid("a database name for the Keychain is letters, digits, dot, dash and underscore", "name")
    return name


def _security() -> str:
    found = shutil.which("security") or ("/usr/bin/security" if Path("/usr/bin/security").exists() else None)
    if found is None:
        raise store.Invalid("this Mac has no `security` command, so the password cannot go to the Keychain",
                            "password")
    return found


def _interactive(command: str) -> subprocess.CompletedProcess:
    return subprocess.run([_security(), "-i"], input=command + "\n", capture_output=True, text=True,
                          timeout=TIMEOUT)


def save(name: str, password: str) -> None:
    """Keep `password` for the database `name`, replacing an earlier one."""
    account = _account(name)
    fake = _fake()
    if fake is not None:
        data = _fake_load(fake)
        data[account] = password
        fake.write_text(json.dumps(data))
        return
    kept = PREFIX + base64.b64encode(password.encode("utf-8")).decode("ascii")
    hexed = kept.encode("ascii").hex()
    try:
        done = _interactive(
            f"add-generic-password -U -s {service()} -a {account} -l \"VibeTrack: {account}\" -X {hexed}")
    except (OSError, subprocess.TimeoutExpired):  # the unlock dialog was left open, say
        raise store.Invalid("the Keychain did not answer; unlock it and save again", "password") from None
    if done.returncode != 0 or "error" in (done.stderr or "").lower():
        raise store.Invalid("the Keychain did not take the password; unlock it and save again", "password")


def get(name: str) -> str | None:
    """The kept password of the database `name`, or None."""
    try:
        account = _account(name)
    except store.Invalid:
        return None
    fake = _fake()
    if fake is not None:
        return _fake_load(fake).get(account)
    try:
        done = subprocess.run([_security(), "find-generic-password", "-s", service(), "-a", account, "-w"],
                              capture_output=True, text=True, timeout=TIMEOUT)
    except (store.Invalid, OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return _unwrap(done.stdout.strip())


def missing(name: str) -> bool:
    """The Keychain says it has no password for `name`. False also when it
    could not be asked (locked, no answer): then nobody knows."""
    fake = _fake()
    if fake is not None:
        return name not in _fake_load(fake)
    try:
        done = subprocess.run([_security(), "find-generic-password", "-s", service(), "-a", _account(name)],
                              capture_output=True, text=True, timeout=TIMEOUT)
    except (store.Invalid, OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == NOT_FOUND


def _unwrap(kept: str) -> str | None:
    if not kept.startswith(PREFIX):
        return None  # not one VibeTrack wrote
    try:
        return base64.b64decode(kept[len(PREFIX):], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def forget(name: str) -> None:
    """Remove the kept password of the database `name`, if there is one."""
    try:
        account = _account(name)
    except store.Invalid:
        return
    fake = _fake()
    if fake is not None:
        data = _fake_load(fake)
        if data.pop(account, None) is not None:
            fake.write_text(json.dumps(data))
        return
    try:
        subprocess.run([_security(), "delete-generic-password", "-s", service(), "-a", account],
                       capture_output=True, text=True, timeout=TIMEOUT)
    except (store.Invalid, OSError, subprocess.TimeoutExpired):
        pass
