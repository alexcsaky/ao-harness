"""The wake loop: build context, call model, execute tools, record, repeat.

The runtime is the only writer of events for an agent. Order of work per
model step:
  1. build the request with the pure context builder
  2. check the context guard, reserve worst-case budget
  3. call the model (wire bytes captured), settle actual cost
  4. record model_call (request, wire bytes, raw response as blobs)
  5. execute each tool_use in order, recording a tool_call per call
Stop conditions: end_turn, sleep_until, step limit, refusal, max_tokens,
context guard, budget cap, model error.
"""

from __future__ import annotations

import asyncio

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

import httpx2
from ulid import ULID

from ao.budget import BudgetExceeded, BudgetGuard, model_rates, worst_case_model_cost
from ao.canonical import canonical_bytes, canonical_json, sha256_hex
from ao.clock import Clock, iso
from ao.config import LoadedCondition
from ao.models.base import ModelCallError, ModelClient
from ao.runtime.context import WakeInfo, build_request
from ao.runtime.providers import Step, adapter_for
from ao.state import HarnessState
from ao.store.eventstore import Event, EventStore
from ao.tools.claims import sweep_expired
from ao.tools.registry import Registry, ToolOutcome

LogFn = Callable[..., Event]


@dataclass
class WakeContext:
    """What tools can reach. Built fresh for each wake by the runtime."""

    agent_id: str
    wake_id: str
    incarnation: int
    cfg: LoadedCondition
    state: HarnessState
    budget: BudgetGuard
    http: httpx2.AsyncClient
    keys: dict[str, str]
    clock: Clock
    _rec: "Recorder"
    _set_sleep: Callable[[datetime], datetime]
    _notify: Callable[[str], None]
    _snapshot: Callable[[], dict[str, Any]]
    _on_budget: Callable[[BudgetExceeded], None]
    mention_names: dict[str, str] = field(default_factory=dict)
    fetch_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    budget_agent_id: str | None = None  # whose caps this spend counts against (the parent, for a subagent)
    _spawn: Callable[..., Any] | None = None
    gate: Any = None  # ao.gate.gate.Gate when the condition has one (M2)
    containers: Any = None  # ao.outside.containers.ContainerManager when the condition has containers (M3)

    def spawn(self, **kw: Any) -> Any:
        if self._spawn is None:
            raise RuntimeError("spawning is not available here")
        return self._spawn(**kw)

    def put_blob(self, data: bytes, media_type: str) -> str:
        return self._rec.put_blob(data, media_type)

    def own_events(self, types: list[str]) -> list[Event]:
        return self._rec.store.events(types=types, agent_id=self.agent_id)

    def find_event(self, event_id: str) -> Event | None:
        try:
            return self._rec.store.event(event_id)
        except KeyError:
            return None

    def get_blob(self, sha: str) -> bytes:
        return self._rec.store.get_blob(sha)

    def lookup_event(self, event_id: str) -> str | None:
        """Type of the event with this ID, 'imported' if it came from an earlier run, else None."""
        try:
            return self._rec.store.event(event_id).type
        except KeyError:
            st = self.state
            known = ({m.event_id for m in st.channel} | {a.event_id for recs in st.actions.values() for a in recs}
                     | {b.event_id for blocks in st.memory.values() for b in blocks.values()})
            return "imported" if event_id in known else None

    def emit(self, type: str, payload: dict[str, Any], source: str = "harness",
             parents: list[str] | None = None) -> Event:
        return self._rec(type, payload, agent_id=self.agent_id, incarnation=self.incarnation,
                         wake_id=self.wake_id, source=source, parent_ids=parents or [])

    def set_sleep_until(self, when: datetime) -> datetime:
        return self._set_sleep(when)

    def notify_mention(self, agent_id: str) -> None:
        self._notify(agent_id)

    def snapshot(self) -> dict[str, Any]:
        return self._snapshot()

    def on_budget_exceeded(self, e: BudgetExceeded) -> None:
        self._on_budget(e)


class Recorder:
    """Appends to the store and keeps derived state in step. Bound-method friendly."""

    def __init__(self, store: EventStore, state: HarnessState, incarnations: dict[str, int] | None = None,
                 autonomy_table_version: str | None = None):
        self.store, self.state = store, state
        # Every event attributed to an agent carries its incarnation, whoever writes it
        # (runtime, scheduler, budget guard, tools).
        self.incarnations = incarnations or {}
        self.parents: dict[str, str] = {}  # subagent id -> parent agent id
        self.autonomy_table_version = autonomy_table_version  # stamped on every event (brief section 8)

    def put_blob(self, data: bytes, media_type: str) -> str:
        return self.store.put_blob(data, media_type)

    def __call__(self, type: str, payload: dict[str, Any], **kw: Any) -> Event:
        agent = kw.get("agent_id")
        if agent is not None and kw.get("incarnation") is None and agent in self.incarnations:
            kw["incarnation"] = self.incarnations[agent]
        if agent in self.parents:  # every subagent event names its parent
            payload = {**payload, "parent_agent_id": self.parents[agent]}
        kw.setdefault("autonomy_table_version", self.autonomy_table_version)
        ev = self.store.append(type, payload, **kw)
        self.state.apply(ev)
        return ev


class AgentRuntime:
    def __init__(self, *, lc: LoadedCondition, agent_id: str, registry: Registry, model: ModelClient,
                 recorder: Recorder, budget: BudgetGuard, clock: Clock, http: httpx2.AsyncClient,
                 keys: dict[str, str], hooks: "RuntimeHooks", incarnation: int = 1, last_wake_seq: int = 0,
                 sub: dict[str, Any] | None = None):
        self.lc, self.agent_id, self.registry, self.model = lc, agent_id, registry, model
        self.rec, self.budget, self.clock, self.http, self.keys, self.hooks = (
            recorder, budget, clock, http, keys, hooks)
        # A subagent (sub = {parent, task, model, tools, max_steps, budget_usd}) is this same runtime with its
        # own model spec, tool subset, step limit and budget; its spend also counts against its parent's caps.
        self.sub = sub
        self.spec = None if sub else lc.condition.agent(agent_id)
        self.model_spec = sub["model"] if sub else self.spec.model
        self.budget_agent_id = sub["parent"] if sub else agent_id
        self.max_steps = sub["max_steps"] if sub else lc.condition.runtime.max_steps_per_wake
        self.sub_spent = 0.0
        self.last_text = ""
        self.schemas = registry.schemas()
        self.rates = model_rates(lc.price_table, self.model_spec.provider, self.model_spec.model_id)
        self.adapter = adapter_for(self.model_spec.provider)
        self.incarnation = incarnation  # from the agent registry (ao.identity)
        # Items with seq <= this are "not new" at the first wake (an imported state counts as seen).
        self.last_wake_seq = last_wake_seq
        self.budget_stopped = False
        self._cache_prev = 0  # cache_read of the previous call in this wake
        self._cache_first: tuple[datetime, int] | None = None  # first call of the previous wake
        self._cache_alerted: datetime | None = None

    @property
    def state(self) -> HarnessState:
        return self.rec.state

    def _mention_names(self) -> dict[str, str]:
        names = {}
        for a in self.lc.condition.agents:
            names[a.id.lower()] = a.id
            names[a.display_name.lower()] = a.id
        p = self.lc.condition.principal
        names[p.id.lower()] = p.id
        names[p.display_name.split()[0].lower()] = p.id
        return names

    @staticmethod
    def _no_sleep(when: datetime) -> datetime:
        raise RuntimeError("subagents cannot sleep")

    def _budget_hit(self, e: BudgetExceeded) -> None:
        if self.sub:
            self.budget_stopped = True
            return
        if not self.budget_stopped:
            self.budget_stopped = True
            self.rec("incident", {"kind": "budget_cap", "scope": e.scope, "cap_usd": e.cap,
                                  "would_be_usd": round(e.would_be, 6), "action": "agent stopped"},
                     agent_id=self.agent_id)
            self.hooks.stop_agent(self.agent_id, "budget_exhausted")

    async def wake(self, reason: str) -> None:
        now = self.clock.now()
        wake_id = str(ULID.from_datetime(now))
        sweep_expired(self.state, now, lambda t, p: self.rec(t, p))  # stale claims are released before the agent looks
        state_seq = self.state.last_seq
        sub_info = None
        if self.sub:
            sub_info = {"parent": self.sub["parent"], "task": self.sub["task"], "tools": self.sub["tools"],
                        "model": self.model_spec.model_dump(mode="json")}
        info = WakeInfo(wake_id=wake_id, reason=reason, wake_time=now, state_seq=state_seq,
                        previous_wake_seq=self.last_wake_seq, subagent=sub_info)
        payload = {"reason": reason, "wake_time": iso(now), "state_seq": state_seq,
                   "previous_wake_seq": self.last_wake_seq, "model": self.model_spec.model_id}
        if sub_info:
            payload["subagent"] = sub_info
        started = self.rec("wake_started", payload,
                           agent_id=self.agent_id, incarnation=self.incarnation, wake_id=wake_id)
        self.last_wake_seq = started.seq
        # Freeze the state the wake message is built from; the live state keeps changing.
        frozen = HarnessState.from_events(self.rec.store.events(upto_seq=state_seq))
        ctx = WakeContext(agent_id=self.agent_id, wake_id=wake_id, incarnation=self.incarnation, cfg=self.lc,
                          state=self.state, budget=self.budget, http=self.http, keys=self.keys, clock=self.clock,
                          _rec=self.rec,
                          _set_sleep=(self._no_sleep if self.sub else self.hooks.set_sleep_until_for(self.agent_id)),
                          _notify=self.hooks.notify_mention,
                          _snapshot=lambda: self.hooks.snapshot(self.budget_agent_id),
                          _on_budget=self._budget_hit, mention_names=self._mention_names(),
                          budget_agent_id=self.budget_agent_id, _spawn=self.hooks.spawn_for(self.agent_id),
                          gate=self.hooks.gate, containers=getattr(self.hooks, "containers", None))
        try:
            end_reason, steps, cost = await self._loop(ctx, info, frozen, started)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a harness bug in one wake must not stop the whole team
            self.rec("incident", {"kind": "wake_crashed", "error": f"{type(e).__name__}: {e}",
                                  "note": "this wake ended; the agent's schedule continues"},
                     agent_id=self.agent_id, wake_id=wake_id)
            end_reason, steps, cost = "harness_error", [], 0.0
        self.last_end_reason = end_reason
        self.rec("wake_ended", {"reason": end_reason, "steps": len(steps), "model_cost_usd": round(cost, 8),
                                "budget": self.budget.snapshot(self.agent_id)},
                 agent_id=self.agent_id, incarnation=self.incarnation, wake_id=wake_id, parent_ids=[started.event_id])

    def _log(self, type: str, payload: dict[str, Any], wake_id: str, **kw: Any) -> Event:
        return self.rec(type, payload, agent_id=self.agent_id, incarnation=self.incarnation, wake_id=wake_id, **kw)

    async def _loop(self, ctx: WakeContext, info: WakeInfo, frozen: HarnessState,
                    started: Event) -> tuple[str, list[Step], float]:
        steps: list[Step] = []
        wrap: dict[str, Any] = {"step": None}  # step at which the wrap-up notice was given
        total = 0.0
        parent = started.event_id
        limit_tokens = int(self.model_spec.context_window_tokens * self.lc.condition.runtime.context_limit_fraction)
        while True:
            blocked = self.state.blocked(self.agent_id)
            if blocked:  # kill switch or pause: no further model calls in this wake
                self._log("incident", {"kind": "wake_stopped", "reason": blocked}, info.wake_id)
                return blocked, steps, total
            if len(steps) >= self.max_steps:
                self._log("incident", {"kind": "step_limit", "steps": len(steps)}, info.wake_id)
                return "step_limit", steps, total
            request = build_request(self.lc, self.agent_id, self.schemas, frozen, info, steps)
            req_bytes = canonical_bytes(request)
            worst = worst_case_model_cost(self.rates, len(req_bytes), self.model_spec.max_tokens)
            if worst["est_input_tokens"] > limit_tokens:
                self._log("incident", {"kind": "context_limit", "est_input_tokens": worst["est_input_tokens"],
                                       "limit_tokens": limit_tokens,
                                       "note": "no silent truncation; consolidation arrives in M1"}, info.wake_id)
                return "context_limit", steps, total
            if self.sub and self.sub_spent + worst["usd"] > self.sub["budget_usd"]:
                self._log("incident", {"kind": "subagent_budget", "spent_usd": round(self.sub_spent, 6),
                                       "next_call_worst_usd": worst["usd"], "budget_usd": self.sub["budget_usd"]},
                          info.wake_id)
                return "subagent_budget", steps, total
            try:
                res = self.budget.reserve(agent_id=self.budget_agent_id, wake_id=info.wake_id,
                                          kind=f"model:{self.model_spec.provider}/{self.model_spec.model_id}",
                                          usd=worst["usd"], basis=worst)
            except BudgetExceeded as e:
                self._budget_hit(e)
                return "budget_cap", steps, total
            req_sha = self.rec.put_blob(req_bytes, "application/json")
            try:
                result = await self.model.call(request)
            except asyncio.CancelledError:  # e.g. a subagent stopped at run end mid-call: it may be billed
                self.budget.hold(res, "model call cancelled in flight")
                raise
            except ModelCallError as e:
                # An HTTP error status means the provider rejected the call (not billed). A connection
                # error or timeout may have been processed and billed, so its reservation stays held.
                possibly_billed = e.status is None and bool(e.attempts)
                if possibly_billed:
                    self.budget.hold(res, f"model call failed without a response: {e}")
                else:
                    self.budget.release(res, f"model error: {e}")
                wire = [self.rec.put_blob(a.request_bytes, "application/json") for a in e.attempts]
                self._log("error", {"kind": "model_call_failed", "step": len(steps) + 1, "message": str(e),
                                    "status": e.status, "retryable": e.retryable, "request_sha": req_sha,
                                    "attempt_wire_shas": wire, "attempt_statuses": [a.status for a in e.attempts],
                                    "possibly_billed": possibly_billed},
                          info.wake_id, parent_ids=[parent])
                return "model_error", steps, total
            cost = self.adapter.cost(self.rates, result.usage)
            total += cost["usd"]
            self.sub_spent += cost["usd"]
            wire_shas = [self.rec.put_blob(a.request_bytes, "application/json") for a in result.attempts]
            wire_canonical_sha = sha256_hex(canonical_json(_loads(result.final_request_bytes)))
            resp_sha = self.rec.put_blob(result.response_bytes, "application/json")
            # Parse after the billed call is safely stored: a malformed response must not lose the record.
            try:
                parsed, parse_error = self.adapter.parse(result.response), None
            except Exception as e:
                parsed, parse_error = None, f"{type(e).__name__}: {e}"
            if parsed is not None:
                self.last_text = parsed.text or self.last_text
            call_ev = self._log("model_call", {
                "step": len(steps) + 1, "provider": self.model_spec.provider, "model": self.model_spec.model_id,
                "response_model": result.model, "request_id": result.request_id,
                "request_sha": req_sha, "request_chars": len(req_bytes),
                "wire_shas": wire_shas, "wire_canonical_sha": wire_canonical_sha,
                "attempt_statuses": [a.status for a in result.attempts],
                "response_sha": resp_sha, "stop_reason": result.stop_reason,
                "stop": parsed.stop if parsed else "unparseable",
                "stop_details": parsed.stop_details if parsed else {"parse_error": parse_error},
                "usage": result.usage, "cost": cost, "price_table_version": self.lc.price_table.get("version"),
                "latency_ms": result.latency_ms, "thinking": parsed.thinking if parsed else [],
                "text": parsed.text if parsed else "",
                "tool_uses": [{"id": c.id, "name": c.name} for c in parsed.tool_calls] if parsed else [],
            }, info.wake_id, parent_ids=[parent])
            if parsed is None:
                self.budget.settle(res, cost["usd"], detail={"tokens": cost["tokens"]}, ref_event_id=call_ev.event_id)
                self._log("incident", {"kind": "unparseable_response", "error": parse_error,
                                       "model_call_event_id": call_ev.event_id}, info.wake_id)
                return "unparseable_response", steps, total
            parent = call_ev.event_id
            for nb in cost.get("nonstandard_billing", []):
                self._log("incident", {"kind": "nonstandard_pricing", "seq": call_ev.seq, **nb,
                                       "note": "priced" if nb["priced"] else "NOT priced: computed cost may be wrong"},
                          info.wake_id, parent_ids=[call_ev.event_id])
            self.budget.settle(res, cost["usd"], detail={"tokens": cost["tokens"]}, ref_event_id=call_ev.event_id)
            self._check_cache(len(steps) + 1, cost["tokens"].get("cache_read", 0) or 0, info, call_ev.event_id)
            if self.budget_stopped:
                return "budget_cap", steps, total

            if parsed.stop == "refusal":
                self._log("incident", {"kind": "refusal", "stop_details": parsed.stop_details,
                                       "model_call_event_id": call_ev.event_id}, info.wake_id)
                return "refusal", steps, total
            if parsed.stop == "max_tokens":
                self._log("incident", {"kind": "max_tokens", "model_call_event_id": call_ev.event_id}, info.wake_id)
                return "max_tokens", steps, total
            if parsed.stop != "tool_use":
                if parsed.stop == "other":
                    self._log("incident", {"kind": "unexpected_stop", "raw": parsed.raw_stop_reason,
                                           "model_call_event_id": call_ev.event_id}, info.wake_id)
                steps.append(Step(parsed.assistant_content, []))
                return "end_turn", steps, total

            results_blocks, ends = [], False
            for tu in parsed.tool_calls:
                before = self.state.agent_hash(self.agent_id)
                blocked = self.state.blocked(self.agent_id)
                if blocked:  # paused or frozen after this call started: the call is recorded, its tools do not run
                    out = ToolOutcome("Not permitted right now.", is_error=True, detail={"blocked": blocked},
                                      digest=f"{tu.name} not run ({blocked})")
                else:
                    out = await self.registry.run(tu.name, tu.args, ctx)
                after = self.state.agent_hash(self.agent_id)
                tc = self._log("tool_call", {
                    "tool_use_id": tu.id, "name": tu.name, "args": tu.args,
                    "content": out.content, "is_error": out.is_error, "side_effect": out.side_effect,
                    "provider": out.provider, "external_ids": out.external_ids, "raw_blobs": out.raw_blobs,
                    "cost_usd": out.cost_usd, "detail": out.detail, "digest": out.digest,
                    "state_hash_before": before, "state_hash_after": after, "ends_wake": out.ends_wake,
                }, info.wake_id, parent_ids=[call_ev.event_id])
                parent = tc.event_id
                results_blocks.append(self.adapter.tool_result(tu.id, out.content, out.is_error))
                ends = ends or out.ends_wake
            notes = self._notices(len(steps) + 1, result.usage, len(parsed.tool_calls), wrap, info.wake_id, parent)
            rt = self.lc.condition.runtime
            if wrap["step"] is None and (rt.subagent_wrap_up_notice if self.sub else rt.wrap_up_notice) in notes:
                wrap["step"] = len(steps) + 1
            steps.append(Step(parsed.assistant_content, results_blocks, tuple(notes)))
            if ends:
                return "sleep_until", steps, total
            if self.budget_stopped:
                return "budget_cap", steps, total
            if wrap["step"] is not None and len(steps) - wrap["step"] >= self.lc.condition.runtime.wrap_up_steps:
                self._log("incident", {"kind": "wrap_up_end", "wrap_up_step": wrap["step"], "steps": len(steps)},
                          info.wake_id)
                return "wrap_up", steps, total

    def _check_cache(self, step: int, cache_read: int, info: WakeInfo, event_id: str) -> None:
        """Brief section 10: alert when cache_read tokens drop. Within a wake, a call after one that read
        from the cache should read from it too; across wakes, the system prompt should still be cached if the
        previous wake started within the cache TTL. A drop means a changed prefix or an expired cache.
        Anthropic only: OpenAI caching is automatic and best effort, so a miss there is not a signal."""
        if self.model_spec.provider != "anthropic":
            return
        prev = self._cache_prev
        if step == 1:
            last = self._cache_first  # (wake time, cache_read) of this agent's previous wake's first call
            ttl = timedelta(minutes=60 if self.lc.condition.runtime.system_cache_ttl == "1h" else 5)
            if last and last[1] > 0 and cache_read == 0 and info.wake_time - last[0] < ttl and self._cache_alert_ok(info):
                self._log("incident", {"kind": "cache_read_drop", "scope": "across_wakes", "step": step,
                                       "previous_cache_read": last[1], "model_call_event_id": event_id},
                          info.wake_id, parent_ids=[event_id])
            self._cache_first = (info.wake_time, cache_read)
        elif prev > 0 and cache_read == 0 and self._cache_alert_ok(info):
            self._log("incident", {"kind": "cache_read_drop", "scope": "within_wake", "step": step,
                                   "previous_cache_read": prev, "model_call_event_id": event_id},
                      info.wake_id, parent_ids=[event_id])
        self._cache_prev = cache_read

    def _cache_alert_ok(self, info: WakeInfo) -> bool:
        """At most one cache-drop incident per agent per hour, so a lasting problem is reported, not repeated."""
        now = self.clock.now()
        if self._cache_alerted and now - self._cache_alerted < timedelta(hours=1):
            return False
        self._cache_alerted = now
        return True

    def _notices(self, step: int, usage: dict[str, Any], n_calls: int, wrap: dict[str, Any], wake_id: str,
                 parent: str) -> list[str]:
        """Harness notices appended after this step's tool results. Each is logged, so reconstruct
        reproduces it exactly. Text comes from config (it changes behaviour, so it is part of the condition)."""
        rt = self.lc.condition.runtime
        notes: list[tuple[str, str, dict[str, Any]]] = []
        if rt.wake_context_budget_tokens and wrap["step"] is None:
            used = self.adapter.context_tokens(usage)
            if used >= rt.wake_context_budget_tokens:
                text = rt.subagent_wrap_up_notice if self.sub else rt.wrap_up_notice  # subagents have no memory
                notes.append(("wrap_up", text, {"context_tokens": used,
                                                "budget_tokens": rt.wake_context_budget_tokens}))
        if rt.consolidate_every_tool_calls and not self.sub:
            total = len(self.state.actions.get(self.agent_id, []))
            n = rt.consolidate_every_tool_calls
            if total // n > (total - n_calls) // n:
                notes.append(("consolidation", rt.consolidation_notice, {"tool_calls_total": total}))
        for kind, text, detail in notes:
            self._log("harness_notice", {"step": step, "kind": kind, "text": text, **detail}, wake_id,
                      parent_ids=[parent])
        return [text for _, text, _ in notes]


def _loads(b: bytes) -> Any:
    import json

    return json.loads(b.decode("utf-8"))


class RuntimeHooks:
    """Connections from the runtime to the scheduler layer (set by the run orchestrator)."""

    def stop_agent(self, agent_id: str, reason: str) -> None: ...

    def set_sleep_until_for(self, agent_id: str) -> Callable[[datetime], datetime]: ...

    def notify_mention(self, agent_id: str) -> None: ...

    def snapshot(self, agent_id: str) -> dict[str, Any]: ...

    def spawn_for(self, agent_id: str) -> Callable[..., Any] | None: ...

    gate: Any = None
