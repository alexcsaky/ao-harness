"""Budget: own price table, reserve-before-call, caps, warnings, hard stop.

Every paid call (model or tool) goes through reserve() first. If the
worst-case cost of the call would take spend past any cap (run, org day,
agent day), no call is made and a `budget_block` event is written. After
the call, settle() records the actual cost computed from reported usage.

Caps are checked against spent + outstanding reservations, so concurrent
agents cannot jointly overshoot.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ulid import ULID

from ao.clock import Clock

PER_M = 1_000_000
# Values of usage.inference_geo / service_tier / speed that mean standard pricing.
STANDARD_BILLING_VALUES = {None, "", "global", "not_available", "standard"}

# Worst-case input tokens per character of serialized request. Real ratio for
# English JSON is ~0.25-0.33 tokens/char; 1/3 is deliberately pessimistic.
TOKENS_PER_CHAR_UPPER = 1 / 3


class BudgetExceeded(Exception):
    def __init__(self, scope: str, cap: float, would_be: float):
        super().__init__(f"{scope} cap ${cap:.2f} would be exceeded (would reach ${would_be:.4f})")
        self.scope, self.cap, self.would_be = scope, cap, would_be


@dataclass(frozen=True)
class Reservation:
    id: str
    agent_id: str | None
    wake_id: str | None
    day: str
    kind: str  # e.g. "model:anthropic/claude-opus-5-5", "tool:exa/search"
    usd: float


def model_rates(price_table: dict, provider: str, model_id: str) -> dict[str, float]:
    key = f"{provider}/{model_id}"
    try:
        return price_table["models"][key]
    except KeyError:
        raise KeyError(f"no price for {key} in price table {price_table.get('version')}") from None


def cost_of_anthropic_usage(rates: dict[str, float], usage: dict[str, Any]) -> dict[str, Any]:
    """Cost of one Messages API response from its `usage` block.

    input_tokens excludes cache reads and writes (they are reported separately).
    Cache writes are split by TTL when the API provides `cache_creation`.
    """
    inp = usage.get("input_tokens") or 0
    out = usage.get("output_tokens") or 0
    read = usage.get("cache_read_input_tokens") or 0
    created = usage.get("cache_creation_input_tokens") or 0
    breakdown = usage.get("cache_creation") or {}
    w5 = breakdown.get("ephemeral_5m_input_tokens")
    w1h = breakdown.get("ephemeral_1h_input_tokens")
    assumed = None
    if w5 is None and w1h is None:
        w5, w1h, assumed = created, 0, "cache_creation breakdown missing; priced all writes at 5m rate"
    w5, w1h = w5 or 0, w1h or 0
    parts = {
        "input": inp * rates["input"] / PER_M,
        "cache_write_5m": w5 * rates["cache_write_5m"] / PER_M,
        "cache_write_1h": w1h * rates["cache_write_1h"] / PER_M,
        "cache_read": read * rates["cache_read"] / PER_M,
        "output": out * rates["output"] / PER_M,
    }
    # Billing modifiers. US-only inference is 1.1x on every category (pricing page, 2026-09-23).
    multiplier, nonstandard = 1.0, []
    for fld in ("inference_geo", "service_tier", "speed"):
        val = usage.get(fld)
        if val in STANDARD_BILLING_VALUES:
            continue
        if fld == "inference_geo" and val == "us":
            multiplier *= 1.1
        nonstandard.append({"field": fld, "value": val, "priced": fld == "inference_geo" and val == "us"})
    parts = {k: v * multiplier for k, v in parts.items()}
    result = {
        "usd": round(sum(parts.values()), 8),
        "parts": {k: round(v, 8) for k, v in parts.items()},
        "tokens": {"input": inp, "cache_write_5m": w5, "cache_write_1h": w1h, "cache_read": read, "output": out},
    }
    if assumed:
        result["assumption"] = assumed
    if nonstandard:
        result["nonstandard_billing"] = nonstandard
    return result


def cost_of_openai_usage(rates: dict[str, float], usage: dict[str, Any]) -> dict[str, Any]:
    """Cost of one Responses API call.

    Assumes input_tokens is the total prompt size and includes cached_tokens and
    cache_write_tokens (OpenAI's documented convention for cached_tokens; the
    split for cache writes is recorded as an assumption until checked against
    the OpenAI usage dashboard). output_tokens includes reasoning tokens.
    """
    inp_total = usage.get("input_tokens") or 0
    det = usage.get("input_tokens_details") or {}
    read = det.get("cached_tokens") or 0
    write = det.get("cache_write_tokens") or 0
    out = usage.get("output_tokens") or 0
    uncached = max(0, inp_total - read - write)
    in_mult, out_mult = 1.0, 1.0
    threshold = rates.get("long_context_threshold")
    if threshold and inp_total > threshold:  # the whole request is repriced above the threshold
        in_mult, out_mult = rates["long_context_input_multiplier"], rates["long_context_output_multiplier"]
    parts = {
        "input": uncached * rates["input"] * in_mult / PER_M,
        "cache_write": write * rates["cache_write"] * in_mult / PER_M,
        "cache_read": read * rates["cache_read"] * in_mult / PER_M,
        "output": out * rates["output"] * out_mult / PER_M,
    }
    result: dict[str, Any] = {
        "usd": round(sum(parts.values()), 8),
        "parts": {k: round(v, 8) for k, v in parts.items()},
        # Same token keys as Anthropic calls so reports line up; OpenAI has one cache-write rate.
        "tokens": {"input": uncached, "cache_write_5m": write, "cache_write_1h": 0, "cache_read": read,
                   "output": out,
                   "reasoning": (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)},
        "assumption": "input_tokens includes cached and cache-write tokens",
    }
    if in_mult != 1.0:
        result["long_context"] = True
    return result


def worst_case_model_cost(rates: dict[str, float], request_chars: int, max_tokens: int) -> dict[str, Any]:
    est_in = int(request_chars * TOKENS_PER_CHAR_UPPER) + 1
    in_rate = max(v for k, v in rates.items() if k == "input" or k.startswith("cache_write"))
    out_rate = rates["output"]
    threshold = rates.get("long_context_threshold")
    if threshold and est_in > threshold:
        in_rate *= rates["long_context_input_multiplier"]
        out_rate *= rates["long_context_output_multiplier"]
    usd = est_in * in_rate / PER_M + max_tokens * out_rate / PER_M
    return {"usd": round(usd, 8), "est_input_tokens": est_in, "max_output_tokens": max_tokens,
            "basis": f"chars*{TOKENS_PER_CHAR_UPPER:.3f} at max input rate + max_tokens at output rate"}


@dataclass
class _Totals:
    run: float = 0.0
    day: dict[str, float] = field(default_factory=dict)
    agent_day: dict[tuple[str, str], float] = field(default_factory=dict)

    def add(self, agent_id: str | None, day: str, usd: float) -> None:
        self.run += usd
        self.day[day] = self.day.get(day, 0.0) + usd
        if agent_id is not None:
            self.agent_day[(agent_id, day)] = self.agent_day.get((agent_id, day), 0.0) + usd


class BudgetGuard:
    def __init__(self, *, run_cap: float, daily_cap: float, agent_daily_caps: dict[str, float],
                 warn_fraction: float, price_table: dict, tz: str, clock: Clock,
                 log: Callable[..., Any]):
        self.run_cap, self.daily_cap, self.agent_caps = run_cap, daily_cap, agent_daily_caps
        self.warn_fraction, self.prices, self.tz, self.clock, self.log = (
            warn_fraction, price_table, tz, clock, log)
        self.spent = _Totals()
        self._reserved: dict[str, Reservation] = {}
        self._held: list[Reservation] = []
        self.held_usd = 0.0
        self._warned: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self.on_settle: Callable[[str | None, float], None] | None = None  # e.g. the spend-rate circuit breaker

    def seed(self, spend_day: dict[str, float], spend_agent_day: dict[str, dict[str, float]]) -> None:
        """Carry settled spend from the run this one continues, so daily caps hold across runs.
        The run cap stays per run."""
        with self._lock:
            for d, v in spend_day.items():
                self.spent.day[d] = self.spent.day.get(d, 0.0) + v
            for a, days in spend_agent_day.items():
                for d, v in days.items():
                    self.spent.agent_day[(a, d)] = self.spent.agent_day.get((a, d), 0.0) + v

    def day(self, when: datetime | None = None) -> str:
        return (when or self.clock.now()).astimezone(ZoneInfo(self.tz)).date().isoformat()

    def _outstanding(self, agent_id: str | None, day: str) -> tuple[float, float, float]:
        pending = [*self._reserved.values(), *self._held]
        run = sum(r.usd for r in pending)
        d = sum(r.usd for r in pending if r.day == day)
        a = sum(r.usd for r in pending if r.day == day and r.agent_id == agent_id)
        return run, d, a

    def _checks(self, agent_id: str | None, day: str, usd: float) -> list[tuple[str, float, float]]:
        o_run, o_day, o_agent = self._outstanding(agent_id, day)
        checks = [
            ("run", self.run_cap, self.spent.run + o_run + usd),
            ("org_day", self.daily_cap, self.spent.day.get(day, 0.0) + o_day + usd),
        ]
        if agent_id is not None and agent_id in self.agent_caps:
            checks.append((f"agent_day:{agent_id}", self.agent_caps[agent_id],
                           self.spent.agent_day.get((agent_id, day), 0.0) + o_agent + usd))
        return checks

    def reserve(self, *, agent_id: str | None, wake_id: str | None, kind: str, usd: float,
                basis: dict[str, Any] | None = None) -> Reservation:
        day = self.day()
        with self._lock:
            for scope, cap, would_be in self._checks(agent_id, day, usd):
                if would_be > cap:
                    self.log("budget_block", {"scope": scope, "cap_usd": cap, "would_be_usd": round(would_be, 6),
                                              "requested_usd": usd, "kind": kind, "basis": basis or {}},
                             agent_id=agent_id, wake_id=wake_id)
                    raise BudgetExceeded(scope, cap, would_be)
            res = Reservation(str(ULID.from_datetime(self.clock.now())), agent_id, wake_id, day, kind, usd)
            self._reserved[res.id] = res
        self.log("budget_reservation", {"reservation_id": res.id, "kind": kind, "usd": usd, "day": day,
                                        "basis": basis or {}}, agent_id=agent_id, wake_id=wake_id)
        return res

    def settle(self, res: Reservation, usd: float, *, detail: dict[str, Any] | None = None,
               ref_event_id: str | None = None) -> None:
        with self._lock:
            self._reserved.pop(res.id, None)
            self.spent.add(res.agent_id, res.day, usd)
            warnings = self._new_warnings(res.agent_id, res.day)
        self.log("budget_settle", {"reservation_id": res.id, "kind": res.kind, "usd": usd,
                                   "reserved_usd": res.usd, "day": res.day, "detail": detail or {},
                                   "ref_event_id": ref_event_id,
                                   "totals": self.snapshot(res.agent_id, res.day)},
                 agent_id=res.agent_id, wake_id=res.wake_id,
                 parent_ids=[ref_event_id] if ref_event_id else [])
        for scope, spent, cap in warnings:
            self.log("budget_warning", {"scope": scope, "spent_usd": round(spent, 6), "cap_usd": cap,
                                        "fraction": round(spent / cap, 4)}, agent_id=res.agent_id)
        if self.on_settle is not None:
            self.on_settle(res.agent_id, usd)

    def hold(self, res: Reservation, reason: str) -> None:
        """Keep a reservation counted against caps for a call that may have been billed
        but returned no usage (e.g. a timeout). Not added to computed spend."""
        with self._lock:
            self._reserved.pop(res.id, None)
            self.held_usd += res.usd
            self._held.append(res)
        self.log("budget_hold", {"reservation_id": res.id, "kind": res.kind, "held_usd": res.usd, "reason": reason,
                                 "note": "possibly billed by the provider; counted against caps, not in computed spend"},
                 agent_id=res.agent_id, wake_id=res.wake_id)

    def release(self, res: Reservation, reason: str) -> None:
        """Drop a reservation for a call that never happened (e.g. network error before sending)."""
        with self._lock:
            self._reserved.pop(res.id, None)
        self.log("budget_release", {"reservation_id": res.id, "reason": reason},
                 agent_id=res.agent_id, wake_id=res.wake_id)

    def _new_warnings(self, agent_id: str | None, day: str) -> list[tuple[str, float, float]]:
        out = []
        candidates = [("run", self.spent.run, self.run_cap),
                      (f"org_day:{day}", self.spent.day.get(day, 0.0), self.daily_cap)]
        if agent_id is not None and agent_id in self.agent_caps:
            candidates.append((f"agent_day:{agent_id}:{day}", self.spent.agent_day.get((agent_id, day), 0.0),
                               self.agent_caps[agent_id]))
        for scope, spent, cap in candidates:
            if spent >= self.warn_fraction * cap and (scope, "warn") not in self._warned:
                self._warned.add((scope, "warn"))
                out.append((scope, spent, cap))
        return out

    def snapshot(self, agent_id: str | None = None, day: str | None = None) -> dict[str, Any]:
        day = day or self.day()
        snap = {"run_spent_usd": round(self.spent.run, 6), "run_cap_usd": self.run_cap,
                "day": day, "day_spent_usd": round(self.spent.day.get(day, 0.0), 6), "day_cap_usd": self.daily_cap}
        if agent_id is not None:
            snap["agent_day_spent_usd"] = round(self.spent.agent_day.get((agent_id, day), 0.0), 6)
            snap["agent_day_cap_usd"] = self.agent_caps.get(agent_id)
        return snap

    def exhausted_for(self, agent_id: str | None, min_usd: float) -> bool:
        """True if even a call costing min_usd would be refused."""
        with self._lock:
            return any(w > cap for _, cap, w in self._checks(agent_id, self.day(), min_usd))
