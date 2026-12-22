"""Subscription usage seen in `claude`'s stream-json output.

`claude` prints `rate_limit_event` lines that tell how much of the Claude
subscription's usage windows is used. The shape is not a stable contract,
so everything here is defensive: an unknown shape is ignored, and nothing here
can affect a run's status.
"""

import json
import math

from vibetrack import db

META_KEY = "subscription_usage"
WINDOWS = (("five_hour", "5h limit"), ("seven_day", "week"))


def from_event(event) -> dict | None:
    """The usage windows of a `rate_limit_event`, or None when the event is
    something else or has no usable numbers. Values are kept only when they
    have the expected types."""
    if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info")
    windows = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(windows, dict):
        return None
    out = {}
    for name, _ in WINDOWS:
        window = windows.get(name)
        if not isinstance(window, dict):
            continue
        utilization = number(window.get("utilization"))
        if utilization is None or not 0 <= utilization <= 10:
            continue
        clean = {"utilization": utilization}
        resets = number(window.get("resetsAt"))
        if resets is not None and 0 < resets < 1e11:
            clean["resets_at"] = int(resets)
        status = window.get("status")
        if isinstance(status, str) and status.isprintable() and len(status) <= 40:
            clean["status"] = status
        out[name] = clean
    return {"windows": out} if out else None


def number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def save(conn, usage: dict) -> None:
    db.set_meta(conn, META_KEY, json.dumps({**usage, "seen_at": db.now()}))


def load(conn) -> dict | None:
    """The latest saved usage, shaped for display, or None."""
    raw = db.get_meta(conn, META_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("windows"), dict):
        return None
    parts = []
    for name, label in WINDOWS:
        window = data["windows"].get(name)
        if not isinstance(window, dict) or number(window.get("utilization")) is None:
            continue
        parts.append({
            "label": label,
            "percent": round(window["utilization"] * 100),
            "resets_at": window.get("resets_at") if isinstance(window.get("resets_at"), int) else None,
        })
    if not parts:
        return None
    seen = data.get("seen_at")
    return {"parts": parts, "seen_at": seen if isinstance(seen, int) else None}


def limit_resets(conn) -> int | None:
    """When the subscription window that is used up resets: the latest
    `resets_at` of a window that is rejected or at 100%, or None."""
    raw = db.get_meta(conn, META_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    windows = data.get("windows") if isinstance(data, dict) else None
    if not isinstance(windows, dict):
        return None
    found = []
    for window in windows.values():
        if not isinstance(window, dict) or not isinstance(window.get("resets_at"), int):
            continue
        utilization = number(window.get("utilization"))
        if window.get("status") == "rejected" or (utilization is not None and utilization >= 1):
            found.append(window["resets_at"])
    return max(found) if found else None


def window_percent(conn, name: str, now: int | None = None) -> int | None:
    """The used percent of one window ("five_hour" or "seven_day"), or None
    when it is unknown or has reset since it was seen. A window seen without
    a reset time is trusted for STALE_SEC, as in `used_percent`: a pause that
    rests on it would otherwise never end, since a paused queue starts no run
    that could report a newer figure."""
    now = db.now() if now is None else now
    raw = db.get_meta(conn, META_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    window = (data.get("windows") or {}).get(name) if isinstance(data, dict) else None
    if not isinstance(window, dict) or number(window.get("utilization")) is None:
        return None
    resets, seen = window.get("resets_at"), data.get("seen_at")
    if isinstance(resets, int):
        if resets <= now:
            return None
    elif not isinstance(seen, int) or now - seen >= STALE_SEC:
        return None
    return round(window["utilization"] * 100)


def forecast(conn, name: str = "five_hour", now: int | None = None, window_sec: int = 5 * 3600) -> int | None:
    """When the window would be used up at the pace seen so far in it: an epoch
    second, or None when it cannot be told (unknown, nearly empty, or it resets
    first)."""
    now = db.now() if now is None else now
    raw = db.get_meta(conn, META_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    window = (data.get("windows") or {}).get(name) if isinstance(data, dict) else None
    if not isinstance(window, dict) or not isinstance(window.get("resets_at"), int):
        return None
    used = number(window.get("utilization"))
    resets = window["resets_at"]
    started = resets - window_sec
    elapsed = now - started
    if used is None or used < 0.05 or elapsed <= 0 or resets <= now:
        return None
    if used >= 1:
        return now
    out = started + int(elapsed / used)
    return out if out < resets else None


# A window seen without a reset time is trusted for this long.
STALE_SEC = 3600


def used_percent(conn, now: int | None = None) -> int | None:
    """The most used of the subscription's windows, in percent, ignoring a
    window that has reset since it was seen (its number is old). None when no
    usage is known."""
    now = db.now() if now is None else now
    usage = load(conn)
    if usage is None:
        return None
    seen = usage["seen_at"]
    current = [
        part["percent"] for part in usage["parts"]
        if (part["resets_at"] > now if part["resets_at"] is not None else seen is not None and now - seen < STALE_SEC)
    ]
    return max(current) if current else None
