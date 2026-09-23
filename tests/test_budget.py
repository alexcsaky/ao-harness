from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from ao.budget import (BudgetExceeded, BudgetGuard, cost_of_anthropic_usage, model_rates,
                       worst_case_model_cost)
from ao.clock import FakeClock

PRICES = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/prices/2026-09-23.yaml").read_text())
OPUS = model_rates(PRICES, "anthropic", "claude-opus-5-5")
T0 = datetime(2026, 9, 23, 17, 0, tzinfo=timezone.utc)


class Log:
    def __init__(self):
        self.events = []

    def __call__(self, type, payload, **kw):
        self.events.append((type, payload))

    def types(self):
        return [t for t, _ in self.events]


def guard(log, clock=None, run_cap=5.0, daily=30.0, agent_cap=30.0):
    return BudgetGuard(run_cap=run_cap, daily_cap=daily, agent_daily_caps={"livia": agent_cap},
                       warn_fraction=0.8, price_table=PRICES, tz="America/Los_Angeles",
                       clock=clock or FakeClock(T0), log=log)


def test_cost_matches_hand_calculation():
    usage = {"input_tokens": 1000, "output_tokens": 2000, "cache_read_input_tokens": 50_000,
             "cache_creation_input_tokens": 10_000,
             "cache_creation": {"ephemeral_5m_input_tokens": 4_000, "ephemeral_1h_input_tokens": 6_000}}
    c = cost_of_anthropic_usage(OPUS, usage)
    # 1000*4 + 4000*5 + 6000*8 + 50000*0.20 + 2000*20 = 4000+20000+48000+10000+40000 = 122000 / 1e6
    assert c["usd"] == pytest.approx(0.122)
    assert c["tokens"]["cache_write_1h"] == 6000
    assert "assumption" not in c


def test_missing_cache_breakdown_is_flagged():
    c = cost_of_anthropic_usage(OPUS, {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1000})
    assert c["usd"] == pytest.approx(0.005) and "assumption" in c


def test_worst_case_is_pessimistic():
    w = worst_case_model_cost(OPUS, request_chars=30_000, max_tokens=32_000)
    assert w["usd"] == pytest.approx(10_001 * 8 / 1e6 + 32_000 * 20 / 1e6)


def test_reserve_then_settle_updates_totals_and_logs():
    log = Log()
    g = guard(log)
    r = g.reserve(agent_id="livia", wake_id="w1", kind="model:x", usd=1.0)
    g.settle(r, 0.25, ref_event_id="E1")
    assert g.spent.run == pytest.approx(0.25)
    assert log.types() == ["budget_reservation", "budget_settle"]
    assert log.events[1][1]["totals"]["run_spent_usd"] == pytest.approx(0.25)


def test_call_refused_when_reservation_would_exceed_cap():
    log = Log()
    g = guard(log, run_cap=5.0)
    r = g.reserve(agent_id="livia", wake_id="w1", kind="model:x", usd=1.0)
    g.settle(r, 4.5)
    with pytest.raises(BudgetExceeded) as e:
        g.reserve(agent_id="livia", wake_id="w1", kind="model:x", usd=0.6)
    assert e.value.scope == "run"
    assert log.types()[-1] == "budget_block"
    assert g.exhausted_for("livia", 0.6)
    assert not g.exhausted_for("livia", 0.4)


def test_outstanding_reservations_count_against_cap():
    g = guard(Log(), run_cap=1.0)
    g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.7)
    with pytest.raises(BudgetExceeded):
        g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.4)


def test_agent_daily_cap_and_day_rollover():
    clock = FakeClock(T0)
    g = guard(Log(), clock=clock, run_cap=100, daily=100, agent_cap=1.0)
    g.settle(g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.9), 0.9)
    with pytest.raises(BudgetExceeded) as e:
        g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.2)
    assert e.value.scope == "agent_day:livia"
    clock.advance(24 * 3600)  # next business day
    g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.2)


def test_warning_once_at_80_percent():
    log = Log()
    g = guard(log, run_cap=1.0)
    g.settle(g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.5), 0.5)
    assert "budget_warning" not in log.types()
    g.settle(g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.35), 0.35)
    g.settle(g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.01), 0.01)
    warns = [p for t, p in log.events if t == "budget_warning"]
    assert [w["scope"] for w in warns] == ["run"]


def test_release_frees_reservation():
    g = guard(Log(), run_cap=1.0)
    r = g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.9)
    g.release(r, "connection error before send")
    g.reserve(agent_id="livia", wake_id="w", kind="k", usd=0.9)
