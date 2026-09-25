"""Cost report for a run, from the event log only.

Shows the harness's computed spend per call, per wake, per agent, per day,
and the time window to look up in the provider console. With a console
figure it reports the percentage difference against the 5% acceptance bar.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ao.store.eventstore import EventReader


@dataclass
class CostReport:
    rows: list[dict] = field(default_factory=list)
    model_usd: float = 0.0
    tool_usd: dict[str, float] = field(default_factory=dict)
    by_agent: dict[str, float] = field(default_factory=dict)
    by_wake: dict[str, float] = field(default_factory=dict)
    by_day: dict[str, float] = field(default_factory=dict)
    window: tuple[str, str] | None = None
    cache_warnings: list[str] = field(default_factory=list)  # misses the harness should not have caused
    cache_expected: list[str] = field(default_factory=list)  # misses with a known, expected cause
    failed_calls: int = 0
    possibly_billed: int = 0
    held_usd: float = 0.0
    pricing_incidents: list[dict] = field(default_factory=list)

    def text(self, console_usd: float | None = None) -> str:
        out = ["seq    wake   step  in      cw5m    cw1h    cread   out     usd       request_id"]
        for r in self.rows:
            t = r["tokens"]
            out.append(f"{r['seq']:<6} {r['wake'][-6:]} {r['step']:>4}  {t['input']:<7} {t['cache_write_5m']:<7} "
                       f"{t['cache_write_1h']:<7} {t['cache_read']:<7} {t['output']:<7} {r['usd']:<9.5f} {r['request_id']}")
        out += ["", f"model calls:        {len(self.rows)}  (failed attempts logged: {self.failed_calls})",
                f"model total (USD):  {self.model_usd:.5f}"]
        for k, v in sorted(self.tool_usd.items()):
            out.append(f"tool {k:<14} {v:.5f}")
        out.append(f"by agent:           {', '.join(f'{k}={v:.4f}' for k, v in sorted(self.by_agent.items()))}")
        out.append(f"by business day:    {', '.join(f'{k}={v:.4f}' for k, v in sorted(self.by_day.items()))}")
        out.append(f"wakes:              {len(self.by_wake)}")
        if self.window:
            out.append(f"model call window:  {self.window[0]}  to  {self.window[1]}  (UTC)")
        if self.possibly_billed:
            out.append(f"possibly billed, unpriced: {self.possibly_billed} failed call(s) with no response "
                       f"(${self.held_usd:.4f} held against caps); the console may show more than the total above")
        out += [f"PRICING WARNING:    non-standard billing field {p['field']}={p['value']!r} on seq {p['seq']}"
                for p in self.pricing_incidents]
        out += [f"cache miss:         {w}" for w in self.cache_expected]
        out += [f"cache warning:      {w}" for w in self.cache_warnings]
        if console_usd is not None:
            diff = abs(self.model_usd - console_usd) / console_usd * 100 if console_usd else float("inf")
            out += ["", f"provider console:   {console_usd:.5f}",
                    f"difference:         {diff:.2f}%  -> {'PASS' if diff <= 5 else 'FAIL'} (bar: 5%)"]
        return "\n".join(out)


def cost_by_utc_day(runs_dir: str | Path) -> dict[str, dict[str, float]]:
    """Model spend per UTC day across every run folder, per provider/model.

    For reconciling with a provider console that reports a dedicated
    workspace's spend by day: every call billed to it should be in some run.
    """
    totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for d in sorted(Path(runs_dir).glob("*")):
        if not (d / "events.db").exists():
            continue
        r = EventReader(d)
        try:
            for e in r.events(types=["model_call"]):
                day = e.wall_ts[:10]  # wall_ts is UTC
                totals[day][f"{e.payload['provider']}/{e.payload['model']}"] += e.payload["cost"]["usd"]
        finally:
            r.close()
    return {day: dict(v) for day, v in sorted(totals.items())}


CONVERSATION_TTL = timedelta(minutes=5)  # the automatic breakpoint on the last block (providers.py)
TTLS = {"5m": timedelta(minutes=5), "1h": timedelta(hours=1)}


@dataclass
class _LastCall:
    wake_id: str
    at: datetime
    cached: int  # prompt tokens this call read from or wrote to the cache: the next call's cacheable prefix


def _minutes(d: timedelta) -> str:
    return f"{d.total_seconds() / 60:.1f} min"


def classify_cache(seq: int, agent: str, wake_id: str, at: datetime, provider: str, tokens: dict,
                   prev: _LastCall | None, system_ttl: str) -> tuple[str, str] | None:
    """Why a call read less from the cache than expected: ("expected" | "warning", reason), or None if fine.

    Anthropic prefix order is tools, system, messages. The system block carries a breakpoint with the
    condition's TTL (5m for subagents) and the last block an automatic 5-minute one, so within a wake a call
    should read everything the previous call cached, and a new wake's first call should read at least the
    system prefix while it is younger than its TTL (every read refreshes it). OpenAI caching is automatic
    and best effort, so a miss there is never a harness signal.
    """
    read = tokens.get("cache_read", 0) or 0
    if prev is None:
        return ("expected", f"seq {seq}: first call of {agent} in this run: nothing cached yet") if read == 0 else None
    gap = at - prev.at
    if provider != "anthropic":
        return (("expected", f"seq {seq}: {provider} caching is automatic and best effort "
                             f"({_minutes(gap)} after {agent}'s previous call)") if read == 0 else None)
    if wake_id == prev.wake_id:
        if read >= prev.cached:
            return None
        what = f"read {read} of the {prev.cached} tokens {agent}'s previous call cached"
        if gap >= CONVERSATION_TTL:
            return "expected", f"seq {seq}: {what}; {_minutes(gap)} after it: cache expired (TTL 5m)"
        return "warning", f"seq {seq}: {what}, {_minutes(gap)} after it (TTL 5m): the prefix changed?"
    if read > 0:
        return None
    ttl = TTLS[system_ttl]
    if gap >= ttl:
        return "expected", f"seq {seq}: first call after {_minutes(gap)} idle: cache expired (TTL {system_ttl})"
    return "warning", (f"seq {seq}: no cache read {_minutes(gap)} after {agent}'s previous call "
                       f"(system TTL {system_ttl}): system prompt or tools changed?")


def cost_report(run_dir: str | Path) -> CostReport:
    rep = CostReport()
    r = EventReader(run_dir)
    try:
        manifest = r.events(types=["run_manifest"])
        run_ttl = manifest[0].payload["config"]["runtime"]["system_cache_ttl"] if manifest else "5m"
        sub_wakes = {e.wake_id for e in r.events(types=["wake_started"]) if e.payload.get("subagent")}
        last: dict[str, _LastCall] = {}
        calls = r.events(types=["model_call"])
        for e in calls:
            p = e.payload
            usd = p["cost"]["usd"]
            rep.rows.append({"seq": e.seq, "wake": e.wake_id, "step": p["step"], "tokens": p["cost"]["tokens"],
                             "usd": usd, "request_id": p.get("request_id"), "wall_ts": e.wall_ts})
            rep.model_usd += usd
            rep.by_agent[e.agent_id] = rep.by_agent.get(e.agent_id, 0.0) + usd
            rep.by_wake[e.wake_id] = rep.by_wake.get(e.wake_id, 0.0) + usd
            t = p["cost"]["tokens"]
            at = datetime.fromisoformat(e.wall_ts)
            ttl = "5m" if e.wake_id in sub_wakes else run_ttl  # subagents' system prompts use 5m (context.py)
            verdict = classify_cache(e.seq, e.agent_id, e.wake_id, at, p["provider"], t, last.get(e.agent_id), ttl)
            if verdict:
                (rep.cache_warnings if verdict[0] == "warning" else rep.cache_expected).append(verdict[1])
            last[e.agent_id] = _LastCall(e.wake_id, at, sum(t.get(k, 0) or 0 for k in
                                                            ("cache_read", "cache_write_5m", "cache_write_1h")))
        for e in r.events(types=["budget_settle"]):
            p = e.payload
            rep.by_day[p["day"]] = rep.by_day.get(p["day"], 0.0) + p["usd"]
            if p["kind"].startswith("tool:"):
                k = p["kind"][5:]
                rep.tool_usd[k] = rep.tool_usd.get(k, 0.0) + p["usd"]
        failed = [e for e in r.events(types=["error"]) if e.payload.get("kind") == "model_call_failed"]
        rep.failed_calls = len(failed)
        rep.possibly_billed = sum(1 for e in failed if e.payload.get("possibly_billed"))
        rep.held_usd = sum(e.payload["held_usd"] for e in r.events(types=["budget_hold"]))
        rep.pricing_incidents = [e.payload for e in r.events(types=["incident"])
                                 if e.payload.get("kind") == "nonstandard_pricing"]
        if calls:
            rep.window = (calls[0].wall_ts, calls[-1].wall_ts)
    finally:
        r.close()
    return rep
