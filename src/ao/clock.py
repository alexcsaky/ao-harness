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


class SimClock:
    """Discrete-event simulated time for several concurrent agents (tests).

    Sleepers register a wake-up time. A ticker lets every runnable task run
    (by yielding repeatedly), then jumps time to the earliest wake-up. Time
    never runs faster for one agent than for another.
    """

    YIELDS_PER_TICK = 200

    def __init__(self, start: datetime):
        if start.tzinfo is None:
            raise ValueError("SimClock start must be timezone-aware")
        self._now = start.astimezone(timezone.utc)
        self._timers: list[tuple[datetime, int, asyncio.Future]] = []
        self._n = 0
        self._ticker: asyncio.Task | None = None

    def now(self) -> datetime:
        return self._now

    def _timer(self, seconds: float) -> asyncio.Future:
        import heapq

        fut = asyncio.get_running_loop().create_future()
        self._n += 1
        heapq.heappush(self._timers, (self._now + timedelta(seconds=max(0.0, seconds)), self._n, fut))
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.get_running_loop().create_task(self._tick())
        return fut

    async def _tick(self) -> None:
        import heapq

        while self._timers:
            for _ in range(self.YIELDS_PER_TICK):
                await asyncio.sleep(0)
            # Drop timers whose waiters have gone (e.g. an event won the race).
            while self._timers and self._timers[0][2].done():
                heapq.heappop(self._timers)
            if not self._timers:
                break
            when, _, fut = heapq.heappop(self._timers)
            if when > self._now:
                self._now = when
            fut.set_result(None)

    async def sleep(self, seconds: float) -> None:
        await self._timer(seconds)

    async def wait_event(self, event: asyncio.Event, timeout: float) -> bool:
        if event.is_set():
            return True
        timer = self._timer(timeout)
        waiter = asyncio.ensure_future(event.wait())
        await asyncio.wait({timer, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not timer.done():
            timer.cancel()
        if not waiter.done():
            waiter.cancel()
        return event.is_set()

    def close(self) -> None:
        if self._ticker and not self._ticker.done():
            self._ticker.cancel()


def to_business(ts: datetime, tz: str) -> datetime:
    return ts.astimezone(ZoneInfo(tz))


def iso(ts: datetime) -> str:
    return ts.isoformat(timespec="milliseconds")
