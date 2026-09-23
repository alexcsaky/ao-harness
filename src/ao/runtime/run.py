"""Run orchestration: create the store, write the manifest, drive every agent.

A run folder is self-contained: the manifest event carries the config, and
every referenced file (prompts, charter, role notes, price table) is stored
as a blob, so `ao reconstruct` needs nothing from the repo except the code.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2
from ulid import ULID

from ao.budget import BudgetGuard
from ao.clock import Clock, iso
from ao.config import LoadedCondition
from ao.manifest import build_manifest
from ao.models.base import ModelClient
from ao.runtime.agent import AgentRuntime, Recorder, RuntimeHooks
from ao.runtime.context import system_prompt
from ao.scheduler import AgentScheduler
from ao.state import HarnessState
from ao.store.eventstore import EventStore
from ao.tools import registry_for

KEY_NAMES = ["ANTHROPIC_API_KEY", "EXA_API_KEY", "JINA_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"]


@dataclass
class RunResult:
    run_id: str
    run_dir: Path
    stop_reasons: dict[str, str]
    spent_usd: float


class _Hooks(RuntimeHooks):
    def __init__(self) -> None:
        self.schedulers: dict[str, AgentScheduler] = {}
        self.budget: BudgetGuard | None = None
        self.state: HarnessState | None = None

    def stop_agent(self, agent_id: str, reason: str) -> None:
        self.schedulers[agent_id].stop(reason)

    def set_sleep_until_for(self, agent_id: str):
        return self.schedulers[agent_id].set_sleep_until

    def notify_mention(self, agent_id: str) -> None:
        if agent_id in self.schedulers:
            self.schedulers[agent_id].notify_mention()

    def snapshot(self, agent_id: str) -> dict[str, Any]:
        st, sched = self.state, self.schedulers.get(agent_id)
        actions = st.actions.get(agent_id, [])
        counts: dict[str, int] = {}
        for a in actions:
            counts[a.tool] = counts.get(a.tool, 0) + 1
        return {
            "budget": self.budget.snapshot(agent_id),
            "memory_versions": {k: b.version for k, b in sorted(st.memory_of(agent_id).items())},
            "channel_messages": len(st.channel),
            "tool_call_counts": counts,
            "state_hash": st.agent_hash(agent_id),
            "next_wake": iso(sched.next_decision.at) if sched and sched.next_decision else None,
        }


def new_run_id(clock: Clock) -> str:
    return clock.now().strftime("%Y%m%d-%H%M%S-") + str(ULID.from_datetime(clock.now()))[-6:].lower()


async def run(lc: LoadedCondition, *, runs_root: Path, duration: timedelta, clock: Clock,
              models: dict[str, ModelClient], keys: dict[str, str], ignore_hours: bool = False,
              http: httpx2.AsyncClient | None = None, run_id: str | None = None) -> RunResult:
    cond = lc.condition
    run_id = run_id or new_run_id(clock)
    run_dir = runs_root / run_id
    if run_dir.exists():
        raise FileExistsError(run_dir)
    store = EventStore(run_dir, run_id=run_id, condition_id=cond.condition_id, timezone=cond.org.timezone,
                       clock=clock)
    state = HarnessState()
    rec = Recorder(store, state)
    own_http = http is None
    http = http or httpx2.AsyncClient(follow_redirects=True)
    try:
        registries = {a.id: registry_for(a.tools) for a in cond.agents}
        prompts = {a.id: system_prompt(lc, a.id) for a in cond.agents}
        schemas = {a.id: registries[a.id].schemas() for a in cond.agents}
        # Store every referenced file so the run is reconstructable on its own.
        file_blobs = {}
        for path in lc.file_hashes:
            text = _file_text(lc, path)
            file_blobs[path] = store.put_blob(text.encode("utf-8"), "text/plain; charset=utf-8")
        start = clock.now()
        deadline = start + duration
        flags = {"ignore_hours": ignore_hours, "duration_seconds": duration.total_seconds(),
                 "keys_present": {k: bool(keys.get(k)) for k in KEY_NAMES}}
        manifest = build_manifest(lc, run_id=run_id, system_prompts=prompts, tool_schemas=schemas, flags=flags)
        manifest["file_blobs"] = file_blobs
        manifest["system_prompt_blobs"] = {aid: store.put_blob(p.encode("utf-8"), "text/plain; charset=utf-8")
                                           for aid, p in prompts.items()}
        manifest["tool_schema_blobs"] = {aid: store.put_json_blob(s) for aid, s in schemas.items()}
        rec("run_manifest", manifest)
        rec("run_started", {"start": iso(start), "deadline": iso(deadline)})

        hooks = _Hooks()
        budget = BudgetGuard(run_cap=cond.budget.run_cap_usd, daily_cap=cond.budget.daily_cap_usd,
                             agent_daily_caps={a.id: a.daily_cap_usd for a in cond.agents},
                             warn_fraction=cond.budget.warn_fraction, price_table=lc.price_table,
                             tz=cond.org.timezone, clock=clock, log=rec)
        hooks.budget, hooks.state = budget, state
        runtimes: dict[str, AgentRuntime] = {}
        for a in cond.agents:
            runtimes[a.id] = AgentRuntime(lc=lc, agent_id=a.id, registry=registries[a.id], model=models[a.id],
                                          recorder=rec, budget=budget, clock=clock, http=http, keys=keys,
                                          hooks=hooks)

            async def wake(agent_id: str, reason: str) -> None:
                await runtimes[agent_id].wake(reason)

            def log(type: str, payload: dict[str, Any], **kw: Any):
                return rec(type, payload, **kw)

            hooks.schedulers[a.id] = AgentScheduler(a.id, a.schedule, cond.org.timezone, clock, wake, log,
                                                    ignore_hours=ignore_hours)

        try:
            await asyncio.gather(*(s.run(deadline) for s in hooks.schedulers.values()))
        except BaseException as e:  # Ctrl-C or a harness bug: record it before exiting
            rec("incident", {"kind": "run_aborted", "error": f"{type(e).__name__}: {e}"})
            raise
        finally:
            reasons = {aid: s.stopped_reason or "aborted" for aid, s in hooks.schedulers.items()}
            rec("run_stopped", {"stop_reasons": reasons, "budget": budget.snapshot(), "at": iso(clock.now())})
        return RunResult(run_id, run_dir, reasons, budget.spent.run)
    finally:
        if own_http:
            await http.aclose()
        store.close()


def _file_text(lc: LoadedCondition, path: str) -> str:
    from ao.canonical import sha256_hex
    from ao.config import read_text_lf

    p = Path(path)
    text = read_text_lf(p if p.is_absolute() else lc.root / p)
    if sha256_hex(text) != lc.file_hashes[path]:
        raise RuntimeError(f"{path} changed on disk after the condition was loaded; restart the run")
    return text
