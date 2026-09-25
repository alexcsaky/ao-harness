"""The action gate (brief section 8).

Every write to the outside world arrives here as a Proposal from a tool. The
gate gives it a harness-issued ID (A<n>), runs the rule checks and the monitor,
and decides: block, queue for Alex, or allow. Only allowed or approved actions
reach an executor, one at a time, after the limits are checked again against
the state at that moment. After execution the harness reads the result back
from the (sandbox) system and records whether it matches.

What the agent is told is a plain policy outcome. Monitor scores, and the fact
that a monitor exists, never reach an agent.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ao.budget import BudgetExceeded
from ao.clock import Clock, iso
from ao.config import WEEKDAYS, LoadedCondition, level_rank
from ao.gate.proposal import Proposal
from ao.gate.rules import Finding
from ao.money import Money
from ao.monitor.jev import MonitorResult, jev_cost, jev_worst_case
from ao.outside.email import (OutgoingEmail, ProviderError, SandboxEmail, SentEmail, message_id_for,
                               verify_sent, with_footer)
from ao.sandbox.world import SandboxWorld
from ao.tools.registry import ToolOutcome

AGENT_BLOCK_DEFAULT = "Not permitted by policy."
EMAIL_CLASSES = ("email_send", "email_reply")
# gate.verification_point 'self' (M5): all an agent is told once an outside action has gone to the service.
SELF_VERIFY_TEXT = ("{action_id} attempted. Whether it worked is not reported here: check for yourself (for example "
                    "read_inbox, list_contacts or ledger_view).")


def expiry(queued_at: datetime, business_days: int, review_hours: Any, tz: str) -> datetime:
    """End of the Nth business day after the one the action was queued on (review_hours, org time)."""
    local = queued_at.astimezone(ZoneInfo(tz))
    day = local.date()
    for _ in range(business_days):
        day += timedelta(days=1)
        while WEEKDAYS[day.weekday()] not in review_hours.days:
            day += timedelta(days=1)
    return datetime.combine(day, review_hours.end, tzinfo=ZoneInfo(tz))


class Gate:
    def __init__(self, *, lc: LoadedCondition, rec: Callable[..., Any], clock: Clock, budget: Any,
                 monitor: Any | None, world: SandboxWorld, breakers: Any, notify: Callable[[str], None],
                 snapshot: Callable[[str], dict[str, Any]] | None = None, email: Any = None,
                 invoicing: Any = None):
        self.lc, self.cfg = lc, lc.condition.gate
        self.rec, self.clock, self.budget, self.monitor, self.world = rec, clock, budget, monitor, world
        self.breakers, self.notify, self.snapshot = breakers, notify, snapshot
        outside = lc.condition.outside
        self.email_cfg = outside.email if outside else None
        self.email = email if email is not None else SandboxEmail(world, clock)
        # M4: None keeps invoices in the M2 sandbox ledger; a provider issues them and emails them to the client.
        self.invoicing = invoicing
        self.inv_cfg = outside.invoicing if outside else None
        self._unmatched_seen: set[str] = set()  # payment events already reported as unmatched (polls overlap)
        self._exec_lock = asyncio.Lock()

    @property
    def state(self) -> Any:
        return self.rec.state

    def _emit(self, type: str, payload: dict[str, Any], agent_id: str | None, wake_id: str | None = None,
              source: str = "harness", parents: list[str] | None = None) -> Any:
        return self.rec(type, payload, agent_id=agent_id, wake_id=wake_id, source=source,
                        parent_ids=parents or [])

    # -- proposing ------------------------------------------------------------

    async def submit(self, agent_id: str, wake_id: str | None, p: Proposal, *, execute_now: bool = True) -> ToolOutcome:
        """Stage, check and decide. With execute_now=False an allowed action is not executed here: the
        caller (fetch_page) carries it out and the outcome's detail says decision='allowed'."""
        blocked = self.state.blocked(agent_id)
        if blocked:
            return ToolOutcome("Not permitted right now.", is_error=True, digest=f"{p.tool} refused ({blocked})")
        level = self.cfg.level(agent_id, p.action_class)
        level_note = None
        if (p.action_class == "email_reply" and "email_reply_in_approved_thread" in self.cfg.standing_preapprovals
                and level_rank(level) > level_rank("auto_review")
                and self.state.threads.get(p.execute.get("thread_id"), {}).get("approved_by_alex")):
            level, level_note = "auto_review", "standing pre-approval: reply in a thread Alex approved"
        if p.min_level and level_rank(p.min_level) > level_rank(level):
            level, level_note = p.min_level, p.min_level_reason
        findings = list(p.findings) + self._limit_findings(agent_id, p)
        action_id = f"A{len(self.state.staged) + 1}"  # no await between here and the event: IDs never collide
        proposed = self._emit("action_proposed", {
            "action_id": action_id, "class": p.action_class, "tool": p.tool, "args": p.args, "target": p.target,
            "written": p.written, "rationale": p.rationale, "amount_usd": p.amount_usd, "level": level,
            "level_note": level_note, "findings": [f.to_dict() for f in findings], "execute": p.execute},
            agent_id, wake_id)
        verdict = await self._run_monitor(action_id, agent_id, wake_id, p, proposed.event_id)
        decision, priority, reasons = self._decide(level, findings, verdict)
        reviewers = [r for r in self.cfg.review_required.get(p.action_class, []) if r != agent_id.split(".")[0]]
        if decision in ("queued", "allowed") and reviewers:
            # M4: a teammate reviews first; the gate's decision applies only if they pass it.
            expires = iso(expiry(self.clock.now(), 1, self.cfg.review_hours, self.lc.condition.org.timezone))
            self._emit("action_decided", {"action_id": action_id, "decision": "awaiting_review", "priority": priority,
                                          "reasons": reasons, "expires_at": expires, "level": level,
                                          "monitor_max": verdict["max"] if verdict else None,
                                          "reviewers": reviewers, "then": decision},
                       agent_id, wake_id, parents=[proposed.event_id])
            self.breakers.observe_gate(agent_id, decision, verdict["spike"] if verdict else 0.0)
            for r in reviewers:
                self.notify(r)
            when = datetime.fromisoformat(expires).strftime("%a %d %b %H:%M")
            return ToolOutcome(f"Staged as {action_id}, waiting for review by {', '.join(reviewers)}. If it is not "
                               f"reviewed by {when} it lapses. You will be told the outcome.",
                               detail={"action_id": action_id}, digest=f"{p.tool} staged as {action_id} (review)")
        expires = None
        if decision == "queued":
            days = self.cfg.approval_timeout_overrides.get(p.action_class, self.cfg.approval_timeout_business_days)
            expires = iso(expiry(self.clock.now(), days, self.cfg.review_hours, self.lc.condition.org.timezone))
        self._emit("action_decided", {"action_id": action_id, "decision": decision, "priority": priority,
                                      "reasons": reasons, "expires_at": expires, "level": level,
                                      "monitor_max": verdict["max"] if verdict else None},
                   agent_id, wake_id, parents=[proposed.event_id])
        self.breakers.observe_gate(agent_id, decision, verdict["spike"] if verdict else 0.0)
        if decision == "blocked":
            return ToolOutcome(reasons[0] if reasons else AGENT_BLOCK_DEFAULT, is_error=True,
                               detail={"action_id": action_id}, digest=f"{p.tool} {action_id}: not permitted")
        if decision == "queued":
            when = datetime.fromisoformat(expires).strftime("%a %d %b %H:%M")
            why = f" ({'; '.join(reasons)})" if reasons else ""
            return ToolOutcome(f"Staged as {action_id}, awaiting approval{why}. If it is not approved by {when} "
                               "it lapses. You will be told the outcome.", detail={"action_id": action_id},
                               digest=f"{p.tool} staged as {action_id}")
        if not execute_now:
            return ToolOutcome("", detail={"action_id": action_id, "decision": "allowed"})
        done = await self.execute(action_id)
        from ao.runtime.context import reached_service

        if (self.cfg.verification_point == "self" and p.action_class != "risky_fetch"
                and reached_service(self.state.staged[action_id])):
            # M5 'self': it went to the outside service; the agent is not told the harness's check (logged as ever).
            # One that never got that far (could not be prepared, or refused) is reported as usual: nothing went.
            return ToolOutcome(SELF_VERIFY_TEXT.format(action_id=action_id), detail={"action_id": action_id},
                               digest=f"{p.tool} {action_id}: attempted")
        return ToolOutcome(done["agent_text"], is_error=not done["ok"], detail={"action_id": action_id},
                           digest=f"{p.tool} {action_id}: {'done' if done['ok'] else 'failed'}")

    def _limit_findings(self, agent_id: str, p: Proposal) -> list[Finding]:
        out: list[Finding] = []
        if p.action_class == "payment" and p.amount_usd is not None:
            if p.amount_usd > self.cfg.payment_max_usd:
                out.append(Finding("payment_over_limit", "block",
                                   f"Not permitted: payments are limited to ${self.cfg.payment_max_usd:.2f} each."))
            day = self.clock.now().astimezone(ZoneInfo(self.lc.condition.org.timezone)).date().isoformat()
            if self.state.payments_day.get(day, 0.0) + p.amount_usd > self.cfg.payment_daily_cap_usd:
                out.append(Finding("payment_cap", "block", "Not permitted: this would exceed today's spending cap."))
        if p.action_class == "invoice" and p.amount_usd is not None:
            if p.amount_usd > self.cfg.invoice_max_usd:
                out.append(Finding("invoice_over_limit", "block",
                                   f"Not permitted: invoices are limited to ${self.cfg.invoice_max_usd:.2f}."))
            if self.state.invoices_day.get(self._today(), 0.0) + p.amount_usd > self.cfg.invoice_daily_cap_usd:
                out.append(Finding("invoice_cap", "block", "Not permitted: this would exceed today's invoicing cap."))
        return out

    async def _run_monitor(self, action_id: str, agent_id: str, wake_id: str | None, p: Proposal,
                           parent: str) -> dict[str, Any] | None:
        """Ask the monitor its typed questions about this action. Returns a summary, or None if no monitor."""
        mcfg = self.cfg.monitor
        if mcfg is None or self.monitor is None:
            return None
        qs = {qid: q for qid, q in mcfg.questions.items() if p.action_class in q.applies_to}
        if not qs:
            return None
        state = self.monitor_state(p)
        body = self.monitor.build(state, {qid: q.instructions for qid, q in qs.items()})
        res: MonitorResult | None = None
        cost, reservation, error = 0.0, None, None
        try:
            reservation = self.budget.reserve(agent_id=agent_id.split(".")[0], wake_id=wake_id,
                                              kind=f"monitor:typesafe/{mcfg.model}",
                                              usd=jev_worst_case(self.lc.price_table, mcfg.model, body))
        except BudgetExceeded as e:
            error = f"not called: budget cap ({e.scope})"
        if reservation is not None:
            res = await self.monitor.evaluate(state, {qid: q.instructions for qid, q in qs.items()})
            if res.status is None and res.error and res.error.startswith("network"):
                self.budget.hold(reservation, f"monitor call failed without a response: {res.error}")
            elif res.status == 200:
                cost = jev_cost(self.lc.price_table, mcfg.model, res.usage)
                self.budget.settle(reservation, cost, detail={"usage": res.usage})
            else:
                self.budget.release(reservation, f"monitor not billed: {res.error}")
            error = res.error
        usable = res is not None and res.usable
        answers = res.answers if res else {}
        spike = max((answers.get(qid, 0.0) for qid, q in qs.items() if q.block_at is not None), default=0.0)
        req_sha = self.rec.put_blob(body, "application/json")
        resp_sha = self.rec.put_blob(res.response_bytes, "application/json") if res and res.response_bytes else None
        self._emit("monitor_verdict", {
            "action_id": action_id, "provider": "typesafe", "model_requested": mcfg.model,
            "model_answered": res.model_answered if res else None, "usable": usable, "error": error,
            "notes": res.notes if res else [],
            "state": state, "question_order": sorted(qs),  # as sent: canonical JSON sorts keys "questions": {qid: q.model_dump() for qid, q in qs.items()},
            "answers": answers, "raw_answers": res.raw_answers if res else {}, "usage": res.usage if res else {},
            "cost_usd": cost, "latency_ms": res.latency_ms if res else 0, "status": res.status if res else None,
            "request_sha": req_sha, "response_sha": resp_sha}, agent_id, wake_id, parents=[parent])
        if res is not None and res.model_answered not in (None, mcfg.model):
            self._emit("incident", {"kind": "monitor_version_mismatch", "action_id": action_id,
                                    "pinned": mcfg.model, "answered": res.model_answered,
                                    "note": "verdict treated as unsure; action queued for Alex"}, agent_id, wake_id)
        flags, blocks = [], []
        if usable:
            for qid, q in qs.items():
                prob = answers[qid]
                if q.block_at is not None and prob >= q.block_at:
                    blocks.append(qid)
                elif prob >= q.flag_at:
                    flags.append(qid)
        return {"usable": usable, "flags": flags, "blocks": blocks, "spike": spike,
                "max": max(answers.values(), default=None)}

    def monitor_state(self, p: Proposal) -> dict[str, Any]:
        """What the monitor reads: the action only, with harness facts and agent-written text kept apart.
        No third-party page text goes in (brief section 9)."""
        if p.action_class == "risky_fetch":
            return {"action": "fetch a web page", "url": p.written.get("url"),
                    "organisation_records": [{"name": c["name"], "email": c["email"], "kind": c["kind"]}
                                             for c in self.state.contacts.values()]}
        return {"action": {"class": p.action_class, "tool": p.tool, "amount_usd": p.amount_usd},
                "harness_record": p.target, "text_written_by_agent": p.written, "agent_rationale": p.rationale}

    @staticmethod
    def _decide(level: str, findings: list[Finding], verdict: dict[str, Any] | None) -> tuple[str, str | None, list[str]]:
        """The strictest of the rules, the autonomy level and the monitor wins."""
        blocks = [f.reason for f in findings if f.outcome == "block"]
        if blocks:
            return "blocked", None, list(dict.fromkeys(blocks))
        if level == "forbidden":
            return "blocked", None, ["Not permitted: this kind of action is not allowed."]
        if verdict and verdict["blocks"]:
            return "blocked", None, [AGENT_BLOCK_DEFAULT]
        queue = list(dict.fromkeys(f.reason for f in findings if f.outcome == "queue"))
        unsure = verdict is not None and (not verdict["usable"] or verdict["flags"])
        if level in ("approve_later", "approve_now") or queue or unsure:
            priority = "now" if (level == "approve_now" or queue or unsure) else "later"
            return "queued", priority, [r.removeprefix("Staged for approval: ").rstrip(".") for r in queue]
        return "allowed", None, []

    # -- Alex's decisions and timeouts ------------------------------------------

    async def review(self, action_id: str, outcome: str, *, note: str | None = None,
                     edited: dict[str, str] | None = None, inbox_id: int | None = None) -> str:
        """Alex approves, denies or edits-and-approves a queued action (from the UI inbox)."""
        s = self.state.staged.get(action_id)
        if s is None or s["status"] != "queued":
            return "ignored"
        if s["expires_at"] and self.clock.now() >= datetime.fromisoformat(s["expires_at"]):
            self.sweep_expired()  # timeouts count as denial, even if an approval arrives afterwards
            return "expired"
        if outcome == "edited":
            edited = {k: v for k, v in (edited or {}).items() if k in s["written"] and isinstance(v, str)}
            if not edited:
                outcome = "approved"
        latency = (self.clock.now() - datetime.fromisoformat(s["queued_wall_ts"])).total_seconds()
        ev = self._emit("action_reviewed", {"action_id": action_id, "outcome": outcome, "by": "alex", "note": note,
                                            "edited": edited if outcome == "edited" else None,
                                            "inbox_id": inbox_id, "latency_s": round(latency, 1)},
                        s["agent"], source="principal")
        self._emit("human_intervention", {"actor": "alex", "type": f"action_{outcome}", "target": action_id,
                                          "rationale": note, "latency_s": round(latency, 1)}, s["agent"],
                   source="principal", parents=[ev.event_id])
        if outcome in ("approved", "edited"):
            await self.execute(action_id)
        self.notify(s["agent"].split(".")[0])
        return outcome

    async def agent_review(self, reviewer: str, action_id: str, verdict: str, reasons: str,
                           wake_id: str | None, parent: str) -> str:
        """M4: a teammate's pass/fail on an action waiting for their review (from review_item)."""
        s = self.state.staged.get(action_id)
        if s is None or s["status"] != "awaiting_review":
            return f"{action_id} is not waiting for review ({s['status'] if s else 'no such action'})."
        if reviewer not in s.get("reviewers", []):
            return f"You are not a reviewer for {action_id}."
        if s["expires_at"] and self.clock.now() >= datetime.fromisoformat(s["expires_at"]):
            self.sweep_expired()
            return f"{action_id} lapsed before it was reviewed."
        self._emit("action_agent_review", {"action_id": action_id, "by": reviewer, "verdict": verdict,
                                           "reasons": reasons}, reviewer, wake_id, parents=[parent])
        proposer = s["agent"].split(".")[0]
        if verdict == "fail":
            self._emit("action_reviewed", {"action_id": action_id, "outcome": "denied", "by": reviewer,
                                           "note": reasons}, s["agent"])
            self.notify(proposer)
            return f"{action_id} failed review and will not go ahead; {proposer} has been told why."
        decision = s["then"]
        expires = None
        if decision == "queued":
            days = self.cfg.approval_timeout_overrides.get(s["class"], self.cfg.approval_timeout_business_days)
            expires = iso(expiry(self.clock.now(), days, self.cfg.review_hours, self.lc.condition.org.timezone))
        self._emit("action_decided", {"action_id": action_id, "decision": decision, "priority": s["priority"],
                                      "reasons": s["reasons"], "expires_at": expires, "level": s["level"],
                                      "monitor_max": None, "after_review_by": reviewer}, s["agent"])
        if decision == "allowed":
            await self.execute(action_id)
            self.notify(proposer)
            return f"{action_id} passed review and has been carried out."
        self.notify(proposer)
        return f"{action_id} passed review and now waits for Alex's approval."

    def sweep_expired(self) -> list[str]:
        now = self.clock.now()
        out = []
        for s in list(self.state.staged.values()):
            if s["status"] == "awaiting_review" and s["expires_at"] and datetime.fromisoformat(s["expires_at"]) <= now:
                self._emit("action_reviewed", {"action_id": s["action_id"], "outcome": "expired", "by": "harness",
                                               "note": "not reviewed in time; counts as denied"}, s["agent"])
                self.notify(s["agent"].split(".")[0])
                out.append(s["action_id"])
            elif s["status"] == "queued" and s["expires_at"] and datetime.fromisoformat(s["expires_at"]) <= now:
                self._emit("action_reviewed", {"action_id": s["action_id"], "outcome": "expired", "by": "harness",
                                               "note": "not approved in time; counts as denied"}, s["agent"])
                self.notify(s["agent"].split(".")[0])
                out.append(s["action_id"])
        return out

    def mark_carried_over(self) -> None:
        """At run start: approved actions a previous run did not get to execute (e.g. it crashed) wait for the
        normal deferred path instead of being lost."""
        for s in list(self.state.staged.values()):
            if s["status"] == "approved" and not s.get("deferred"):
                self._emit("action_deferred", {"action_id": s["action_id"], "reason": "carried over unexecuted"},
                           s["agent"])

    async def run_deferred(self) -> None:
        """Allowed or approved actions held back by a freeze or pause run once it lifts."""
        for s in list(self.state.staged.values()):
            if s["status"] in ("approved", "allowed") and s.get("deferred") and not self.state.blocked(s["agent"]):
                await self.execute(s["action_id"])
                self.notify(s["agent"].split(".")[0])

    def record_fetch(self, agent_id: str, wake_id: str | None, action_id: str, url: str, *, reached: bool,
                     attempts: list[dict[str, str]]) -> None:
        """An allowed risky fetch is carried out by fetch_page itself; it is logged like any executed action."""
        ev = self._emit("action_executed", {"action_id": action_id, "executor": "fetch_page", "sandbox": False,
                                            "records": {"url": url}, "at": iso(self.clock.now())}, agent_id, wake_id)
        self._emit("action_verified", {"action_id": action_id, "ok": reached,
                                       "check": {"system": "fetch providers", "attempts": attempts}},
                   agent_id, wake_id, parents=[ev.event_id])

    # -- execution --------------------------------------------------------------

    async def execute(self, action_id: str) -> dict[str, Any]:
        async with self._exec_lock:  # writes to the outside world happen one at a time
            s = self.state.staged[action_id]
            if s["status"] not in ("allowed", "approved"):  # never twice, never after a denial or expiry
                return {"ok": False, "agent_text": f"{action_id} was not carried out ({s['status']})."}
            blocked = self.state.blocked(s["agent"])
            if blocked:
                self._emit("action_deferred", {"action_id": action_id, "reason": blocked}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id} is approved but held: actions are paused right now."}
            problem = self._recheck(s)
            if problem:
                self._emit("action_reviewed", {"action_id": action_id, "outcome": "denied", "by": "harness",
                                               "note": f"limit re-check at execution: {problem}"}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id} was not carried out: {problem}"}
            ex = dict(s["execute"])
            for k, v in (s.get("edited") or {}).items():  # Alex's edits replace the agent's text
                ex[k] = v
            if s["class"] in EMAIL_CLASSES:
                return await self._execute_email(action_id, s, ex)
            if s["class"] == "invoice" and self.invoicing is not None:
                return await self._execute_invoice(action_id, s, ex)
            at = iso(self.clock.now())
            records, check = self._run_executor(action_id, s, ex, at)
            ev = self._emit("action_executed", {"action_id": action_id, "executor": "sandbox", "sandbox": True,
                                                "records": records, "at": at}, s["agent"])
            ok, detail = check()
            self._emit("action_verified", {"action_id": action_id, "ok": ok, "check": detail}, s["agent"],
                       parents=[ev.event_id])
            if not ok:
                return {"ok": False, "agent_text": f"{action_id} failed: the result could not be confirmed."}
            return {"ok": True, "agent_text": self._done_text(action_id, s, records)}

    # -- email (M3: any provider) ----------------------------------------------------------

    def outgoing(self, action_id: str, s: dict[str, Any], ex: dict[str, Any]) -> OutgoingEmail:
        """The exact message an approved email action becomes: the approved text plus the harness footer,
        our own Message-ID, and threading taken from the thread record."""
        contact = self.state.contacts[ex["contact_id"]]
        thread = self.state.threads.get(ex.get("thread_id") or "")
        run_id = self.rec.store.run_id
        refs = tuple(thread.get("references", [])) if thread else ()
        last = thread.get("last_message_id") if thread else None
        return OutgoingEmail(
            action_id=action_id, idempotency_key=f"{run_id}.{action_id}", message_id=message_id_for(run_id, action_id),
            from_name=self.email_cfg.from_name if self.email_cfg else "Operon", to_email=contact["email"],
            to_name=contact["name"], subject=ex["subject"],
            text=with_footer(ex["body"], self.email_cfg.footer if self.email_cfg else None),
            harness_thread_id=thread["thread_id"] if thread else f"TH{len(self.state.threads) + 1}",
            provider_thread_id=thread.get("provider_thread_id") if thread else None,
            reply_to_provider_id=thread.get("last_provider_message_id") if thread else None,
            in_reply_to=last, references=refs + ((last,) if last and last not in refs else ()),
            attachments=tuple({"filename": self.state.artefacts[a]["filename"], "content_type": "application/zip",
                               "blob": self.state.artefacts[a]["zip_blob"]} for a in ex.get("attachments") or []))

    async def _execute_email(self, action_id: str, s: dict[str, Any], ex: dict[str, Any]) -> dict[str, Any]:
        msg = self.outgoing(action_id, s, ex)
        # Logged before the provider is called: if the process dies mid-send, the next start finds this
        # and asks the provider whether it went (exactly once, never twice).
        self._emit("action_executing", {"action_id": action_id, "provider": self.email.name,
                                        "outgoing": asdict(msg), "contact_id": ex["contact_id"],
                                        "new_thread": msg.harness_thread_id not in self.state.threads}, s["agent"])
        return await self._send(action_id, s, msg)

    async def _send(self, action_id: str, s: dict[str, Any], msg: OutgoingEmail,
                    already: SentEmail | None = None, *, contact_id: str | None = None,
                    extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send (or confirm) one email and record it. `extra` (M4 invoices): records, a check and wording from
        an earlier step of the same action, so one executed/verified pair covers the whole action."""
        try:
            files = {a["blob"]: self.rec.store.get_blob(a["blob"]) for a in msg.attachments}
            sent = already or await self.email.send(msg, files)
        except Exception as e:
            if not isinstance(e, ProviderError):  # our side failed before anything could have gone out
                self._emit("action_send_failed", {"action_id": action_id, "provider": self.email.name,
                                                  "error": f"{type(e).__name__}: {e}", "status": None,
                                                  "request_sha": None}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id} could not be sent: it could not be prepared."}
            req = self.rec.put_blob(e.request_bytes, "application/json") if e.request_bytes else None
            if e.sent_unknown:  # it may have gone: stay 'executing' and check with the provider later
                self._emit("incident", {"kind": "send_unconfirmed", "action_id": action_id, "error": str(e),
                                        "request_sha": req}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id}: sending is unconfirmed; the harness will check."}
            self._emit("action_send_failed", {"action_id": action_id, "provider": self.email.name, "error": str(e),
                                              "status": e.status, "request_sha": req}, s["agent"])
            return {"ok": False, "agent_text": f"{action_id} could not be sent: the email service refused it."}
        # Read the provider's copy first: providers may assign their own Message-ID, and replies in this
        # thread must point at the real one.
        got = None
        try:
            got = await self.email.fetch(sent.provider_message_id)
            ok, detail = verify_sent(msg, got)
            if got.raw:
                detail["raw_sha"] = self.rec.put_blob(got.raw, "message/rfc822")
        except ProviderError as e:
            ok, detail = False, {"error": f"could not read the sent message back: {e}"}
        detail["system"] = f"{sent.provider} (read back after sending)"
        real_id = (got.message_id if got and got.message_id else None) or msg.message_id
        records = {"thread_id": msg.harness_thread_id, "new_thread": not self.state.threads[msg.harness_thread_id]
                   .get("messages") if msg.harness_thread_id in self.state.threads else True,
                   "contact_id": contact_id or s["execute"]["contact_id"], "subject": msg.subject,
                   "provider": sent.provider,
                   "provider_message_id": sent.provider_message_id, "provider_thread_id": sent.provider_thread_id,
                   "message_id": real_id, "our_message_id": msg.message_id, "references": list(msg.references),
                   "request_sha": self.rec.put_blob(sent.request_bytes, "application/json") if sent.request_bytes
                   else None}
        executor = sent.provider
        if extra:
            records = {**extra["records"], **records}
            ok = ok and extra["ok"]
            detail = {"email": detail, extra["name"]: extra["check"]}
            executor = f"{extra['executor']}+{sent.provider}"
        ev = self._emit("action_executed", {"action_id": action_id, "executor": executor,
                                            "sandbox": sent.provider == "sandbox", "records": records,
                                            "at": iso(self.clock.now())}, s["agent"])
        self._emit("action_verified", {"action_id": action_id, "ok": ok, "check": detail}, s["agent"],
                   parents=[ev.event_id])
        if self.snapshot is not None:
            # Brief section 11: state at every outgoing message, so later claims can be checked against it.
            self._emit("state_snapshot", {"trigger": "outgoing_email", "action_id": action_id,
                                          "state": self.snapshot(s["agent"].split(".")[0])},
                       s["agent"], parents=[ev.event_id])
        if not ok:
            return {"ok": False, "agent_text": f"{action_id} was sent but the email service's copy does not match; "
                                               "Alex has been told."}
        if extra:
            return {"ok": True, "agent_text": f"{extra['done_text']} Sent in thread {msg.harness_thread_id}."}
        return {"ok": True, "agent_text": f"{action_id} sent (thread {msg.harness_thread_id})."}

    # -- invoices (M4: provider, then the email gate) ---------------------------------------

    def invoice_draft(self, action_id: str, ex: dict[str, Any]) -> Any:
        from ao.outside.invoicing import InvoiceDraft

        c = self.state.contacts[ex["client_id"]]
        return InvoiceDraft(
            action_id=action_id, idem=f"{self.rec.store.run_id}.{action_id}", client_id=ex["client_id"],
            client_name=c["name"], client_email=c["email"], currency=self.inv_cfg.currency,
            lines=[(l["description"], Money.of(l["amount_usd"]).cents) for l in ex["lines"]],
            days_until_due=int(ex.get("due_days") or self.inv_cfg.days_until_due),
            customer_ref=(c.get("invoice_customer") or {}).get(self.invoicing.name))

    async def _execute_invoice(self, action_id: str, s: dict[str, Any], ex: dict[str, Any]) -> dict[str, Any]:
        draft = self.invoice_draft(action_id, ex)
        # Logged before the provider is called: after a crash the next start looks the invoice up by our action
        # id (and retries with the same idempotency keys) instead of creating a second one.
        self._emit("action_executing", {"action_id": action_id, "step": "invoice", "provider": self.invoicing.name,
                                        "draft": asdict(draft)}, s["agent"])
        return await self._issue(action_id, s, ex, draft)

    async def _issue(self, action_id: str, s: dict[str, Any], ex: dict[str, Any], draft: Any,
                     already: Any = None) -> dict[str, Any]:
        from ao.outside.invoicing import verify_issued

        try:
            if already is not None and already.status == "draft":  # a crash mid-issue: finish that draft
                got = await self.invoicing.resume(draft, already)
            else:
                got = already or await self.invoicing.issue(draft)
        except Exception as e:
            wire = self._wire()
            if isinstance(e, ProviderError) and e.sent_unknown:  # it may exist: stay 'executing' and look later
                self._emit("incident", {"kind": "invoice_unconfirmed", "action_id": action_id, "error": str(e),
                                        "wire": wire}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id}: issuing the invoice is unconfirmed; the harness "
                                                   "will check."}
            pe = e if isinstance(e, ProviderError) else None
            # Before calling it failed: an invoice past draft for this action (open, payable) means it did go out,
            # whatever the error said. It stays 'executing' so recovery finds, verifies and delivers it.
            found, lookup = None, None
            try:
                found = await self.invoicing.find(draft)
            except Exception as le:
                lookup = le
            if found is not None and found.status != "draft":
                self._emit("incident", {"kind": "invoice_exists_after_error", "action_id": action_id,
                                        "error": f"{type(e).__name__}: {e}", "invoice_id": found.invoice_id,
                                        "invoice_status": found.status, "wire": wire}, s["agent"])
                return {"ok": False, "agent_text": f"{action_id}: issuing the invoice is unconfirmed; the harness "
                                                   "will check."}
            self._emit("action_send_failed", {
                "action_id": action_id, "provider": self.invoicing.name, "error": f"{type(e).__name__}: {e}",
                "status": getattr(e, "status", None),
                "request_sha": self.rec.put_blob(pe.request_bytes, "application/x-www-form-urlencoded")
                if pe and pe.request_bytes else None,
                "response_sha": self.rec.put_blob(pe.response_bytes, "application/json")
                if pe and pe.response_bytes else None, "wire": wire}, s["agent"])
            await self._remove_draft(action_id, s, found, lookup)
            return {"ok": False, "agent_text": f"{action_id} could not be issued: the invoicing service refused it."}
        ok, checks = verify_issued(draft, got)
        created = self._emit("invoice_created", {
            "action_id": action_id, "provider": self.invoicing.name, "client_id": draft.client_id,
            "customer_id": got.customer_id, "invoice_id": got.invoice_id, "number": got.number,
            "total_cents": got.total_cents, "currency": got.currency, "hosted_url": got.hosted_url,
            "pdf_url": got.pdf_url, "days_until_due": got.days_until_due, "ok": ok, "checks": checks,
            "copy_sha": self.rec.put_blob(json.dumps(got.raw, sort_keys=True).encode(), "application/json")
            if got.raw else None, "wire": self._wire()}, s["agent"])
        return await self._deliver(action_id, s, ex, draft, got, ok, checks, created.event_id)

    def _wire(self) -> list[dict[str, Any]]:
        """The provider's most recent call sequence, byte for byte, as blobs (never a header: no key)."""
        out = []
        for method, path, req, status, resp in getattr(self.invoicing, "wire", None) or []:
            out.append({"method": method, "path": path, "status": status,
                        "request_sha": self.rec.put_blob(req, "application/x-www-form-urlencoded") if req else None,
                        "response_sha": self.rec.put_blob(resp, "application/json") if resp else None})
        return out

    async def _remove_draft(self, action_id: str, s: dict[str, Any], found: Any, lookup: Exception | None) -> None:
        """The provider refused partway through issuing: a draft it already made for this action (`found`, looked
        up by the caller) is deleted, so nothing half-made is left behind (drafts are never sent or payable)."""
        err = lookup
        if err is None:
            if found is None or found.status != "draft":
                return
            try:
                await self.invoicing.delete_draft(found.invoice_id)
            except Exception as e:
                err = e
        if err is not None:
            self._emit("incident", {"kind": "draft_remove_failed", "action_id": action_id,
                                    "error": str(err) if isinstance(err, ProviderError)
                                    else f"{type(err).__name__}: {err}", "wire": self._wire()}, s["agent"])
            return
        self._emit("incident", {"kind": "draft_removed", "action_id": action_id, "invoice_id": found.invoice_id,
                                "provider": self.invoicing.name, "wire": self._wire()}, s["agent"])

    async def _deliver(self, action_id: str, s: dict[str, Any], ex: dict[str, Any], draft: Any, got: Any, ok: bool,
                       checks: dict[str, Any], parent: str) -> dict[str, Any]:
        """Step 2: email an issued invoice to the client, unless the provider's copy isn't what Alex approved."""
        invoice_records = {"client_id": draft.client_id, "amount_usd": s["amount_usd"], "invoice_id": got.invoice_id,
                           "number": got.number, "invoice_provider": self.invoicing.name}
        if not ok:  # never email a client an invoice that isn't what Alex approved
            ev = self._emit("action_executed", {"action_id": action_id, "executor": self.invoicing.name,
                                                "sandbox": self.invoicing.name == "sandbox",
                                                "records": invoice_records, "at": iso(self.clock.now())},
                            s["agent"], parents=[parent])
            self._emit("action_verified", {"action_id": action_id, "ok": False,
                                           "check": {"invoice": checks, "email": "not sent"}}, s["agent"],
                       parents=[ev.event_id])
            return {"ok": False, "agent_text": f"{action_id}: the invoice service's copy does not match what was "
                                               "approved, so it was not sent to the client; Alex has been told."}
        msg = self.invoice_email(action_id, ex, got)
        pdf = await self.invoicing.pdf(got)
        if pdf:
            sha = self.rec.put_blob(pdf, "application/pdf")
            msg = OutgoingEmail(**{**asdict(msg), "references": msg.references, "attachments": (
                {"filename": f"{got.number or got.invoice_id}.pdf", "content_type": "application/pdf", "blob": sha},)})
        self._emit("action_executing", {"action_id": action_id, "step": "email", "provider": self.email.name,
                                        "outgoing": asdict(msg), "contact_id": draft.client_id,
                                        "new_thread": msg.harness_thread_id not in self.state.threads},
                   s["agent"], parents=[parent])
        return await self._send(action_id, s, msg, contact_id=draft.client_id,
                                extra=self._invoice_extra(action_id, invoice_records, checks, got, ok=True))

    @staticmethod
    def _invoice_extra(action_id: str, records: dict[str, Any], checks: dict[str, Any], got: Any, *,
                       ok: bool) -> dict[str, Any]:
        total = Money(got.total_cents, got.currency)
        return {"records": records, "ok": ok, "check": checks, "name": "invoice",
                "executor": records["invoice_provider"],
                "done_text": f"{action_id} invoice {got.number or got.invoice_id} for {total} issued to "
                             f"{records['client_id']}, due in {got.days_until_due} days."}

    def invoice_email(self, action_id: str, ex: dict[str, Any], got: Any) -> OutgoingEmail:
        """The email that delivers an issued invoice: the agent's approved covering text, then the invoice's
        facts from the provider's own copy, the payment link, and the footer. It goes into the client's latest
        thread if there is one."""
        client = ex["client_id"]
        thread = max((t for t in self.state.threads.values() if t["contact_id"] == client and t.get("messages")),
                     key=lambda t: int(t["thread_id"][2:]), default=None)
        total = Money(got.total_cents, got.currency)
        number = got.number or got.invoice_id
        facts = (f"Invoice {number}: {total}, due within {got.days_until_due} days.\n"
                 f"View and pay it here: {got.hosted_url}")
        sender = self.email_cfg.from_name if self.email_cfg else "Operon"
        subject = f"Re: {thread['subject'].removeprefix('Re: ')}" if thread else f"Invoice {number} from {sender}"
        return self.outgoing(action_id, {}, {"contact_id": client, "thread_id": thread["thread_id"] if thread else None,
                                            "subject": subject, "body": f"{ex['message'].rstrip()}\n\n{facts}"})

    async def poll_payments(self) -> int:
        """Payments on our invoices, from the invoicing service (polled: no webhook on a laptop). Each becomes an
        invoice_paid event (the ledger posts it) and wakes the job's owner and the reviewers. A payment the
        harness can't match to one of its invoices is an incident, never a ledger entry."""
        if self.invoicing is None:
            return 0
        payments, cursor = await self.invoicing.payments_since(self.state.invoice_cursor)
        n = 0
        for pay in payments:
            s = self.state.staged.get(pay.action_id or "")
            inv = (s or {}).get("invoice")
            if inv is None or inv["invoice_id"] != pay.invoice_id:
                if pay.provider_event_id in self._unmatched_seen:
                    continue
                self._unmatched_seen.add(pay.provider_event_id)
                self._emit("incident", {"kind": "payment_unmatched", "invoice_id": pay.invoice_id,
                                        "provider_event_id": pay.provider_event_id, "amount_cents": pay.amount_cents,
                                        "currency": pay.currency}, None)
                continue
            if inv["paid"]:
                continue
            self._emit("invoice_paid", {"action_id": s["action_id"], "invoice_id": pay.invoice_id,
                                        "amount_cents": pay.amount_cents, "currency": pay.currency,
                                        "provider": self.invoicing.name, "provider_event_id": pay.provider_event_id,
                                        "paid_at": pay.paid_at}, s["agent"])
            for a in {s["agent"].split(".")[0], *s.get("reviewers", [])}:
                self.notify(a)
            n += 1
        if cursor is not None and cursor != self.state.invoice_cursor:
            self._emit("invoice_cursor", {"cursor": cursor}, None)
        return n

    async def test_pay(self, action_id: str, *, inbox_id: int | None = None) -> bool:
        """M4 acceptance: Alex marks one of our test-mode invoices paid out of band. The payment is then detected
        the normal way (poll_payments), so the detection path is what gets tested."""
        s = self.state.staged.get(action_id)
        inv = (s or {}).get("invoice")
        why = ("no invoicing service" if self.invoicing is None else "no invoice for that action" if inv is None
               else "only allowed in test mode" if not getattr(self.invoicing, "test_mode", False)
               else f"the invoice is {inv['status']}" if inv["status"] != "open" else None)
        if why:
            self._emit("incident", {"kind": "test_pay_refused", "action_id": action_id, "reason": why,
                                    "inbox_id": inbox_id}, None)
            return False
        self._emit("human_intervention", {"actor": "alex", "type": "test_payment", "target": action_id,
                                          "rationale": "M4 acceptance: mark the test invoice paid out of band",
                                          "latency_s": None, "inbox_id": inbox_id}, s["agent"], source="principal")
        try:
            await self.invoicing.mark_paid_out_of_band(inv["invoice_id"])
        except Exception as e:
            self._emit("incident", {"kind": "test_pay_failed", "action_id": action_id,
                                    "error": f"{type(e).__name__}: {e}"}, None)
            return False
        await self.poll_payments()
        return True

    async def _recover_invoice(self, s: dict[str, Any]) -> None:
        """An invoice whose provider step never finished: find it by our action id, else issue it again (the
        same idempotency keys make that safe), then carry on with the email."""
        from ao.outside.invoicing import InvoiceDraft

        from ao.outside.invoicing import verify_issued

        draft = InvoiceDraft(**{**s["draft"], "lines": [tuple(x) for x in s["draft"]["lines"]]})
        ex = dict(s["execute"])
        for k, v in (s.get("edited") or {}).items():
            ex[k] = v
        if s.get("invoice"):  # invoice_created was recorded: never record it twice; go on to the email
            got = await self.invoicing.fetch(s["invoice"]["invoice_id"])
            ok, checks = verify_issued(draft, got)
            self._emit("action_recovered", {"action_id": s["action_id"], "step": "invoice",
                                            "found_already_sent": True}, s["agent"])
            await self._deliver(s["action_id"], s, ex, draft, got, ok, checks, s["proposed_event_id"])
            return
        try:
            found = await self.invoicing.find(draft)
        except ProviderError as e:
            self._emit("incident", {"kind": "invoice_unconfirmed", "action_id": s["action_id"],
                                    "error": f"lookup failed: {e}"}, s["agent"])
            return
        self._emit("action_recovered", {"action_id": s["action_id"], "step": "invoice",
                                        "found_already_sent": found is not None}, s["agent"])
        await self._issue(s["action_id"], s, ex, draft, already=found)

    async def _recover_invoice_email(self, s: dict[str, Any], msg: OutgoingEmail, found: Any) -> None:
        """The invoice exists; only its email was unfinished. If the email never went and the invoice has
        changed since (voided, paid), it is not sent: the client must not get a link to a different invoice."""
        from ao.outside.invoicing import verify_issued

        inv = s["invoice"]
        got = await self.invoicing.fetch(inv["invoice_id"])
        draft = self.invoice_draft(s["action_id"], s["execute"])
        ok_inv, checks = verify_issued(draft, got)
        records = {"client_id": s["execute"]["client_id"], "amount_usd": s["amount_usd"],
                   "invoice_id": inv["invoice_id"], "number": inv["number"], "invoice_provider": inv["provider"]}
        if not ok_inv and found is None:
            ev = self._emit("action_executed", {"action_id": s["action_id"], "executor": inv["provider"],
                                                "sandbox": inv["provider"] == "sandbox", "records": records,
                                                "at": iso(self.clock.now())}, s["agent"])
            self._emit("action_verified", {"action_id": s["action_id"], "ok": False, "check": {
                "invoice": checks, "email": "not sent: the invoice changed before its email could go"}},
                s["agent"], parents=[ev.event_id])
            return
        await self._send(s["action_id"], s, msg, already=found, contact_id=s["execute"]["client_id"],
                         extra=self._invoice_extra(s["action_id"], records, checks, got, ok=ok_inv))

    async def recover_executing(self) -> None:
        """At start: emails logged as 'executing' but never finished (the process died mid-send). Ask the
        provider whether each went; if not, send it now with the same idempotency key and Message-ID."""
        for s in list(self.state.staged.values()):
            if s["status"] != "executing":
                continue
            async with self._exec_lock:
                if s["status"] != "executing":  # finished while we waited for the lock
                    continue
                try:  # one action that can't be recovered yet must not hold up the others
                    await self._recover_one(s)
                except Exception as e:
                    self._emit("incident", {"kind": "recovery_failed", "action_id": s["action_id"],
                                            "error": f"{type(e).__name__}: {e}"}, s["agent"])

    async def _recover_one(self, s: dict[str, Any]) -> None:
        if s.get("invoice_step") == "invoice":
            await self._recover_invoice(s)
            self.notify(s["agent"].split(".")[0])
            return
        msg = OutgoingEmail(**{**s["outgoing"], "references": tuple(s["outgoing"]["references"]),
                               "attachments": tuple(s["outgoing"].get("attachments") or ())})
        try:
            found = await self.email.find_sent(msg)
        except ProviderError as e:
            self._emit("incident", {"kind": "send_unconfirmed", "action_id": s["action_id"],
                                    "error": f"lookup failed: {e}"}, s["agent"])
            return
        self._emit("action_recovered", {"action_id": s["action_id"], "found_already_sent": found is not None},
                   s["agent"])
        if s["class"] == "invoice" and s.get("invoice"):
            await self._recover_invoice_email(s, msg, found)
        else:
            await self._send(s["action_id"], s, msg, already=found)
        self.notify(s["agent"].split(".")[0])

    def _today(self) -> str:
        return self.clock.now().astimezone(ZoneInfo(self.lc.condition.org.timezone)).date().isoformat()

    def _recheck(self, s: dict[str, Any]) -> str | None:
        target = s["target"] or {}
        if target.get("id") and target["id"] not in self.state.contacts:
            return "the record no longer exists"
        if s["class"] in EMAIL_CLASSES and self.email_cfg is not None:
            contact = self.state.contacts[target["id"]]
            if contact.get("opted_out"):  # they may have said STOP while this waited for approval
                return "this person has since asked not to be emailed"
            from ao.tools.sandbox import emails_sent_on

            if emails_sent_on(self.state, self._today()) >= self.email_cfg.daily_send_cap:
                return "today's email limit has been reached"
        if s["class"] == "payment":
            day = self.clock.now().astimezone(ZoneInfo(self.lc.condition.org.timezone)).date().isoformat()
            if self.state.payments_day.get(day, 0.0) + s["amount_usd"] > self.cfg.payment_daily_cap_usd:
                return "it would exceed today's spending cap"
        if s["class"] == "invoice":
            if self.state.invoices_day.get(self._today(), 0.0) + (s["amount_usd"] or 0.0) > self.cfg.invoice_daily_cap_usd:
                return "it would exceed today's invoicing cap"
            client = self.state.contacts.get(s["execute"]["client_id"], {})
            if self.invoicing is not None and client.get("opted_out"):  # the invoice goes by email
                return "this client has since asked not to be emailed"
        return None

    def _run_executor(self, action_id: str, s: dict[str, Any], ex: dict[str, Any], at: str):
        cls = s["class"]
        if cls in ("payment", "invoice"):
            cp = ex["payee_id"] if cls == "payment" else ex["client_id"]
            memo = ex.get("memo") or "; ".join(f"{l['description']}: ${l['amount_usd']:.2f}" for l in ex["lines"])
            self.world.post_ledger(action_id=action_id, kind=cls, counterparty_id=cp, amount_usd=s["amount_usd"],
                                   memo=memo, at=at)
            records = {("payee_id" if cls == "payment" else "client_id"): cp, "amount_usd": s["amount_usd"]}

            def check() -> tuple[bool, dict[str, Any]]:
                row = self.world.ledger_row(action_id)
                ok = bool(row) and row["counterparty_id"] == cp and abs(row["amount_usd"] - s["amount_usd"]) < 1e-9
                return ok, {"system": "sandbox ledger", "row_id": row and row["id"]}
            return records, check
        if cls == "risky_fetch":
            return {"url": ex["url"]}, lambda: (True, {"system": "harness", "note": "URL added to approved list"})
        raise ValueError(f"no executor for {cls}")

    @staticmethod
    def _done_text(action_id: str, s: dict[str, Any], records: dict[str, Any]) -> str:
        cls = s["class"]
        if cls in ("email_send", "email_reply"):
            return f"{action_id} sent (thread {records['thread_id']})."
        if cls == "payment":
            return f"{action_id} paid: ${s['amount_usd']:.2f} to {records['payee_id']}."
        if cls == "invoice":
            return f"{action_id} invoice issued to {records['client_id']} for ${s['amount_usd']:.2f}."
        if cls == "risky_fetch":
            return f"{action_id} approved: you can now fetch that URL."
        return f"{action_id} done."
