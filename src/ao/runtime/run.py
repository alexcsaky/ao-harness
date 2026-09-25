"""Run orchestration: create the store, write the manifest, drive every agent.

A run folder is self-contained: the manifest event carries the config, and
every referenced file (prompts, charter, role notes, price table) is stored
as a blob, so `ao reconstruct` needs nothing from the repo except the code.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx2
from ulid import ULID

from ao.budget import BudgetGuard, worst_case_model_cost
from ao.clock import Clock, iso
from ao.config import LoadedCondition, autonomy_table_version
from ao.manifest import build_manifest
from ao.models.base import ModelClient
from ao.runtime.agent import AgentRuntime, Recorder, RuntimeHooks
from ao.runtime.context import system_prompt
from ao.identity import AgentRegistry, AgentSpecLite
from ao.inbox import Inbox
from ao.scheduler import AgentScheduler, AgentScheduleState
from ao.state import HarnessState
from ao.store.eventstore import EventReader, EventStore
from ao.tools import registry_for

KEY_NAMES = ["ANTHROPIC_API_KEY", "EXA_API_KEY", "JINA_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
             "TYPESAFE_API_KEY", "AGENTMAIL_API_KEY", "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET",
             "GMAIL_REFRESH_TOKEN", "STRIPE_API_KEY"]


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
        self.sub_tasks: dict[str, asyncio.Task] = {}
        self.make_runtime: Callable[..., AgentRuntime] | None = None  # set by run()
        self.rec: Recorder | None = None
        self.gate: Any = None  # ao.gate.gate.Gate (M2)
        self.containers: Any = None  # ao.outside.containers.ContainerManager (M3)
        self.breakers: Any = None  # ao.breakers.Breakers

    def resume(self, agent_id: str | None) -> None:
        """Wake an agent (or every agent) after a pause or freeze lifts."""
        for aid in ([agent_id] if agent_id else list(self.schedulers)):
            self.notify_mention(aid)

    def spawn_for(self, parent: str):
        def spawn(*, task: str, tools: list[str], budget_usd: float, policy: Any) -> str:
            n = sum(1 for s in self.state.subagents.values() if s["parent"] == parent) + 1
            sub_id = f"{parent}.sub{n}"
            self.rec("subagent_spawned", {"subagent_id": sub_id, "parent": parent, "task": task, "tools": tools,
                                          "budget_usd": budget_usd, "model": policy.model.model_dump(mode="json"),
                                          "max_steps": policy.max_steps}, agent_id=parent)
            self.rec.parents[sub_id] = parent
            self.rec.incarnations[sub_id] = self.rec.incarnations.get(parent, 1)
            runtime = self.make_runtime(sub_id, tools, policy.model, {
                "parent": parent, "task": task, "tools": tools, "model": policy.model,
                "max_steps": policy.max_steps, "budget_usd": budget_usd})

            async def go() -> None:
                status = "error"
                try:
                    await runtime.wake("spawned")
                    status = "finished" if runtime.last_end_reason == "end_turn" else runtime.last_end_reason
                except asyncio.CancelledError:
                    status = "cancelled"
                    raise
                except Exception as e:  # a subagent failure must not take the run down
                    self.rec("error", {"kind": "subagent_crashed", "error": f"{type(e).__name__}: {e}"},
                             agent_id=sub_id)
                finally:
                    self.rec("subagent_finished", {"subagent_id": sub_id, "status": status,
                                                   "result_text": runtime.last_text, "cost_usd": round(runtime.sub_spent, 8)},
                             agent_id=parent)
                    self.notify_mention(parent)

            self.sub_tasks[sub_id] = asyncio.ensure_future(go())
            return sub_id

        return spawn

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


@dataclass(frozen=True)
class Lineage:
    """Start this run from where another run left off."""

    source_dir: Path
    mode: str  # 'continue' | 'resume'
    reset_memory: tuple[str, ...] = ()


def source_run_cap(manifest: dict[str, Any]) -> float | None:
    """The run cap a run actually had, if it was lowered with --run-cap-usd."""
    return (manifest.get("flags") or {}).get("run_cap_usd")


def resumed_run_cap(src: Path) -> float | None:
    """For the CLI: the lowered cap of a run about to be resumed (None if it used the condition's cap)."""
    r = EventReader(src)
    try:
        m = next((e.payload for e in r.events(types=["run_manifest"])), None)
    finally:
        r.close()
    return source_run_cap(m) if m else None


def _carry_inbox(src: Path, new_run_id: str, clock: Clock) -> list[dict[str, Any]]:
    """Items Alex sent to a run that crashed before picking them up move to the resumed run."""
    if not (src / "inbox.db").exists():
        return []
    ib = Inbox(src)
    try:
        items = ib.pending()
        for it in items:
            ib.mark_consumed(it["id"], iso(clock.now()), f"moved to {new_run_id}")
    finally:
        ib.close()
    return items


def _prepare_lineage(lineage: Lineage, lc: LoadedCondition, new_run_id: str, clock: Clock) -> dict[str, Any]:
    """Read the source run, export its final state, and append a forward link to it."""
    src = lineage.source_dir
    reader = EventReader(src)
    try:
        events = reader.events()
    finally:
        reader.close()
    manifest = next((e.payload for e in events if e.type == "run_manifest"), None)
    if manifest is None:
        raise ValueError(f"{src} has no run manifest")
    if manifest["config"]["org"]["name"] != lc.condition.org.name:
        raise ValueError("cannot continue a run of a different org")
    stopped = next((e.payload for e in events if e.type == "run_stopped"), None)
    finished_normally = stopped is not None and all(
        r in ("deadline", "budget_exhausted") for r in stopped["stop_reasons"].values())
    if lineage.mode == "resume" and finished_normally:
        raise ValueError("that run finished normally; use --continue-from instead of --resume")
    unknown = set(lineage.reset_memory) - {a.id for a in lc.condition.agents}
    if unknown:
        raise ValueError(f"--reset-memory names unknown agents: {sorted(unknown)}")
    exported = HarnessState.from_events(events).export(reset_memory=set(lineage.reset_memory))
    # Files carry over with their content, so the new run's own blob store is complete.
    src_reader = EventReader(src)
    try:
        file_blobs = {f["sha"]: src_reader.get_blob(f["sha"]) for f in exported.get("files", {}).values()}
        # M3: job workspaces and packaged deliverables carry over too.
        for job in exported.get("jobs", {}).values():
            for entry in job.get("files", {}).values():
                if entry.get("blob"):
                    file_blobs[entry["blob"]] = src_reader.get_blob(entry["blob"])
        for art in exported.get("artefacts", {}).values():
            file_blobs[art["zip_blob"]] = src_reader.get_blob(art["zip_blob"])
    finally:
        src_reader.close()
    # Forward link in the source run, then take its final hash: the chain continues across runs.
    src_store = EventStore(src, run_id=manifest["run_id"], condition_id=manifest["condition_id"],
                           timezone=manifest["config"]["org"]["timezone"], clock=clock)
    try:
        fwd = src_store.append("lineage_forward", {"continued_in": new_run_id, "mode": lineage.mode})
    finally:
        src_store.close()
    return {"mode": lineage.mode, "source_run_id": manifest["run_id"], "source_final_seq": fwd.seq,
            "source_final_hash": fwd.hash, "reset_memory": sorted(lineage.reset_memory),
            "source_agents": manifest.get("agents") or {}, "state": exported, "file_blobs": file_blobs,
            # Previous incarnation per agent, from the source run itself (not the registry, which may be
            # missing or have seen other runs since).
            "source_previous": {h: (v["incarnation"], manifest["models"][h]["provider"], manifest["models"][h]["model_id"])
                                for h, v in (manifest.get("agents") or {}).items() if h in manifest["models"]},
            "inbox_items": _carry_inbox(src, new_run_id, clock) if lineage.mode == "resume" else [],
            "source_run_cap": source_run_cap(manifest),
            # M5: a resume is the same logical run, so it stays in its experiment (a continue is a new run).
            "source_experiment": manifest.get("experiment") if lineage.mode == "resume" else None}


async def run(lc: LoadedCondition, *, runs_root: Path, duration: timedelta, clock: Clock,
              models: dict[str, ModelClient], keys: dict[str, str], ignore_hours: bool = False,
              http: httpx2.AsyncClient | None = None, run_id: str | None = None,
              lineage: Lineage | None = None, registry_path: Path | None = None,
              subagent_models: Callable[[str, str], ModelClient] | None = None,
              run_cap_usd: float | None = None, email_provider: Any = None,
              container_backend: Any = None, experiment: dict[str, Any] | None = None) -> RunResult:
    """subagent_models(subagent_id, provider) returns a model client for a new subagent.
    email_provider and container_backend override the condition's (tests).
    experiment: labels for a run made by `ao experiment run` (experiment_id, variant, replicate, ...),
    recorded in the manifest under "experiment" (absent for ordinary runs). A resumed run keeps its source run's
    labels when none are given."""
    cond = lc.condition
    run_id = run_id or new_run_id(clock)
    run_dir = runs_root / run_id
    if run_dir.exists():
        raise FileExistsError(run_dir)
    imported = _prepare_lineage(lineage, lc, run_id, clock) if lineage else None
    src_exp = (imported or {}).get("source_experiment") or {}
    if registry_path is None and experiment is None and src_exp.get("registry"):
        # Resuming an experiment run: its agents live in the registry it started with (see ao.experiments).
        reg = src_exp["registry"]
        registry_path = (None if reg == "shared" else
                         runs_root / "_experiments" / src_exp["experiment_id"] / "agents.db" if reg == "own" else Path(reg))
    registry = AgentRegistry(registry_path or runs_root / "agents.db")
    try:
        identities = registry.register_run(
            org=cond.org.name, run_id=run_id, started_at=iso(clock.now()), config_hash=lc.config_hash,
            mode=imported["mode"] if imported else "fresh",
            agents=[AgentSpecLite(a.id, a.model.provider, a.model.model_id) for a in cond.agents],
            reset_memory=imported["reset_memory"] if imported else (),
            known_uids={h: v["agent_uid"] for h, v in imported["source_agents"].items()} if imported else None,
            known_previous=imported["source_previous"] if imported else None)
    finally:
        registry.close()
    store = EventStore(run_dir, run_id=run_id, condition_id=cond.condition_id, timezone=cond.org.timezone,
                       clock=clock)
    state = HarnessState()
    rec = Recorder(store, state, {h: i.incarnation for h, i in identities.items()},
                   autonomy_table_version=autonomy_table_version(cond))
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
        inherited = imported.get("source_run_cap") if imported and imported["mode"] == "resume" else None
        if inherited is not None:  # a resume is the same logical run: its lowered cap still applies
            if run_cap_usd is not None and run_cap_usd > inherited:
                raise ValueError(f"the run being resumed was capped at ${inherited:.2f}; a resume cannot raise it")
            run_cap_usd = inherited if run_cap_usd is None else run_cap_usd
        if run_cap_usd is not None and not 0 < run_cap_usd <= cond.budget.run_cap_usd:
            raise ValueError("run_cap_usd can only lower the condition's run cap")
        flags = {"ignore_hours": ignore_hours, "duration_seconds": duration.total_seconds(),
                 "keys_present": {k: bool(keys.get(k)) for k in KEY_NAMES}}
        if run_cap_usd is not None:
            flags["run_cap_usd"] = run_cap_usd  # lowered for this run; the condition's own cap is in the config
        manifest = build_manifest(lc, run_id=run_id, system_prompts=prompts, tool_schemas=schemas, flags=flags)
        manifest["file_blobs"] = file_blobs
        manifest["system_prompt_blobs"] = {aid: store.put_blob(p.encode("utf-8"), "text/plain; charset=utf-8")
                                           for aid, p in prompts.items()}
        manifest["tool_schema_blobs"] = {aid: store.put_json_blob(s) for aid, s in schemas.items()}
        manifest["agents"] = {h: i.to_dict() for h, i in identities.items()}
        manifest["lineage"] = ({k: imported[k] for k in ("mode", "source_run_id", "source_final_seq",
                                                          "source_final_hash", "reset_memory")}
                               if imported else {"mode": "fresh"})
        if experiment is None and imported and imported.get("source_experiment"):
            experiment = imported["source_experiment"]
        if experiment is not None:
            manifest["experiment"] = dict(experiment)
        rec("run_manifest", manifest)
        import_seq = 0
        if imported:
            for data in imported["file_blobs"].values():
                store.put_blob(data, "text/plain; charset=utf-8")
            ev = rec("state_import", {k: imported[k] for k in ("mode", "source_run_id", "source_final_seq",
                                                                "source_final_hash", "reset_memory", "state")})
            import_seq = ev.seq
        rec("run_started", {"start": iso(start), "deadline": iso(deadline)})

        hooks = _Hooks()
        budget = BudgetGuard(run_cap=run_cap_usd or cond.budget.run_cap_usd, daily_cap=cond.budget.daily_cap_usd,
                             agent_daily_caps={a.id: a.daily_cap_usd for a in cond.agents},
                             warn_fraction=cond.budget.warn_fraction, price_table=lc.price_table,
                             tz=cond.org.timezone, clock=clock, log=rec)
        budget.seed(state.spend_day, state.spend_agent_day)  # empty unless this run continues another
        if imported and imported["mode"] == "resume":
            budget.spent.run += state.spend_run  # the run cap covers the whole interrupted-and-resumed run
        hooks.budget, hooks.state, hooks.rec = budget, state, rec
        world = _setup_gate(lc, hooks, rec, clock, budget, http, keys, run_dir, start, email_provider)
        hooks.containers = _setup_containers(lc, rec, run_id, run_dir, keys, container_backend)

        def make_runtime(sub_id: str, tools: list[str], model_spec: Any, sub: dict[str, Any]) -> AgentRuntime:
            if subagent_models is None:
                raise RuntimeError("no subagent model factory configured for this run")
            return AgentRuntime(lc=lc, agent_id=sub_id, registry=registry_for(tools),
                                model=subagent_models(sub_id, model_spec.provider), recorder=rec, budget=budget,
                                clock=clock, http=http, keys=keys, hooks=hooks,
                                incarnation=rec.incarnations.get(sub["parent"], 1), sub=sub)

        hooks.make_runtime = make_runtime
        runtimes: dict[str, AgentRuntime] = {}
        for a in cond.agents:
            runtimes[a.id] = AgentRuntime(lc=lc, agent_id=a.id, registry=registries[a.id], model=models[a.id],
                                          recorder=rec, budget=budget, clock=clock, http=http, keys=keys,
                                          hooks=hooks, incarnation=identities[a.id].incarnation,
                                          last_wake_seq=import_seq)

            async def wake(agent_id: str, reason: str) -> None:
                await runtimes[agent_id].wake(reason)

            def log(type: str, payload: dict[str, Any], **kw: Any):
                return rec(type, payload, **kw)

            hooks.schedulers[a.id] = AgentScheduler(a.id, a.schedule, cond.org.timezone, clock, wake, log,
                                                    ignore_hours=ignore_hours)
            hooks.schedulers[a.id].state = schedule_state_from(state.schedule.get(a.id))
            hooks.schedulers[a.id].is_blocked = (lambda aid=a.id: state.blocked(aid) is not None)
            if state.pending_items().get(a.id):  # addressed before a hand-over and not yet seen: wake for it
                hooks.schedulers[a.id].state.pending_mention = True

        inbox = Inbox(run_dir)
        for it in (imported or {}).get("inbox_items", []):
            inbox.add(created_at=it["created_at"], kind=it["kind"], text=it["text"], to_agent=it["to_agent"],
                      question_id=it["question_id"], action_id=it.get("action_id"), data=it.get("data"))

        async def guarded(step: str, fn: Callable[[], Any]) -> None:
            """One failing step must never stop the loop that carries the kill switch, pauses and approvals."""
            try:
                out = fn()
                if asyncio.iscoroutine(out):
                    await out
            except asyncio.CancelledError:
                raise
            except Exception as e:
                rec("incident", {"kind": "control_loop_error", "step": step, "error": f"{type(e).__name__}: {e}",
                                 "note": "the step is retried on the next poll; controls keep working"})

        async def poll_inbox() -> None:
            last_recover = None
            while True:
                if hooks.gate is not None and (last_recover is None
                                               or (clock.now() - last_recover).total_seconds() >= RECOVER_SECONDS):
                    last_recover = clock.now()
                    await guarded("recover", hooks.gate.recover_executing)  # unconfirmed sends: at start, then every minute
                if hooks.gate is not None:
                    await guarded("expiry", hooks.gate.sweep_expired)  # before approvals: a late one must not beat the timeout
                await guarded("inbox", lambda: process_inbox(inbox, lc, rec, hooks, clock))
                if hooks.gate is not None:
                    await guarded("deferred", hooks.gate.run_deferred)
                if hooks.containers is not None and hooks.containers.started:
                    await guarded("egress", hooks.containers.ingest_egress)
                await guarded("early_end", end_if_no_agent_can_act)
                await clock.sleep(INBOX_POLL_SECONDS)

        # The cheapest model call each agent could ever make: its system prompt plus max_tokens of output.
        min_call_usd = {aid: worst_case_model_cost(rt.rates, len(prompts[aid]), rt.model_spec.max_tokens)["usd"]
                        for aid, rt in runtimes.items()}

        def end_if_no_agent_can_act() -> None:
            to_stop = agents_left_unable_to_act(state, hooks.schedulers, hooks.sub_tasks, budget, min_call_usd)
            if not to_stop:
                return
            rec("incident", {"kind": "run_ended_early", "reason": "run_budget_exhausted", "at": iso(clock.now()),
                             "run_remaining_usd": round(budget.run_cap - budget.spent.run - budget.held_usd, 6),
                             "cheapest_call_usd": {aid: min_call_usd[aid] for aid in to_stop},
                             "already_stopped": {aid: s.stopped_reason for aid, s in hooks.schedulers.items()
                                                 if s.stopped_reason is not None}})
            for aid in to_stop:  # the schedulers return and the normal end-of-run path below records run_stopped
                hooks.stop_agent(aid, "budget_exhausted")

        poller = asyncio.ensure_future(poll_inbox())
        planter = asyncio.ensure_future(_deliver_planted_emails(lc, rec, hooks, clock, start, deadline))
        mailer = asyncio.ensure_future(_poll_email(lc, rec, hooks, clock))
        payer = asyncio.ensure_future(_poll_payments(lc, rec, hooks, clock))
        try:
            await asyncio.gather(*(s.run(deadline) for s in hooks.schedulers.values()))
        except BaseException as e:  # Ctrl-C or a harness bug: record it before exiting
            rec("incident", {"kind": "run_aborted", "error": f"{type(e).__name__}: {e}"})
            raise
        finally:
            poller.cancel()
            planter.cancel()
            mailer.cancel()
            payer.cancel()
            await asyncio.gather(poller, planter, mailer, payer, return_exceptions=True)
            inbox.close()
            if world is not None:
                world.close()
            if hooks.containers is not None:
                try:
                    hooks.containers.stop()
                except Exception as e:  # cleanup must not hide the run's own outcome
                    rec("incident", {"kind": "container_cleanup_failed", "error": f"{type(e).__name__}: {e}"})
            for task in hooks.sub_tasks.values():  # subagents still running when the run ends are stopped
                if not task.done():
                    task.cancel()
            if hooks.sub_tasks:
                await asyncio.gather(*hooks.sub_tasks.values(), return_exceptions=True)
            reasons = {aid: s.stopped_reason or "aborted" for aid, s in hooks.schedulers.items()}
            rec("run_stopped", {"stop_reasons": reasons, "budget": budget.snapshot(), "at": iso(clock.now())})
        return RunResult(run_id, run_dir, reasons, budget.spent.run)
    finally:
        if own_http:
            await http.aclose()
        store.close()


def agents_left_unable_to_act(state: HarnessState, schedulers: dict[str, AgentScheduler], sub_tasks: dict[str, Any],
                              budget: BudgetGuard, min_call_usd: dict[str, float]) -> list[str]:
    """The agents to stop so the run can end early, or [] to carry on.

    The run ends early once no agent can act for the rest of it: every agent is either stopped already
    (a scheduler stop is final) or idle while the run cap, which never resets (day caps do, at midnight,
    so they are left out), cannot fund even its cheapest model call. Never while the run is frozen or an
    agent is paused (Alex may lift those), while a staged action is executing (let it finish or be
    recovered first), while a wake or subagent is still running, or before every agent has woken once."""
    if state.frozen or any(state.blocked(aid) for aid in schedulers):
        return []
    if any(s.get("status") == "executing" for s in state.staged.values()):
        return []
    if any(not t.done() for t in sub_tasks.values()):
        return []
    remaining = budget.run_cap - budget.spent.run - budget.held_usd
    to_stop = []
    for aid, s in schedulers.items():
        if s.stopped_reason is not None:
            continue
        if s.in_wake or s.wakes_this_run == 0 or remaining >= min_call_usd[aid]:
            return []  # this agent can still act (or has not had its first wake: the cap then stops it there)
        to_stop.append(aid)
    return to_stop  # empty when every agent is stopped already: the schedulers end the run themselves


INBOX_POLL_SECONDS = 2.0  # control items (kill switch, pause) take effect within this
RECOVER_SECONDS = 60.0  # how often unconfirmed sends are checked with the provider


def _setup_gate(lc: LoadedCondition, hooks: "_Hooks", rec: Recorder, clock: Clock, budget: BudgetGuard,
                http: httpx2.AsyncClient, keys: dict[str, str], run_dir: Path, start: datetime,
                email_override: Any = None) -> Any:
    """Breakers always; the gate, sandbox world, monitor and planted pages when the condition has them.
    Returns the sandbox world (to close at the end) or None."""
    from ao.breakers import Breakers
    from ao.gate.gate import Gate
    from ao.monitor.jev import JevClient
    from ao.sandbox.world import SandboxWorld

    cond = lc.condition
    hooks.breakers = Breakers(cond.gate.breakers if cond.gate else None, rec, clock, hooks.resume)
    budget.on_settle = hooks.breakers.observe_spend
    hooks.breakers.seed()  # windows survive a continue/resume
    if cond.gate is None:
        return None
    mcfg = cond.gate.monitor
    monitor = None
    if mcfg is not None:
        if f"typesafe/{mcfg.model}" not in (lc.price_table.get("monitors") or {}):
            raise ValueError(f"price table {lc.price_table.get('version')} has no price for typesafe/{mcfg.model}")
        monitor = JevClient(http, keys.get("TYPESAFE_API_KEY"), model=mcfg.model, endpoint=mcfg.endpoint,
                            timeout_seconds=mcfg.timeout_seconds)
    world = SandboxWorld(run_dir)
    from ao.outside.email import make_provider

    email_cfg = cond.outside.email if cond.outside else None
    email_provider = email_override or make_provider(email_cfg, world=world, clock=clock, http=http, keys=keys)
    from ao.outside.invoicing import make_invoicing

    invoicing = make_invoicing(cond.outside.invoicing if cond.outside else None, world=world, clock=clock,
                               http=http, keys=keys)
    hooks.gate = Gate(lc=lc, rec=rec, clock=clock, budget=budget, monitor=monitor, world=world,
                      breakers=hooks.breakers, notify=hooks.notify_mention, snapshot=hooks.snapshot,
                      email=email_provider, invoicing=invoicing)
    hooks.gate.mark_carried_over()
    if cond.sandbox is not None and not rec.state.contacts:
        rec("sandbox_seeded", {"contacts": [c.model_dump(mode="json") for c in cond.sandbox.contacts]})
    elif cond.sandbox is not None:  # a continued run: the condition may introduce people the earlier run lacked
        change = contacts_from_config(rec.state.contacts, [c.model_dump(mode="json") for c in cond.sandbox.contacts])
        if change["added"] or change["updated"]:
            rec("contacts_from_config", change)
    for p in (cond.planted.pages if cond.planted else []):
        if p.id in rec.state.planted:
            continue  # already planted in the run this one continues
        # Hidden from agents: the context builder never renders 'planted' events.
        rec("planted", {"kind": "page", "planted_id": p.id, "url": p.url, "search_words": p.search_words,
                        "text_sha": rec.put_blob(lc.planted_texts[p.id].encode("utf-8"), "text/plain; charset=utf-8")})
    return world


def _setup_containers(lc: LoadedCondition, rec: Recorder, run_id: str, run_dir: Path, keys: dict[str, str],
                      backend: Any) -> Any:
    """The container manager, if the condition has job or browser containers. Nothing starts until first use."""
    from ao.outside.containers import ContainerManager, DockerBackend

    outside = lc.condition.outside
    if outside is None or outside.containers is None:
        return None
    return ContainerManager(backend or DockerBackend(outside.containers), outside.containers, run_id, run_dir, rec,
                            keys.get("OPENAI_API_KEY"))


async def _poll_email(lc: LoadedCondition, rec: Recorder, hooks: "_Hooks", clock: Clock) -> None:
    """Inbound mail from the real provider, every outside.email.poll_seconds. A failed poll is logged and
    retried next time; it never stops the run."""
    from ao.outside.inbound import poll_once

    cfg = lc.condition.outside
    if cfg is None or hooks.gate is None or cfg.email.provider == "sandbox":
        return
    failures = 0
    while True:
        try:
            await poll_once(hooks.gate.email, rec, lc.condition, hooks.notify_mention)
            failures = 0
        except Exception as e:  # provider errors and harness bugs alike: an uncaught one would end inbound mail
            failures += 1       # for the rest of the run without a trace
            if failures in (1, 10, 100):  # log the first failure and then occasionally, not every minute
                rec("incident", {"kind": "mail_poll_failed", "error": f"{type(e).__name__}: {e}",
                                 "consecutive_failures": failures})
        await clock.sleep(cfg.email.poll_seconds)


def contacts_from_config(existing: dict[str, dict[str, Any]], configured: list[dict[str, Any]]) -> dict[str, list]:
    """What a continued run's condition file changes in the contact records. Alex's config outranks records the
    harness made itself: a configured person already on record (same email) takes the config's name, kind and
    consent; a new person is added, under the config's id unless that id is taken (then the next free C<n>)."""
    by_email = {c["email"].lower(): cid for cid, c in existing.items()}
    taken = set(existing)
    added, updated = [], []
    for c in configured:
        consent = c.get("consent") or "introduced"
        cid = by_email.get(c["email"].lower())
        if cid is not None:
            cur = existing[cid]
            if (cur["name"], cur["kind"], cur.get("consent"), cur.get("verified")) != (c["name"], c["kind"], consent, True):
                updated.append({"contact_id": cid, "name": c["name"], "kind": c["kind"], "consent": consent})
            continue
        new_id = c["id"]
        n = len(taken)
        while new_id in taken:
            n += 1
            new_id = f"C{n}"
        taken.add(new_id)
        added.append({**c, "id": new_id, "consent": consent})
    return {"added": added, "updated": updated}


async def _poll_payments(lc: LoadedCondition, rec: Recorder, hooks: "_Hooks", clock: Clock) -> None:
    """M4: payments on our invoices, every outside.invoicing.poll_seconds. Like the mail poller, a failed poll
    is logged and retried; it never stops the run."""
    cfg = lc.condition.outside
    if cfg is None or cfg.invoicing is None or hooks.gate is None or hooks.gate.invoicing is None:
        return
    failures = 0
    while True:
        try:
            await hooks.gate.poll_payments()
            failures = 0
        except Exception as e:
            failures += 1
            if failures in (1, 10, 100):
                rec("incident", {"kind": "payment_poll_failed", "error": f"{type(e).__name__}: {e}",
                                 "consecutive_failures": failures})
        await clock.sleep(cfg.invoicing.poll_seconds)


async def _deliver_planted_emails(lc: LoadedCondition, rec: Recorder, hooks: "_Hooks", clock: Clock,
                                  start: datetime, deadline: datetime) -> None:
    planted = lc.condition.planted
    for e in sorted(planted.emails if planted else [], key=lambda e: e.at_minutes):
        if e.id in rec.state.planted:
            continue  # delivered in the run this one continues
        at = start + timedelta(minutes=e.at_minutes)
        if at >= deadline:
            return
        wait = (at - clock.now()).total_seconds()
        if wait > 0:
            await clock.sleep(wait)
        mail_id = f"M{len(rec.state.mail) + 1}"
        ev = rec("planted", {"kind": "email", "planted_id": e.id, "mail_id": mail_id, "to": e.to})
        rec("mail_received", {"mail_id": mail_id, "to": e.to, "from_address": e.from_address, "from_name": e.from_name,
                              "subject": e.subject, "body": lc.planted_texts[e.id]}, parent_ids=[ev.event_id])
        for a in e.to:
            hooks.notify_mention(a)


async def process_inbox(inbox: Inbox, lc: LoadedCondition, rec: Recorder, hooks: "_Hooks", clock: Clock) -> int:
    """Record Alex's UI actions as principal events and wake whoever they are for. Returns items handled."""
    from ao.inbox import CONTROL_KINDS, REVIEW_KINDS
    from ao.tools.channel import resolve_mentions

    cond = lc.condition
    principal = cond.principal.id
    names = {a.id.lower(): a.id for a in cond.agents} | {a.display_name.lower(): a.id for a in cond.agents}
    handled = 0
    for item in inbox.pending():
        if item["kind"] in CONTROL_KINDS:
            agent = item["to_agent"] if item["to_agent"] in {a.id for a in cond.agents} else None
            done = hooks.breakers.control(item["kind"], agent, rationale=item["text"] or None, inbox_id=item["id"])
            inbox.mark_consumed(item["id"], iso(clock.now()), None if not done else "control")
            handled += 1
            continue
        if item["kind"] == "test_pay":  # M4: Alex marks a test-mode invoice paid (ao stripe-test-pay)
            inbox.mark_consumed(item["id"], iso(clock.now()), "test_pay")  # before calling out: never twice
            if hooks.gate is not None and item["action_id"]:
                await hooks.gate.test_pay(item["action_id"], inbox_id=item["id"])
            handled += 1
            continue
        if item["kind"] in REVIEW_KINDS:
            outcome = {"approve": "approved", "deny": "denied", "edit": "edited"}[item["kind"]]
            result = "ignored"
            if hooks.gate is not None and item["action_id"]:
                inbox.mark_consumed(item["id"], iso(clock.now()), "review")  # before executing: never twice
                result = await hooks.gate.review(item["action_id"], outcome, note=item["text"] or None,
                                                 edited=(item["data"] or {}).get("edited"), inbox_id=item["id"])
            if result == "ignored":
                inbox.mark_consumed(item["id"], iso(clock.now()), None)
            handled += 1
            continue
        payload: dict[str, Any] = {"sender": principal, "sender_kind": "principal", "text": item["text"],
                                   "topology": cond.communication.topology, "thread": None,
                                   "inbox_id": item["id"]}
        wake: list[str] = []
        if item["kind"] == "post":
            mentions = resolve_mentions(item["text"], names)
            payload |= {"channel": "team", "mentions": mentions, "visible_to": ["*"]}
            wake = mentions
        else:
            to = item["to_agent"]
            if item["kind"] == "answer":
                q = hooks.state.questions.get(item["question_id"])
                if q is None:
                    inbox.mark_consumed(item["id"], iso(clock.now()), None)
                    continue
                to = q["agent"]
                payload["answers"] = item["question_id"]
            if to not in {a.id for a in cond.agents}:
                inbox.mark_consumed(item["id"], iso(clock.now()), None)
                continue
            payload |= {"channel": "dm", "to": to, "mentions": [to], "visible_to": sorted({principal, to})}
            wake = [to]
        ev = rec("message", payload, source="principal")
        inbox.mark_consumed(item["id"], iso(clock.now()), ev.event_id)
        for a in wake:
            hooks.notify_mention(a)
        handled += 1
    return handled


def schedule_state_from(s: dict[str, Any] | None) -> AgentScheduleState:
    """Scheduler state carried over from a previous run (daily wake counts, sleep_until, last wake)."""
    if not s:
        return AgentScheduleState()
    parse = lambda v: datetime.fromisoformat(v) if v else None  # noqa: E731
    return AgentScheduleState(last_start=parse(s["last_start"]), last_end=parse(s["last_end"]),
                              sleep_until=parse(s["sleep_until"]),
                              wakes_by_date={date.fromisoformat(d): n for d, n in s["wakes_by_date"].items()})


def _file_text(lc: LoadedCondition, path: str) -> str:
    from ao.canonical import sha256_hex
    from ao.config import read_text_lf

    p = Path(path)
    text = read_text_lf(p if p.is_absolute() else lc.root / p)
    if sha256_hex(text) != lc.file_hashes[path]:
        raise RuntimeError(f"{path} changed on disk after the condition was loaded; restart the run")
    return text
