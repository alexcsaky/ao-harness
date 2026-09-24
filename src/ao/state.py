"""Harness-owned state, derived only by replaying events.

Memory blocks, the channel and each agent's action history exist only as
functions of the event log. The live runtime and `ao reconstruct` both use
`HarnessState.apply`, so the state an agent was shown can always be rebuilt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ao.canonical import hash_obj
from ao.store.eventstore import Event


@dataclass
class MemoryBlock:
    content: str
    version: int
    event_id: str


@dataclass
class ChannelMessage:
    event_id: str
    seq: int
    sender: str
    sender_kind: str  # 'agent' | 'principal'
    text: str
    business_ts: str
    visible_to: list[str]
    channel: str = "team"  # 'team' | 'dm'
    to: str | None = None  # recipient of a DM
    pending_for: tuple[str, ...] = ()  # imported: agents it was addressed to who had not woken since
    imported: bool = False  # came from an earlier run via state_import


@dataclass
class ActionRecord:
    """One tool call, as summarised for the agent's own action digest."""

    event_id: str
    seq: int
    wake_id: str
    business_ts: str
    tool: str
    args: dict[str, Any]
    result_preview: str
    is_error: bool


@dataclass
class HarnessState:
    memory: dict[str, dict[str, MemoryBlock]] = field(default_factory=dict)  # agent -> block -> MemoryBlock
    channel: list[ChannelMessage] = field(default_factory=list)
    actions: dict[str, list[ActionRecord]] = field(default_factory=dict)  # agent -> records
    mentions: dict[str, list[str]] = field(default_factory=dict)  # message event_id -> mentioned ids
    # Schedule state per agent: last_start/last_end (UTC ISO), sleep_until, wakes_by_date {business date: n}
    schedule: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Settled spend, so daily caps hold across continued/resumed runs.
    spend_day: dict[str, float] = field(default_factory=dict)
    spend_agent_day: dict[str, dict[str, float]] = field(default_factory=dict)  # agent -> day -> usd
    claims: dict[str, dict[str, Any]] = field(default_factory=dict)  # claim_id -> claim record
    worklog: dict[str, dict[str, Any]] = field(default_factory=dict)  # W<n> -> entry
    toolkit: dict[str, dict[str, Any]] = field(default_factory=dict)  # T<n> -> item
    files: dict[str, dict[str, Any]] = field(default_factory=dict)  # "<workspace>/<path>" -> latest version
    subagents: dict[str, dict[str, Any]] = field(default_factory=dict)  # "<parent>.sub<n>" -> record
    questions: dict[str, dict[str, Any]] = field(default_factory=dict)  # Q<n> -> question to Alex
    proposals: dict[str, dict[str, Any]] = field(default_factory=dict)  # P<n> -> proposal to Alex
    wake_seq: dict[str, int] = field(default_factory=dict)  # agent -> seq of its latest wake_started
    spend_run: float = 0.0  # settled spend of this run (plus the interrupted run's, after a resume)
    last_seq: int = 0

    def _sched(self, agent_id: str) -> dict[str, Any]:
        return self.schedule.setdefault(agent_id, {"last_start": None, "last_end": None, "sleep_until": None,
                                                   "wakes_by_date": {}})

    def apply(self, ev: Event) -> None:
        self.last_seq = ev.seq
        p = ev.payload
        if ev.type == "state_import":
            self._import(p["state"], ev.seq, p.get("mode"))
        elif ev.type == "wake_started":
            s = self._sched(ev.agent_id)
            s["last_start"], s["sleep_until"] = p["wake_time"], None
            self.wake_seq[ev.agent_id] = ev.seq
            day = ev.business_ts[:10]
            s["wakes_by_date"][day] = s["wakes_by_date"].get(day, 0) + 1
        elif ev.type == "wake_ended":
            self._sched(ev.agent_id)["last_end"] = ev.wall_ts
        elif ev.type == "budget_settle":
            self.spend_day[p["day"]] = self.spend_day.get(p["day"], 0.0) + p["usd"]
            self.spend_run += p["usd"]
            if ev.agent_id is not None:
                per = self.spend_agent_day.setdefault(ev.agent_id, {})
                per[p["day"]] = per.get(p["day"], 0.0) + p["usd"]
        elif ev.type == "claim_made":
            self.claims[p["claim_id"]] = {**{k: p[k] for k in ("claim_id", "kind", "key", "norm_key", "scope",
                                                               "owner", "expires_at")},
                                          "created_ts": ev.business_ts, "status": "active", "outcome": None}
        elif ev.type == "claim_renewed":
            self.claims[p["claim_id"]]["expires_at"] = p["expires_at"]
        elif ev.type in ("claim_released", "claim_expired"):
            c = self.claims[p["claim_id"]]
            c["status"] = "released" if ev.type == "claim_released" else "expired"
            c["outcome"] = p.get("outcome")
        elif ev.type == "work_logged":
            self.worklog[p["entry_id"]] = {**{k: p[k] for k in ("entry_id", "title", "tried", "result", "status",
                                                                "links", "evidence")},
                                           "author": ev.agent_id, "business_ts": ev.business_ts, "updates": []}
        elif ev.type == "work_updated":
            e = self.worklog[p["entry_id"]]
            e["status"] = p["status"]
            e["updates"].append({"by": ev.agent_id, "note": p["note"], "status": p["status"],
                                 "business_ts": ev.business_ts})
        elif ev.type == "subagent_spawned":
            self.subagents[p["subagent_id"]] = {**{k: p[k] for k in ("subagent_id", "parent", "task", "tools",
                                                                    "budget_usd")},
                                                "status": "running", "result_text": None, "cost_usd": 0.0,
                                                "verdict": None, "review_notes": None}
        elif ev.type == "subagent_finished":
            s = self.subagents[p["subagent_id"]]
            s.update(status=p["status"], result_text=p["result_text"], cost_usd=p["cost_usd"],
                     result_event_id=ev.event_id)
        elif ev.type == "subagent_reviewed":
            self.subagents[p["subagent_id"]].update(verdict=p["verdict"], review_notes=p["notes"])
        elif ev.type == "alex_question":
            self.questions[p["question_id"]] = {"question_id": p["question_id"], "agent": ev.agent_id,
                                                "question": p["question"], "context": p["context"],
                                                "status": "open", "answer": None, "business_ts": ev.business_ts}
        elif ev.type == "proposal":
            self.proposals[p["proposal_id"]] = {"proposal_id": p["proposal_id"], "agent": ev.agent_id,
                                                "text": p["text"], "business_ts": ev.business_ts}
        elif ev.type == "toolkit_added":
            self.toolkit[p["item_id"]] = {**{k: p[k] for k in ("item_id", "name", "note", "file")},
                                          "author": ev.agent_id, "business_ts": ev.business_ts}
        elif ev.type == "file_written":
            self.files[f"{p['workspace']}/{p['path']}"] = {k: p[k] for k in ("workspace", "path", "sha", "chars",
                                                                              "version")} | {"author": ev.agent_id}
        if ev.type == "tool_call" and p["name"] == "sleep_until" and not p["is_error"]:
            self._sched(ev.agent_id)["sleep_until"] = p["detail"]["effective"]
        if ev.type == "memory_op":
            blocks = self.memory.setdefault(ev.agent_id, {})
            if p["op"] == "delete":
                blocks.pop(p["block"], None)
            else:
                blocks[p["block"]] = MemoryBlock(p["content"], p["version"], ev.event_id)
        elif ev.type == "message":
            self.channel.append(ChannelMessage(ev.event_id, ev.seq, p["sender"], p["sender_kind"], p["text"],
                                               ev.business_ts, p["visible_to"], p.get("channel", "team"),
                                               p.get("to")))
            self.mentions[ev.event_id] = list(p.get("mentions", []))
            if p.get("answers") in self.questions:
                self.questions[p["answers"]].update(status="answered", answer=p["text"])
        elif ev.type == "tool_call":
            self.actions.setdefault(ev.agent_id, []).append(ActionRecord(
                ev.event_id, ev.seq, ev.wake_id, ev.business_ts, p["name"], p["args"],
                p["digest"], p["is_error"]))

    # -- carrying state into a continued run ----------------------------------

    def export(self, *, reset_memory: set[str] = frozenset(), channel_keep: int = 200,
               actions_keep: int = 200) -> dict[str, Any]:
        """Everything a continued run inherits. Agents in reset_memory lose their memory blocks
        and action history (their identity, claims and the shared channel remain)."""
        return {
            "memory": {a: {k: {"content": b.content, "version": b.version, "event_id": b.event_id}
                           for k, b in sorted(blocks.items())}
                       for a, blocks in sorted(self.memory.items()) if a not in reset_memory},
            "channel": [{"event_id": m.event_id, "sender": m.sender, "sender_kind": m.sender_kind, "text": m.text,
                         "business_ts": m.business_ts, "visible_to": m.visible_to, "channel": m.channel,
                         "to": m.to, "mentions": self.mentions.get(m.event_id, [])}
                        for m in self.channel[-channel_keep:]],
            "actions": {a: [{"event_id": r.event_id, "wake_id": r.wake_id, "business_ts": r.business_ts,
                             "tool": r.tool, "args": r.args, "result_preview": r.result_preview,
                             "is_error": r.is_error} for r in recs[-actions_keep:]]
                        for a, recs in sorted(self.actions.items()) if a not in reset_memory},
            "schedule": {a: s for a, s in sorted(self.schedule.items())},
            "spend_day": dict(sorted(self.spend_day.items())),
            "spend_agent_day": {a: dict(sorted(d.items())) for a, d in sorted(self.spend_agent_day.items())},
            "claims": {cid: dict(c) for cid, c in self.claims.items()},
            "worklog": {k: dict(v) for k, v in self.worklog.items()},
            "toolkit": {k: dict(v) for k, v in self.toolkit.items()},
            "files": {k: dict(v) for k, v in self.files.items()},
            "questions": {k: dict(v) for k, v in self.questions.items()},
            "proposals": {k: dict(v) for k, v in self.proposals.items()},
            "subagents": {k: dict(v) | ({"status": "lost_at_handover"} if v["status"] == "running" else {})
                          for k, v in self.subagents.items()},
            "pending": self.pending_items(),
            "spend_run": round(self.spend_run, 8),
        }

    def pending_items(self) -> dict[str, list[str]]:
        """Messages addressed to each agent (mention or DM) that arrived after its latest wake started."""
        out: dict[str, list[str]] = {}
        for m in self.channel:
            # For imported messages only the source run's record of what was pending counts.
            for a in ([] if m.imported else self.mentions.get(m.event_id, [])):
                if a != m.sender and m.seq > self.wake_seq.get(a, 0):
                    out.setdefault(a, []).append(m.event_id)
            for a in m.pending_for:  # still pending from an earlier hand-over
                if m.seq >= self.wake_seq.get(a, 0) and m.event_id not in out.get(a, []):
                    out.setdefault(a, []).append(m.event_id)
        return out

    def _import(self, st: dict[str, Any], seq: int, mode: str | None = None) -> None:
        # Imported items take the import event's seq: they all predate this run.
        for a, blocks in st["memory"].items():
            self.memory[a] = {k: MemoryBlock(b["content"], b["version"], b["event_id"]) for k, b in blocks.items()}
        pending = st.get("pending", {})
        for m in st["channel"]:
            waiting = tuple(sorted(a for a, ids in pending.items() if m["event_id"] in ids))
            self.channel.append(ChannelMessage(m["event_id"], seq, m["sender"], m["sender_kind"], m["text"],
                                               m["business_ts"], m["visible_to"], m.get("channel", "team"),
                                               m.get("to"), waiting, True))
            self.mentions[m["event_id"]] = list(m["mentions"])
        for a, recs in st["actions"].items():
            self.actions[a] = [ActionRecord(r["event_id"], seq, r["wake_id"], r["business_ts"], r["tool"], r["args"],
                                            r["result_preview"], r["is_error"]) for r in recs]
        for a, s in st["schedule"].items():
            self.schedule[a] = {**s, "wakes_by_date": dict(s["wakes_by_date"])}
        for d, v in st["spend_day"].items():
            self.spend_day[d] = self.spend_day.get(d, 0.0) + v
        for a, days in st["spend_agent_day"].items():
            per = self.spend_agent_day.setdefault(a, {})
            for d, v in days.items():
                per[d] = per.get(d, 0.0) + v
        if mode == "resume":  # a resumed run is the same logical run: its run-cap spend continues
            self.spend_run += st.get("spend_run", 0.0)
        for cid, c in st.get("claims", {}).items():
            self.claims[cid] = dict(c)
        for k in ("worklog", "toolkit", "files", "questions", "proposals", "subagents"):
            getattr(self, k).update({i: dict(v) for i, v in st.get(k, {}).items()})

    @classmethod
    def from_events(cls, events: list[Event]) -> "HarnessState":
        st = cls()
        for ev in events:
            st.apply(ev)
        return st

    # -- views ---------------------------------------------------------------

    def memory_of(self, agent_id: str) -> dict[str, MemoryBlock]:
        return self.memory.get(agent_id, {})

    def visible_channel(self, agent_id: str, limit: int) -> list[ChannelMessage]:
        """Team-channel messages this agent can see (the router set visible_to)."""
        msgs = [m for m in self.channel if m.channel == "team" and (agent_id in m.visible_to or "*" in m.visible_to)]
        return msgs[-limit:] if limit else []

    def active_claims(self) -> list[dict[str, Any]]:
        return [c for c in self.claims.values() if c["status"] == "active"]

    def visible_dms(self, agent_id: str, limit: int) -> list[ChannelMessage]:
        msgs = [m for m in self.channel if m.channel == "dm" and agent_id in (m.sender, m.to)]
        return msgs[-limit:] if limit else []

    def agent_hash(self, agent_id: str) -> str:
        """Hash of the harness state relevant to one agent (for before/after on tool calls)."""
        return hash_obj({
            "memory": {k: [b.version, b.content] for k, b in sorted(self.memory_of(agent_id).items())},
            "channel_len": len(self.channel),
            "channel_last": self.channel[-1].event_id if self.channel else None,
        })
