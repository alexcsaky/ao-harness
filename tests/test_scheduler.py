import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ao.clock import FakeClock
from ao.config import Schedule
from ao.scheduler import AgentScheduler, AgentScheduleState, clamp_sleep_until, next_wake_time

TZ = "America/Los_Angeles"
PT = ZoneInfo(TZ)


def pt(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=PT).astimezone(timezone.utc)


def sched(**kw):
    base = dict(heartbeat_minutes=10,
                working_hours={"start": "08:00", "end": "18:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
                mention_wake=True, mention_cooldown_minutes=5, max_wakes_per_day=60)
    base.update(kw)
    return Schedule.model_validate(base)


WED_10 = pt(2026, 9, 23, 10)  # Wednesday


def test_first_wake_is_immediate_in_hours():
    d = next_wake_time(sched(), TZ, AgentScheduleState(), WED_10)
    assert d.at == WED_10 and d.reason == "first"


def test_first_wake_before_hours_waits_for_window():
    d = next_wake_time(sched(), TZ, AgentScheduleState(), pt(2026, 9, 23, 6))
    assert d.at == pt(2026, 9, 23, 8)


def test_heartbeat():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10 + timedelta(minutes=2))
    d = next_wake_time(sched(), TZ, st, WED_10 + timedelta(minutes=2))
    assert d.at == pt(2026, 9, 23, 10, 10) and d.reason == "heartbeat"


def test_long_wake_pushes_next_after_end():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10 + timedelta(minutes=15))
    d = next_wake_time(sched(), TZ, st, WED_10 + timedelta(minutes=15))
    assert d.at == WED_10 + timedelta(minutes=16)


def test_nights_off_and_weekends_off():
    st = AgentScheduleState(last_start=pt(2026, 9, 23, 17, 55), last_end=pt(2026, 9, 23, 17, 57))
    assert next_wake_time(sched(), TZ, st, pt(2026, 9, 23, 17, 57)).at == pt(2026, 9, 24, 8)
    fri = AgentScheduleState(last_start=pt(2026, 9, 25, 17, 55), last_end=pt(2026, 9, 25, 17, 57))
    assert next_wake_time(sched(), TZ, fri, pt(2026, 9, 25, 17, 57)).at == pt(2026, 9, 28, 8)  # Monday


def test_ignore_hours_allows_night_wakes():
    st = AgentScheduleState(last_start=pt(2026, 9, 23, 17, 55), last_end=pt(2026, 9, 23, 17, 57))
    d = next_wake_time(sched(), TZ, st, pt(2026, 9, 23, 17, 57), ignore_hours=True)
    assert d.at == pt(2026, 9, 23, 18, 5)


def test_sleep_until_defers_but_cannot_accelerate():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10, sleep_until=pt(2026, 9, 23, 10, 45))
    assert next_wake_time(sched(), TZ, st, WED_10).at == pt(2026, 9, 23, 10, 45)
    st.sleep_until = pt(2026, 9, 23, 10, 3)
    assert next_wake_time(sched(), TZ, st, WED_10).at == pt(2026, 9, 23, 10, 10)


def test_mention_wakes_after_cooldown_and_overrides_sleep():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10 + timedelta(minutes=1),
                            sleep_until=pt(2026, 9, 23, 12), pending_mention=True)
    d = next_wake_time(sched(), TZ, st, WED_10 + timedelta(minutes=2))
    assert d.at == pt(2026, 9, 23, 10, 5) and d.reason == "mention"


def test_mention_ignored_when_disabled():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10, pending_mention=True)
    d = next_wake_time(sched(mention_wake=False), TZ, st, WED_10)
    assert d.reason == "heartbeat"


def test_daily_cap_moves_to_next_day():
    st = AgentScheduleState(last_start=WED_10, last_end=WED_10,
                            wakes_by_date={datetime(2026, 9, 23).date(): 3})
    d = next_wake_time(sched(max_wakes_per_day=3), TZ, st, WED_10)
    assert d.at == pt(2026, 9, 24, 8)


def test_clamp_sleep_until():
    assert clamp_sleep_until(WED_10 - timedelta(hours=1), WED_10) == WED_10
    assert clamp_sleep_until(WED_10 + timedelta(days=30), WED_10) == WED_10 + timedelta(days=7)


# -- async loop ---------------------------------------------------------------


class Log:
    def __init__(self):
        self.events = []

    def __call__(self, type, payload, **kw):
        self.events.append((type, payload, kw))

    def of(self, t):
        return [p for (ty, p, _) in self.events if ty == t]


async def test_one_hour_run_gives_six_heartbeat_wakes():
    clock, log, wakes = FakeClock(WED_10), Log(), []

    async def wake(agent_id, reason):
        wakes.append((clock.now(), reason))
        await clock.sleep(120)  # each wake takes 2 minutes

    s = AgentScheduler("livia", sched(), TZ, clock, wake, log)
    await s.run(deadline=WED_10 + timedelta(hours=1))
    assert [w[0] for w in wakes] == [WED_10 + timedelta(minutes=10 * i) for i in range(6)]
    assert [w[1] for w in wakes] == ["first"] + ["heartbeat"] * 5
    assert s.stopped_reason == "deadline"
    assert not log.of("schedule_gap")


async def test_host_sleep_is_logged_as_gap():
    class JumpyClock(FakeClock):
        jumped = False

        async def wait_event(self, event, timeout):
            if not self.jumped and self.now() > WED_10:
                self.jumped = True
                self.advance(45 * 60)  # laptop asleep for 45 minutes
            return await super().wait_event(event, timeout)

    clock, log = JumpyClock(WED_10), Log()

    async def wake(agent_id, reason):
        await clock.sleep(60)

    await AgentScheduler("livia", sched(), TZ, clock, wake, log).run(WED_10 + timedelta(hours=2))
    gaps = log.of("schedule_gap")
    assert len(gaps) == 1 and gaps[0]["late_seconds"] > 20 * 60


async def test_mention_interrupts_wait():
    clock, log, wakes = FakeClock(WED_10), Log(), []
    s = None

    async def wake(agent_id, reason):
        wakes.append((clock.now(), reason))
        await clock.sleep(60)
        if len(wakes) == 1:
            s.notify_mention()  # e.g. someone mentions the agent right after its first wake

    s = AgentScheduler("livia", sched(), TZ, clock, wake, log)
    await s.run(deadline=WED_10 + timedelta(minutes=12))
    assert wakes[1] == (WED_10 + timedelta(minutes=5), "mention")


async def test_stop_ends_loop():
    clock, log = FakeClock(WED_10), Log()
    s = None

    async def wake(agent_id, reason):
        s.stop("budget_exhausted")

    s = AgentScheduler("livia", sched(), TZ, clock, wake, log)
    await asyncio.wait_for(s.run(deadline=WED_10 + timedelta(hours=8)), timeout=5)
    assert s.stopped_reason == "budget_exhausted"


async def test_sleep_until_during_wake_defers_next():
    clock, log, wakes = FakeClock(WED_10), Log(), []
    s = None

    async def wake(agent_id, reason):
        wakes.append(clock.now())
        if len(wakes) == 1:
            s.set_sleep_until(WED_10 + timedelta(minutes=40))

    s = AgentScheduler("livia", sched(), TZ, clock, wake, log)
    await s.run(deadline=WED_10 + timedelta(minutes=45))
    assert wakes == [WED_10, WED_10 + timedelta(minutes=40)]


async def test_mention_wakes_agent_whose_next_heartbeat_is_after_the_deadline():
    # Regression: the loop used to exit when no heartbeat fell before the deadline,
    # so a mention could never wake an agent on a long (e.g. daily) heartbeat.
    clock, log, wakes = FakeClock(WED_10), Log(), []
    s = None

    async def wake(agent_id, reason):
        wakes.append((clock.now(), reason))

    s = AgentScheduler("cato", sched(heartbeat_minutes=1440), TZ, clock, wake, log)

    async def mention_later():
        for _ in range(100_000):  # bounded, so a scheduler that already exited fails fast
            if clock.now() >= WED_10 + timedelta(minutes=20):
                break
            await asyncio.sleep(0)
        s.notify_mention()

    await asyncio.gather(s.run(deadline=WED_10 + timedelta(hours=1)), mention_later())
    assert [r for _, r in wakes] == ["first", "mention"]
    assert WED_10 + timedelta(minutes=20) <= wakes[1][0] < WED_10 + timedelta(hours=1)
