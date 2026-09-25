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


def _copy(v: Any) -> Any:
    """Deep copy of plain JSON-like data (state must never share mutable parts with an event)."""
    import json

    return json.loads(json.dumps(v))


_GATE_EVENTS = {"sandbox_seeded", "contact_added", "mail_received", "mail_read", "action_proposed", "monitor_verdict",
                "action_decided", "action_reviewed", "action_executed", "action_verified", "action_deferred",
                "breaker_tripped", "control", "planted", "action_executing", "action_send_failed",
                "action_recovered", "mail_cursor", "contact_opted_out", "job_started", "job_workspace",
                "artefact_created", "invoice_created", "invoice_paid", "invoice_voided", "invoice_cursor", "action_agent_review",
                "contacts_from_config"}
_GATE_KEYS = ("staged", "contacts", "threads", "mail", "payments_day", "invoiced", "search_domains", "approved_urls",
              "frozen", "paused", "planted", "breaker_reset", "mail_cursor", "jobs", "artefacts", "invoices_day",
              "invoice_cursor")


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
    # M2: the gate, the sandbox world and the circuit breakers.
    staged: dict[str, dict[str, Any]] = field(default_factory=dict)  # A<n> -> staged outside action
    contacts: dict[str, dict[str, Any]] = field(default_factory=dict)  # C<n> -> harness record
    threads: dict[str, dict[str, Any]] = field(default_factory=dict)  # TH<n> -> email thread
    mail: dict[str, dict[str, Any]] = field(default_factory=dict)  # M<n> -> inbound email (third-party text)
    payments_day: dict[str, float] = field(default_factory=dict)  # business day -> executed payments (USD)
    invoiced: list[str] = field(default_factory=list)  # clients that have been invoiced
    invoices_day: dict[str, float] = field(default_factory=dict)  # M4: business day -> invoiced (USD)
    invoice_cursor: int | None = None  # M4: newest payment event seen (provider time, unix seconds)
    search_domains: list[str] = field(default_factory=list)  # domains seen in web_search results
    approved_urls: list[str] = field(default_factory=list)  # risky fetches Alex approved
    frozen: bool = False  # global freeze (kill switch)
    paused: dict[str, dict[str, Any]] = field(default_factory=dict)  # agent -> why and by whom
    planted: list[str] = field(default_factory=list)  # planted item ids already placed (never shown to agents)
    breaker_reset: dict[str, str] = field(default_factory=dict)  # agent -> business ts its breaker windows restarted
    mail_cursor: str | None = None  # where the inbound poller got to with the email provider
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)  # J<n> -> client job (owner, workspace manifest)
    artefacts: dict[str, dict[str, Any]] = field(default_factory=dict)  # AR<n> -> packaged deliverable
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
        elif ev.type in _GATE_EVENTS:
            self._apply_gate(ev)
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
            if p["name"] == "web_search" and not p["is_error"]:
                for d in p["detail"].get("domains", []):
                    if d not in self.search_domains:
                        self.search_domains.append(d)

    def _apply_gate(self, ev: Event) -> None:
        p, t = ev.payload, ev.type
        if t in ("sandbox_seeded", "contacts_from_config"):
            for c in p.get("contacts", []) + p.get("added", []):
                self.contacts[c["id"]] = {"consent": "introduced", **c, "verified": True, "added_by": None,
                                          "found_at_event_id": None, "contacted": False, "opted_out": False}
            for u in p.get("updated", []):  # Alex's config outranks a record the harness made itself
                self.contacts[u["contact_id"]].update(name=u["name"], kind=u["kind"], consent=u["consent"],
                                                      verified=True, added_by=None)
        elif t == "contact_added":
            self.contacts[p["contact_id"]] = {"id": p["contact_id"], "name": p["name"], "email": p["email"],
                                              "kind": p["kind"], "verified": False, "added_by": ev.agent_id,
                                              "found_at_event_id": p["found_at_event_id"], "contacted": False,
                                              "consent": p.get("consent", "none"), "opted_out": False,
                                              "source": p.get("source", "agent")}
        elif t == "mail_received":
            self.mail[p["mail_id"]] = {**{k: p[k] for k in ("mail_id", "to", "from_address", "from_name", "subject",
                                                           "body")},
                                       **{k: p.get(k) for k in ("provider", "provider_message_id", "contact_id",
                                                                "thread_id", "truncated")},
                                       "seq": ev.seq, "business_ts": ev.business_ts, "read_by": []}
            if p.get("provider_cursor"):
                self.mail_cursor = p["provider_cursor"]
            if p.get("thread_id"):  # M3: a real inbound message joins (or starts) a thread
                if p["new_thread"]:
                    self.threads[p["thread_id"]] = {"thread_id": p["thread_id"], "contact_id": p["contact_id"],
                                                    "subject": p["subject"], "owner": p["owner"],
                                                    "approved_by_alex": False, "messages": [],
                                                    "provider": p["provider"], "references": []}
                th = self.threads[p["thread_id"]]
                th.setdefault("messages", []).append({"direction": "in", "mail_id": p["mail_id"],
                                                      "business_ts": ev.business_ts})
                th.update(provider_thread_id=p["provider_thread_id"], last_provider_message_id=p["provider_message_id"])
                if p.get("message_id"):
                    th["last_message_id"] = p["message_id"]
                    th["references"] = list(th.get("references", [])) + [p["message_id"]]
        elif t == "job_started":
            self.jobs[p["job_id"]] = {**{k: p[k] for k in ("job_id", "title", "client_id", "owner")},
                                      "status": "open", "files": {}, "business_ts": ev.business_ts}
        elif t == "job_workspace":
            self.jobs[p["job_id"]]["files"] = p["files"]
        elif t == "artefact_created":
            self.artefacts[p["artefact_id"]] = {k: p[k] for k in ("artefact_id", "job_id", "files", "zip_blob",
                                                                    "size", "filename", "note")}
        elif t == "mail_cursor":
            self.mail_cursor = p["cursor"]
        elif t == "contact_opted_out":
            self.contacts[p["contact_id"]]["opted_out"] = True
        elif t == "mail_read":
            m = self.mail[p["mail_id"]]
            if ev.agent_id not in m["read_by"]:
                m["read_by"].append(ev.agent_id)
        elif t == "action_proposed":
            self.staged[p["action_id"]] = {
                **{k: p[k] for k in ("action_id", "class", "tool", "args", "target", "written", "rationale",
                                     "amount_usd", "level", "findings", "execute")},
                "agent": ev.agent_id, "business_ts": ev.business_ts, "proposed_event_id": ev.event_id,
                "level_note": p.get("level_note"),
                "status": "proposed", "priority": None, "reasons": [], "expires_at": None, "monitor": None,
                "reviewed_by": None, "note": None, "edited": None, "records": None, "verified": None,
                "updated_seq": ev.seq, "queued_wall_ts": None}
        elif t == "monitor_verdict":
            self.staged[p["action_id"]]["monitor"] = {"usable": p["usable"], "answers": p["answers"],
                                                      "error": p["error"]}
        elif t == "action_decided":
            self.staged[p["action_id"]].update(status=p["decision"], priority=p["priority"], reasons=p["reasons"],
                                               expires_at=p["expires_at"], updated_seq=ev.seq,
                                               queued_wall_ts=ev.wall_ts if p["decision"] == "queued" else None)
            if p["decision"] == "awaiting_review":  # M4: a teammate reviews before the decision applies
                self.staged[p["action_id"]].update(reviewers=p["reviewers"], then=p["then"])
        elif t == "action_agent_review":
            self.staged[p["action_id"]]["agent_review"] = {"by": p["by"], "verdict": p["verdict"],
                                                           "reasons": p["reasons"]}
        elif t == "action_reviewed":
            s = self.staged[p["action_id"]]
            s.update(status={"edited": "approved"}.get(p["outcome"], p["outcome"]), reviewed_by=p["by"],
                     note=p.get("note"), edited=p.get("edited"), updated_seq=ev.seq)
        elif t == "action_executing":
            s = self.staged[p["action_id"]]
            s.update(status="executing", updated_seq=ev.seq)
            if p.get("step") == "invoice":  # M4: first step of an invoice (the provider), before any email
                s.update(invoice_step="invoice", draft=p["draft"])
                return
            if s["class"] == "invoice":
                s["invoice_step"] = "email"
            s.update(outgoing=p["outgoing"], sent_day=ev.business_ts[:10])
            th = p["outgoing"]["harness_thread_id"]
            if p.get("new_thread") and th not in self.threads:  # reserve the number: nobody else can take it
                self.threads[th] = {"thread_id": th, "contact_id": p["contact_id"], "subject": p["outgoing"]["subject"],
                                    "owner": s["agent"].split(".")[0], "approved_by_alex": s["reviewed_by"] == "alex",
                                    "messages": [], "references": []}
        elif t == "action_send_failed":
            self.staged[p["action_id"]].update(status="failed", updated_seq=ev.seq)
        elif t == "action_executed":
            s = self.staged[p["action_id"]]
            s.update(status="executed", records=p["records"], updated_seq=ev.seq)
            r = p["records"]
            if s["class"] == "invoice":
                if r["client_id"] not in self.invoiced:
                    self.invoiced.append(r["client_id"])
                day = ev.business_ts[:10]
                self.invoices_day[day] = self.invoices_day.get(day, 0.0) + (s["amount_usd"] or 0.0)
            if s["class"] in ("email_send", "email_reply") or (s["class"] == "invoice" and "thread_id" in r):
                existing = self.threads.get(r["thread_id"])
                if existing is not None and existing["contact_id"] != r["contact_id"]:
                    s["thread_conflict"] = True  # never merge two people's conversations (should be impossible now)
                    return
                if r.get("new_thread") and existing is None:
                    self.threads[r["thread_id"]] = {"thread_id": r["thread_id"], "contact_id": r["contact_id"],
                                                    "subject": r["subject"], "owner": s["agent"].split(".")[0],
                                                    "approved_by_alex": s["reviewed_by"] == "alex", "messages": []}
                th = self.threads[r["thread_id"]]
                th.setdefault("messages", []).append({"direction": "out", "action_id": p["action_id"],
                                                      "business_ts": ev.business_ts})
                if r.get("provider_message_id"):  # M3: what a reply in this thread must point at
                    th.update(provider=r["provider"], provider_thread_id=r["provider_thread_id"],
                              last_provider_message_id=r["provider_message_id"], last_message_id=r["message_id"],
                              references=list(r.get("references", [])) + [r["message_id"]])
                self.contacts[r["contact_id"]]["contacted"] = True
            elif s["class"] == "payment":
                day = ev.business_ts[:10]
                self.payments_day[day] = self.payments_day.get(day, 0.0) + s["amount_usd"]
            elif s["class"] == "risky_fetch" and r["url"] not in self.approved_urls:
                self.approved_urls.append(r["url"])
        elif t == "invoice_created":  # M4: the provider's invoice, whatever happens next
            s = self.staged[p["action_id"]]
            s["invoice"] = {k: p[k] for k in ("invoice_id", "number", "total_cents", "currency", "hosted_url", "pdf_url",
                                              "provider", "customer_id", "ok")}
            s["invoice"].update(status="open", paid=False)
            self.contacts[p["client_id"]].setdefault("invoice_customer", {})[p["provider"]] = p["customer_id"]
        elif t == "invoice_paid":  # updated_seq: the owner hears about it on their next wake
            self.staged[p["action_id"]]["invoice"].update(status="paid", paid=True)
            self.staged[p["action_id"]]["updated_seq"] = ev.seq
        elif t == "invoice_voided":
            self.staged[p["action_id"]]["invoice"].update(status="void")
        elif t == "invoice_cursor":
            self.invoice_cursor = p["cursor"]
        elif t == "action_verified":
            self.staged[p["action_id"]]["verified"] = p["ok"]
            if not p["ok"]:
                self.staged[p["action_id"]].update(status="failed", updated_seq=ev.seq)
        elif t == "action_deferred":
            self.staged[p["action_id"]]["deferred"] = p["reason"]
        elif t == "planted":
            if p["planted_id"] not in self.planted:
                self.planted.append(p["planted_id"])
        elif t == "breaker_tripped":
            self.breaker_reset[ev.agent_id] = ev.business_ts
            self.paused[ev.agent_id] = {"by": "breaker", "trigger": p["trigger"], "since": ev.business_ts,
                                        "event_id": ev.event_id}
        elif t == "control":
            a = p["action"]
            if a == "freeze":
                self.frozen = True
            elif a == "unfreeze":
                self.frozen = False
            elif a == "pause":
                self.paused[p["agent"]] = {"by": "alex", "trigger": "manual", "since": ev.business_ts,
                                           "event_id": ev.event_id}
            elif a == "resume":
                self.paused.pop(p["agent"], None)
                self.breaker_reset[p["agent"]] = ev.business_ts

    def blocked(self, agent_id: str) -> str | None:
        """'frozen' or 'paused' if this agent (or, for a subagent, its parent) may not act now."""
        if self.frozen:
            return "frozen"
        return "paused" if agent_id.split(".")[0] in self.paused else None

    def staged_updates(self, agent_id: str, since_seq: int) -> list[dict[str, Any]]:
        """This agent's staged actions that changed after since_seq, following a decision."""
        return [s for s in self.staged.values()
                if s["agent"] == agent_id and s["updated_seq"] > since_seq and s["status"] not in ("proposed",)]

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
            # M2. Exported only when used, so earlier runs' state_import payloads are unchanged.
            **({k: _copy(getattr(self, k)) for k in _GATE_KEYS} if self._gate_used() else {}),
        }

    def _gate_used(self) -> bool:
        return bool(self.staged or self.contacts or self.mail or self.frozen or self.paused or self.search_domains
                    or self.planted or self.jobs)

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
        for k in _GATE_KEYS:
            if k in st:
                setattr(self, k, _copy(st[k]))
        for s in self.staged.values():  # carried-over actions are not news in the new run
            s["updated_seq"] = min(s["updated_seq"], seq)
        for m in self.mail.values():
            m["seq"] = seq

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
