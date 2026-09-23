"""Clock abstraction. Production uses the real clock; tests use a fake one.

Every timestamp in the harness comes from a Clock, so tests can simulate a
day of wakes in milliseconds and the scheduler never reads the system time
directly.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware UTC."""
        ...

    async def sleep(self, seconds: float) -> None: ...

    async def wait_event(self, event: asyncio.Event, timeout: float) -> bool:
        """Wait for event or timeout. Returns True if the event was set."""
        ...


class RealClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def wait_event(self, event: asyncio.Event, timeout: float) -> bool:
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.0, timeout))
            return True
        except asyncio.TimeoutError:
            return event.is_set()


class FakeClock:
    """Simulated time. sleep() advances time instantly."""

    def __init__(self, start: datetime):
        if start.tzinfo is None:
            raise ValueError("FakeClock start must be timezone-aware")
        self._now = start.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    def set(self, when: datetime) -> None:
        self._now = when.astimezone(timezone.utc)

    async def sleep(self, seconds: float) -> None:
        self.advance(max(0.0, seconds))
        await asyncio.sleep(0)

    async def wait_event(self, event: asyncio.Event, timeout: float) -> bool:
        await asyncio.sleep(0)  # let other tasks run and possibly set the event
        if event.is_set():
            return True
        self.advance(max(0.0, timeout))
        await asyncio.sleep(0)
        return event.is_set()


def to_business(ts: datetime, tz: str) -> datetime:
    return ts.astimezone(ZoneInfo(tz))


def iso(ts: datetime) -> str:
    return ts.isoformat(timespec="milliseconds")
