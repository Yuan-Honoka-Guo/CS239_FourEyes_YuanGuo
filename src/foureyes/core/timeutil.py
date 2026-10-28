"""Timestamp helpers. Nothing in this module reads the wall clock (design doc 3.6 item 4)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)


def parse_ts(value: str | datetime) -> datetime:
    """Parse an ISO timestamp; naive values are interpreted as US Eastern time."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(ET).isoformat()


def at(day: date, hhmm: str) -> datetime:
    hh, mm = (int(x) for x in hhmm.split(":"))
    return datetime.combine(day, time(hh, mm), tzinfo=ET)


def hhmm(dt: datetime) -> str:
    return dt.astimezone(ET).strftime("%H:%M")


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)
