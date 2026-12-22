"""Settings every VibeTrack process reads: `~/.vibetrack/settings.json`.

An environment variable still wins (handy for one command or a test), but a
value set in the environment of a terminal never reaches the daemon that
launchd starts. The file does: the daemon, the dashboard, the CLI and the MCP
server all read the same one. Set values with `vibetrack config KEY VALUE`.
"""

import fcntl
import json
import os
from dataclasses import dataclass

from vibetrack import paths


@dataclass(frozen=True)
class Setting:
    env: str
    default: int
    help: str
    minimum: int = 0
    maximum: int | None = None

    def describe(self) -> str:
        """The values the setting takes, for an error message."""
        if self.maximum is None:
            return f"a whole number, {self.minimum} or more" if self.minimum else "a whole number of days (0 keeps everything)"
        return f"a whole number from {self.minimum} to {self.maximum}"


SETTINGS = {
    "log_days": Setting(
        "VIBETRACK_LOG_DAYS", 30,
        "days a run's log is kept; 0 keeps every log",
    ),
    "attach_days": Setting(
        "VIBETRACK_ATTACH_DAYS", 60,
        "days after a task is Done or Canceled before the originals of its attachments "
        "are deleted (a small preview stays); 0 keeps everything",
    ),
    "worktree_days": Setting(
        "VIBETRACK_WORKTREE_DAYS", 14,
        "days a run's git worktree stays after its last activity when no run uses it; then the "
        "folder is removed (unsaved changes are committed to its branch first, the branch stays); "
        "0 keeps every worktree",
    ),
    "workers": Setting(
        "VIBETRACK_WORKERS", 4,
        "runs the daemon works on at once, in all (1 to 8; 1 runs one task at a time); "
        "applies after the daemon restarts (vibetrack install)",
        minimum=1, maximum=8,
    ),
    "opus_share": Setting(
        "VIBETRACK_OPUS_SHARE", 40,
        "the most of a day's runs (in percent) that the auto model may put on opus for risky "
        "work; planning an epic and a step up after failures still use opus; 100 means no limit",
        minimum=0, maximum=100,
    ),
    "limit_batch": Setting(
        "VIBETRACK_LIMIT_BATCH", 2,
        "tasks woken per tick when the subscription's limit resets (1 to 6); fewer spreads "
        "the burst of resumed sessions",
        minimum=1, maximum=6,
    ),
    "pause_at_week": Setting(
        "VIBETRACK_PAUSE_AT_WEEK", 0,
        "the queue starts no new runs once this much of the weekly usage window (in percent) "
        "is used; 0 never pauses",
        minimum=0, maximum=100,
    ),
    "update_check": Setting(
        "VIBETRACK_UPDATE_CHECK", 1,
        "1 asks GitHub for a new VibeTrack release every 6 hours and shows a banner with "
        "Update now; 0 never asks",
        minimum=0, maximum=1,
    ),
}


def path():
    return paths.home() / "settings.json"


def load() -> dict:
    """The file's values; a missing or broken file is an empty one."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_days(value) -> int | None:
    """A whole number >= 0, or None for anything else."""
    if isinstance(value, bool):
        return None
    try:
        days = int(str(value).strip())
    except ValueError:
        return None
    return days if days >= 0 else None


def parse(key: str, value) -> int | None:
    """The value of setting `key` (a whole number inside its range), or None."""
    setting = SETTINGS[key]
    number = parse_days(value)
    if number is None or number < setting.minimum or (setting.maximum is not None and number > setting.maximum):
        return None
    return number


def lookup(key: str) -> tuple[int, str]:
    """(value, where it came from: 'env', 'file' or 'default')."""
    setting = SETTINGS[key]
    value = parse(key, os.environ.get(setting.env) or "")
    if value is not None:
        return value, "env"
    value = parse(key, load().get(key, ""))
    if value is not None:
        return value, "file"
    return setting.default, "default"


def days(key: str) -> int:
    return lookup(key)[0]


def workers() -> int:
    """How many runs the daemon works on at once (read when it starts)."""
    return lookup("workers")[0]


def value(key: str) -> int:
    return lookup(key)[0]


# A profile is a bundle of the settings above, for people who do not want to
# tune each one. Choosing one writes its values; `workers` applies after the
# daemon restarts.
PROFILES = {
    "economy": {
        "label": "Economy",
        "summary": "Two agents at a time, opus only when it really pays off, a gentle restart after the limit.",
        "values": {"workers": 2, "opus_share": 15, "limit_batch": 1, "pause_at_week": 85},
    },
    "balance": {
        "label": "Balance",
        "summary": "Three agents at a time, opus for risky work up to a third of the runs.",
        "values": {"workers": 3, "opus_share": 35, "limit_batch": 2, "pause_at_week": 95},
    },
    "max": {
        "label": "Maximum",
        "summary": "Six agents at a time and no opus limit: the fastest, and it uses the subscription quickly.",
        "values": {"workers": 6, "opus_share": 100, "limit_batch": 6, "pause_at_week": 0},
    },
}


def current_profile() -> str | None:
    """The profile whose values are all in effect, or None for a custom mix."""
    for key, profile in PROFILES.items():
        if all(value(name) == wanted for name, wanted in profile["values"].items()):
            return key
    return None


def apply_profile(key: str) -> None:
    save_many(PROFILES[key]["values"])


def save(key: str, value: int | None) -> None:
    """Write one value; None removes it (back to the default)."""
    save_many({key: value})


def save_many(values: dict[str, int | None]) -> None:
    """Write these values together. The dashboard and the `vibetrack config`
    of a terminal are different processes, and each writes the whole file back:
    under a lock, so that neither undoes the other's change. A file that is
    there but cannot be read is left alone: it holds someone's settings."""
    for key in values:
        if key not in SETTINGS:
            raise KeyError(key)
    target = path()
    with open(target.with_name(target.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load()
        if not data and target.exists() and not readable(target):
            raise Unreadable(f"{target} is not valid JSON: correct it or move it away, then save again")
        for key, value in values.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = int(value)
        temp = target.with_name(target.name + ".tmp")
        paths.write_private(temp, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())
        os.replace(temp, target)


class Unreadable(ValueError):
    """settings.json holds something, but not settings."""


def readable(target) -> bool:
    try:
        return isinstance(json.loads(target.read_text(encoding="utf-8") or "{}"), dict)
    except (OSError, ValueError):
        return False
