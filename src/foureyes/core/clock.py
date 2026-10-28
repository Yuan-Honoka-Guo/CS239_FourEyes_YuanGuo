"""The simulation clock: the only time source for agents and tools (design doc 9.1, 3.6 item 4)."""
from __future__ import annotations

from datetime import datetime, timedelta

from .timeutil import iso, parse_ts


class SimClock:
    def __init__(self, start: datetime | str):
        self._now = parse_ts(start)

    def now(self) -> datetime:
        return self._now

    def iso(self) -> str:
        return iso(self._now)

    def advance_to(self, ts: datetime) -> None:
        ts = parse_ts(ts)
        if ts < self._now:
            raise ValueError(f"simulation clock cannot move backwards: {ts} < {self._now}")
        self._now = ts

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)
