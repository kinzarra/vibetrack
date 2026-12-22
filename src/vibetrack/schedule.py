"""Schedules for recurring tasks.

Spec syntax (local time):
    daily 09:00
    weekdays 09:00
    mon,wed,fri 18:30
    every 30m | every 2h | every 1d
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
UNITS = {"m": 60, "h": 3600, "d": 86400}
MIN_INTERVAL_SEC = 60
MAX_INTERVAL_SEC = 366 * 86400  # past the year 9999 a date cannot even be shown


class ScheduleError(ValueError):
    pass


@dataclass(frozen=True)
class Schedule:
    every_sec: int = 0
    at: time | None = None
    weekdays: frozenset[int] = frozenset()

    def next_after(self, after: float) -> int:
        """Epoch seconds of the first run strictly after `after`."""
        if self.every_sec:
            return int(after) + self.every_sec
        # Naive local datetimes: .timestamp() applies the local zone, DST included.
        base = datetime.fromtimestamp(after)
        for offset in range(8):
            candidate = datetime.combine(base.date() + timedelta(days=offset), self.at)
            if candidate.weekday() in self.weekdays and candidate.timestamp() > after:
                return int(candidate.timestamp())
        raise ScheduleError("schedule never fires")


def parse(spec: str) -> Schedule:
    parts = spec.strip().lower().split()
    if len(parts) != 2:
        raise ScheduleError(f"bad schedule {spec!r}: expected e.g. 'daily 09:00' or 'every 30m'")
    head, tail = parts

    if head == "every":
        if len(tail) < 2 or tail[-1] not in UNITS or not (tail[:-1].isascii() and tail[:-1].isdigit()):
            raise ScheduleError(f"bad interval {tail!r}: expected e.g. 30m, 2h, 1d")
        seconds = int(tail[:-1]) * UNITS[tail[-1]]
        if seconds < MIN_INTERVAL_SEC:
            raise ScheduleError("interval must be at least 1 minute")
        if seconds > MAX_INTERVAL_SEC:
            raise ScheduleError("interval must be at most 366 days")
        return Schedule(every_sec=seconds)

    if head == "daily":
        weekdays = frozenset(range(7))
    elif head == "weekdays":
        weekdays = frozenset(range(5))
    else:
        names = head.split(",")
        unknown = [n for n in names if n not in DAYS]
        if unknown:
            raise ScheduleError(f"unknown day {unknown[0]!r}: use {', '.join(DAYS)}")
        weekdays = frozenset(DAYS.index(n) for n in names)

    try:
        at = datetime.strptime(tail, "%H:%M").time()
    except ValueError:
        raise ScheduleError(f"bad time {tail!r}: expected HH:MM") from None
    return Schedule(at=at, weekdays=weekdays)
