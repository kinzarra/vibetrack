from datetime import datetime

import pytest

from vibetrack import schedule


def ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()


def nxt(spec: str, after: str) -> str:
    epoch = schedule.parse(spec).next_after(ts(after))
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")


def test_daily_later_today():
    assert nxt("daily 09:00", "2026-11-30 08:00") == "2026-11-30 09:00"


def test_daily_rolls_to_tomorrow_when_time_passed():
    assert nxt("daily 09:00", "2026-11-30 09:00") == "2026-12-01 09:00"


def test_weekdays_skip_weekend():
    # 2026-12-04 is a Friday
    assert nxt("weekdays 09:00", "2026-12-04 10:00") == "2026-12-07 09:00"


def test_named_days():
    # 2026-11-30 is a Monday
    assert nxt("wed,fri 18:30", "2026-11-30 12:00") == "2026-12-02 18:30"
    assert nxt("mon 08:00", "2026-11-30 12:00") == "2026-12-07 08:00"


def test_interval():
    assert nxt("every 30m", "2026-11-30 12:00") == "2026-11-30 12:30"
    assert nxt("every 2h", "2026-11-30 23:00") == "2026-12-01 01:00"


@pytest.mark.parametrize(
    "spec",
    ["", "daily", "daily 25:00", "every 10s", "every 0m", "every xm", "funday 09:00", "daily 9am", "a b c"],
)
def test_bad_specs_are_rejected(spec):
    with pytest.raises(schedule.ScheduleError):
        schedule.parse(spec)


@pytest.mark.parametrize("spec", ["every 9999999d", "every 99999999999999999999d", "every ²m", "every 367d"])
def test_an_interval_nobody_can_wait_for_is_refused(spec):
    """Past the year 9999 the date of the next run broke Home for good."""
    with pytest.raises(schedule.ScheduleError):
        schedule.parse(spec)
    assert schedule.parse("every 366d").every_sec == 366 * 86400
