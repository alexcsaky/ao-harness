"""Wake scheduling: heartbeat, working hours, mention wakes, sleep_until, caps.

`next_wake_time` is a pure function so the rules can be tested exhaustively
with a fake clock. The async loop around it waits in short chunks against
the wall clock, so a laptop sleep shows up as a logged `schedule_gap`
instead of silently shifting the schedule.

Rules enforced here (not in prompts):
- sleep_until can only defer a heartbeat wake, never bring it forward.
- Mention wakes override sleep_until but respect a cooldown since the last wake start.
- No wake outside working hours (unless the run was started with ignore_hours).
- At most max_wakes_per_day wakes per business day.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from ao.clock import Clock, iso
from ao.config import WEEKDAYS, Schedule

MIN_GAP_AFTER_WAKE = timedelta(seconds=60)
WAIT_CHUNK_SECONDS = 30.0
MAX_SLEEP_UNTIL = timedelta(days=7)


@dataclass
class AgentScheduleState:
    last_start: datetime | None = None
    last_end: datetime | None = None
    sleep_until: datetime | None = None
    pending_mention: bool = False
    wakes_by_date: dict[date, int] = field(default_factory=dict)


@dataclass(frozen=True)
class WakeDecision:
    at: datetime
    reason: str  # 'first' | 'heartbeat' | 'mention'


def _in_window(local: datetime, sched: Schedule) -> bool:
    wh = sched.working_hours
    return WEEKDAYS[local.weekday()] in wh.days and wh.start <= local.time() < wh.end


def _next_window_start(local: datetime, sched: Schedule) -> datetime:
    """Earliest time >= local that is inside the working-hours window."""
    wh = sched.working_hours
    if _in_window(local, sched):
        return local
    tz = local.tzinfo
    day = local.date()
    for offset in range(0, 8):
        d = day + timedelta(days=offset)
        if WEEKDAYS[d.weekday()] not in wh.days:
            continue
        start = datetime.combine(d, wh.start, tzinfo=tz)
        if start >= local:  # later today (before hours) or a later working day
            return start
    raise ValueError("no working window within a week")


def _apply_constraints(candidate: datetime, sched: Schedule, tz: str, state: AgentScheduleState,
                       ignore_hours: bool) -> datetime:
    """Move a candidate time forward until it satisfies working hours and the daily cap."""
    zone = ZoneInfo(tz)
    local = candidate.astimezone(zone)
    for _ in range(30):
        if not ignore_hours:
            local = _next_window_start(local, sched)
        if state.wakes_by_date.get(local.date(), 0) < sched.max_wakes_per_day:
            return local.astimezone(timezone.utc)
        # Daily cap reached: move to the start of the next day.
        local = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    raise ValueError("could not find a permissible wake time")


def next_wake_time(sched: Schedule, tz: str, state: AgentScheduleState, now: datetime,
                   *, ignore_hours: bool = False) -> WakeDecision:
    if state.last_start is None:
        candidate, reason = now, "first"
    else:
        hb = state.last_start + timedelta(minutes=sched.heartbeat_minutes)
        after_last = (state.last_end or state.last_start) + MIN_GAP_AFTER_WAKE
        candidate, reason = max(hb, after_last, now), "heartbeat"
        if state.sleep_until is not None:
            candidate = max(candidate, state.sleep_until)  # defer only
        if sched.mention_wake and state.pending_mention:
            cooldown = state.last_start + timedelta(minutes=sched.mention_cooldown_minutes)
            mention_at = max(now, cooldown, after_last)
            if mention_at < candidate:
                candidate, reason = mention_at, "mention"
    return WakeDecision(_apply_constraints(candidate, sched, tz, state, ignore_hours), reason)


def clamp_sleep_until(requested: datetime, now: datetime) -> datetime:
    return min(max(requested, now), now + MAX_SLEEP_UNTIL)


# ---------------------------------------------------------------------------
# Async loop

WakeFn = Callable[[str, str], Awaitable[None]]  # (agent_id, reason) -> runs one wake
EventFn = Callable[..., object]  # store.append-compatible


class AgentScheduler:
    """Drives wakes for one agent until the deadline or until told to stop."""

    def __init__(self, agent_id: str, sched: Schedule, tz: str, clock: Clock, wake: WakeFn,
                 log: EventFn, *, ignore_hours: bool = False):
        self.agent_id, self.sched, self.tz, self.clock = agent_id, sched, tz, clock
        self.wake, self.log, self.ignore_hours = wake, log, ignore_hours
        self.state = AgentScheduleState()
        self._mention = asyncio.Event()
        self.stopped_reason: str | None = None
        self.next_decision: WakeDecision | None = None
        self.is_blocked: Callable[[], bool] | None = None  # circuit breakers (M2)
        self.in_wake = False  # a wake is running now (the run must not end early under it)
        self.wakes_this_run = 0

    def notify_mention(self) -> None:
        self.state.pending_mention = True
        self._mention.set()

    def set_sleep_until(self, when: datetime) -> datetime:
        clamped = clamp_sleep_until(when, self.clock.now())
        self.state.sleep_until = clamped
        return clamped

    def stop(self, reason: str) -> None:
        if self.stopped_reason is None:
            self.stopped_reason = reason
        self._mention.set()

    async def _wait_until(self, target: datetime) -> bool:
        """Wait until target on the wall clock, in short chunks.

        Returns True if interrupted by a mention or stop.
        """
        while True:
            if self.stopped_reason or (self._mention.is_set() and self.state.pending_mention):
                return True
            remaining = (target - self.clock.now()).total_seconds()
            if remaining <= 0:
                return False
            await self.clock.wait_event(self._mention, min(WAIT_CHUNK_SECONDS, remaining))

    async def run(self, deadline: datetime) -> None:
        while not self.stopped_reason:
            if self.is_blocked is not None and self.is_blocked():
                # Paused or frozen: no wakes until Alex resumes (resume calls notify_mention).
                self.next_decision = None
                interrupted = await self._wait_until(deadline)
                if self.stopped_reason or not interrupted:
                    break
                self._mention.clear()
                continue
            now = self.clock.now()
            decision = next_wake_time(self.sched, self.tz, self.state, now, ignore_hours=self.ignore_hours)
            self.next_decision = decision
            if decision.at >= deadline:
                # No heartbeat before the run ends, but a mention can still wake the agent.
                self.log("wake_scheduled", {"at": iso(decision.at), "reason": decision.reason,
                                            "note": "after run deadline; only a mention can wake the agent"},
                         agent_id=self.agent_id)
                interrupted = await self._wait_until(deadline)
                if self.stopped_reason or not interrupted:
                    break
                self._mention.clear()
                continue
            self.log("wake_scheduled", {"at": iso(decision.at), "reason": decision.reason},
                     agent_id=self.agent_id)
            interrupted = await self._wait_until(decision.at)
            if self.stopped_reason:
                break
            if interrupted:
                self._mention.clear()
                continue  # recompute: a mention may allow an earlier wake
            if self.is_blocked is not None and self.is_blocked():
                continue  # paused while waiting: no wake
            actual = self.clock.now()
            late = actual - decision.at
            if late > timedelta(minutes=2 * self.sched.heartbeat_minutes):
                self.log("schedule_gap", {"planned": iso(decision.at), "actual": iso(actual),
                                          "late_seconds": round(late.total_seconds(), 1),
                                          "likely_cause": "host asleep or process stalled"},
                         agent_id=self.agent_id)
            reason = decision.reason
            self.state.last_start = actual
            self.state.pending_mention = False
            self._mention.clear()
            self.state.sleep_until = None
            day = actual.astimezone(ZoneInfo(self.tz)).date()
            self.state.wakes_by_date[day] = self.state.wakes_by_date.get(day, 0) + 1
            self.in_wake = True
            self.wakes_this_run += 1
            try:
                await self.wake(self.agent_id, reason)
            finally:
                self.in_wake = False
            self.state.last_end = self.clock.now()
        if self.stopped_reason is None:
            self.stopped_reason = "deadline"
