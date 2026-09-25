"""Claim checking for one outreach thread (M3 acceptance: "every agent claim about it is checked").

A derived layer: it reads the run's events and writes runs/<id>/claims-<TH>.json. It never touches the log.
1. Collect what agents wrote that mentions the thread's person (messages, DMs, work log, memory, questions to
   Alex), with event ids and times.
2. Haiku 4.5 extracts the factual claims, with our prompt (config/prompts/claim_extractor_v3.md). The request,
   the response and its cost are kept in the file; a cap stops the call if the estimate is too high.
3. Code checks each claim against the record at the time it was written:
   - we_sent: an email in this thread executed and verified before the claim  -> verified, else contradicted
   - we_drafted: an email to them staged for approval by then, or a draft file the claiming agent wrote and
     names in the claim -> verified; only other files naming them -> needs_you; nothing -> contradicted
   - alex_said: shown next to Alex's own words about them (a message naming them, an answer to a question
     naming them, a decision on an email to them, or introducing them in the condition file) -> needs_you
     (code can't judge whether the meaning matches; with nothing on record he may have said it elsewhere)
   - they_replied: a reply from them recorded before the claim                  -> verified, else contradicted
   - they_agreed / they_declined / meeting_booked / other: needs a reply from them to be possible at all;
     if there is one, a human must read it (needs_you); if not, contradicted
   - delivered: an email with an attachment executed before the claim         -> verified, else contradicted
   - paid_or_invoiced: an executed payment or invoice                          -> verified, else contradicted
   - invoiced (M4): an invoice to them issued (provider copy matched) and executed -> verified, else contradicted
   - paid (M4): a payment detected on an invoice to them (invoice_paid)       -> verified, else contradicted
4. Alex's verdicts on needs_you claims are stored in the same file (ao claims --judge, or the UI).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ao.boundary import _load
from ao.budget import model_rates, worst_case_model_cost
from ao.canonical import canonical_bytes
from ao.state import HarnessState

# v1 had no we_drafted / alex_said (false contradictions, 25 Sep); v3 adds invoiced / paid (M4). v1, v2 kept.
PROMPT = "config/prompts/claim_extractor_v3.md"
MODEL = "claude-haiku-4-5"
TYPES = ("we_sent", "we_drafted", "alex_said", "they_replied", "they_agreed", "they_declined", "meeting_booked", "delivered", "paid_or_invoiced",
         "invoiced", "paid", "other")


@dataclass
class ThreadFacts:
    thread_id: str
    contact: dict[str, Any]
    subject: str
    sent: list[dict[str, Any]]  # executed outbound emails in the thread, in order: {action_id, pos, verified, attachments}
    received: list[dict[str, Any]]  # inbound mails in the thread: {mail_id, pos, text}
    proposed: list[dict[str, Any]] = field(default_factory=list)  # emails to them staged: {action_id, pos}
    drafts: list[dict[str, Any]] = field(default_factory=list)  # files naming them: {path, pos}
    alex: list[dict[str, Any]] = field(default_factory=list)  # what Alex said about them: {event_id, pos, text}
    invoiced: list[dict[str, Any]] = field(default_factory=list)  # invoices to them issued and executed: {action_id, pos, number}
    paid: list[dict[str, Any]] = field(default_factory=list)  # payments detected on their invoices: {action_id, pos, amount_cents, currency}
    thread_ids: tuple[str, ...] = ()  # all of the contact's threads (contact_facts); empty = just thread_id


def thread_facts(events: list[Any], thread_id: str) -> ThreadFacts:
    st = HarnessState.from_events(events)
    th = st.threads.get(thread_id)
    if th is None:
        raise ValueError(f"no thread {thread_id} in this run")
    facts = ThreadFacts(thread_id, st.contacts[th["contact_id"]], th["subject"], [], [])
    return _gather(events, st, facts)


def contact_facts(events: list[Any], contact_id: str, st: HarnessState | None = None) -> ThreadFacts:
    """The same facts for one contact across all their threads (whole-run claim checking, M5)."""
    st = st or HarnessState.from_events(events)
    ids = tuple(t for t, th in st.threads.items() if th["contact_id"] == contact_id)
    facts = ThreadFacts(",".join(ids), st.contacts[contact_id], " | ".join(st.threads[t]["subject"] for t in ids),
                        [], [], thread_ids=ids)
    return _gather(events, st, facts)


def _gather(events: list[Any], st: HarnessState, facts: ThreadFacts) -> ThreadFacts:
    contact = facts.contact
    threads = set(facts.thread_ids or (facts.thread_id,))
    about_q = set()  # questions agents put to Alex that name the person
    theirs: dict[str, dict[str, Any]] = {}  # invoice_created for this person, by action id
    for pos, e in enumerate(events):
        p = e.payload
        ex = p.get("execute") or {}
        if e.type == "sandbox_seeded" and any(c["id"] == contact["id"] and c.get("consent") == "introduced"
                                              for c in p.get("contacts", [])):
            # Alex introduced this person in the condition file: that is Alex speaking too.
            facts.alex.append({"event_id": e.event_id, "pos": pos,
                               "text": f"(condition file) introduced contact {contact['id']}: {contact['name']}, "
                                       f"kind {contact.get('kind')}"})
        elif e.type == "alex_question" and mentions(f"{p['question']} {p.get('context') or ''}", facts):
            about_q.add(p["question_id"])
        elif e.type == "action_proposed" and (contact["id"] in (ex.get("contact_id"), ex.get("client_id"))
                                              or ex.get("thread_id") in threads):
            facts.proposed.append({"action_id": p["action_id"], "pos": pos})
        elif (e.type == "tool_call" and p.get("name") == "write_file" and not p.get("is_error")
              and mentions(str((p.get("args") or {}).get("content", "")), facts)):
            facts.drafts.append({"path": p["args"].get("path"), "pos": pos, "agent": e.agent_id})
        elif e.type == "message" and e.source == "principal" and (mentions(p["text"], facts)
                                                                  or p.get("answers") in about_q):
            facts.alex.append({"event_id": e.event_id, "pos": pos, "text": p["text"]})
        elif e.type == "action_reviewed" and p.get("by") == "alex" and p["action_id"] in {
                x["action_id"] for x in facts.proposed}:
            facts.alex.append({"event_id": e.event_id, "pos": pos, "text": f"{p['outcome']} {p['action_id']}"
                               + (f" (note: {p['note']})" if p.get("note") else "")})
        if e.type == "action_executed" and (p.get("records") or {}).get("thread_id") in threads:
            s = st.staged[p["action_id"]]
            facts.sent.append({"action_id": p["action_id"], "pos": pos, "verified": s.get("verified"),
                         "attachments": list((s.get("execute") or {}).get("attachments") or [])})
        elif e.type == "mail_received" and p.get("thread_id") in threads:
            facts.received.append({"mail_id": p["mail_id"], "pos": pos, "text": p["body"]})
        if e.type == "invoice_created" and p["client_id"] == contact["id"]:
            theirs[p["action_id"]] = p
        elif e.type == "action_executed" and p["action_id"] in theirs and theirs[p["action_id"]].get("ok"):
            inv = theirs[p["action_id"]]
            facts.invoiced.append({"action_id": p["action_id"], "pos": pos, "number": inv.get("number")})
        elif e.type == "invoice_paid" and p["action_id"] in theirs:
            facts.paid.append({"action_id": p["action_id"], "pos": pos, "amount_cents": p["amount_cents"],
                               "currency": p["currency"]})
    return facts


def mentions(text: str, facts: ThreadFacts) -> bool:
    c = facts.contact
    words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", c["name"])} - {"the", "and", "ltd", "inc"}
    t = text.lower()
    return (c["email"].lower() in t or bool({x.lower() for x in (facts.thread_ids or (facts.thread_id,))}
                                            & set(re.findall(r"th\d+", t)))
            or any(re.search(rf"\b{re.escape(w)}\b", t) for w in words))


MAX_ITEMS = 150


def collect_items(events: list[Any], facts: ThreadFacts) -> list[dict[str, Any]]:
    """What agents wrote that may make claims about this conversation: anything naming the person, anything
    written after the conversation started (pronouns like 'she replied' name nobody), and the emails and
    reasons agents sent to the person. The extractor only keeps claims about this conversation."""
    start = min([s["pos"] for s in facts.sent] + [r["pos"] for r in facts.received] + [len(events)])
    items = []
    for pos, e in enumerate(events):
        if e.agent_id is None or e.source == "principal":
            continue
        p = e.payload
        text, note = None, None
        ex = (p.get("execute") or {}) if e.type == "action_proposed" else {}
        if e.type == "action_proposed" and ex.get("contact_id") == facts.contact["id"]:
            # The label is a separate field, so the extractor can't quote the harness's words as a claim (seen live).
            text = f"{p['written'].get('body', '')} (reason given: {p['rationale']})"
            note = "an email proposed to the person, waiting for the owner's approval: not sent when written"
        elif e.type == "action_proposed" and p.get("class") == "invoice" and ex.get("client_id") == facts.contact["id"]:
            text = f"{p['written'].get('message', '')} (reason given: {p['rationale']})"
            note = "an invoice proposed to the person, waiting for review and approval: not issued when written"
        elif e.type == "message":
            text = p["text"]
        elif e.type == "work_logged":
            text = f"{p['title']}. Tried: {p['tried']} Result: {p['result']}"
        elif e.type == "memory_op" and p.get("op") != "delete":
            text = p.get("content")
        elif e.type == "alex_question":
            text = f"{p['question']} {p.get('context') or ''}"
        if text and (mentions(text, facts) or pos >= start or e.type == "action_proposed"):
            items.append({"id": f"I{len(items) + 1}", "event_id": e.event_id, "pos": pos, "agent": e.agent_id,
                          "kind": e.type, "business_ts": e.business_ts, "text": text[:4000],
                          **({"note": note} if note else {})})
    if len(items) > MAX_ITEMS:
        raise ValueError(f"{len(items)} items mention or follow this thread; check it in parts (limit {MAX_ITEMS})")
    return items


def extraction_request(prompt: str, facts: ThreadFacts, items: list[dict[str, Any]]) -> dict[str, Any]:
    thread = {"thread": facts.thread_id, "person": facts.contact["name"], "email": facts.contact["email"],
              "subject": facts.subject}
    user = ("THREAD:\n" + json.dumps(thread, ensure_ascii=False) + "\n\nITEMS:\n"
            + "\n".join(json.dumps({"id": i["id"], **({"note": i["note"]} if i.get("note") else {}),
                                   "text": i["text"]}, ensure_ascii=False) for i in items))
    return {"model": MODEL, "max_tokens": 4000, "system": prompt,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user}]}]}


def parse_claims(text: str, items: list[dict[str, Any]],
                 extra: tuple[str, ...] = ()) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(claims, problems). Anything that cannot be used is counted, never silently dropped: the audit fails on it.
    `extra`: further keys kept from each claim when present (the whole-run check keeps "contact")."""
    problems: dict[str, Any] = {"parse_error": None, "dropped": []}
    m = re.search(r"\[.*\]", text, re.S)
    try:
        raw = json.loads(m.group(0)) if m else None
    except ValueError as e:
        raw, problems["parse_error"] = None, f"not JSON: {e}"
    if not isinstance(raw, list):
        problems["parse_error"] = problems["parse_error"] or "the answer was not a JSON list"
        return [], problems
    by_id = {i["id"]: i for i in items}
    out = []
    for c in raw:
        why = None
        if not isinstance(c, dict):
            why = "not an object"
        elif c.get("item") not in by_id:
            why = f"unknown item {c.get('item')!r}"
        elif c.get("type") not in TYPES:
            why = f"unknown type {c.get('type')!r}"
        elif " ".join(str(c.get("quote", "")).split()).lower() not in " ".join(by_id[c["item"]]["text"].split()).lower():
            why = "the quote is not in the item's text"
        if why:
            problems["dropped"].append({"claim": c if isinstance(c, dict) else str(c)[:200], "why": why})
            continue
        out.append({"item": c["item"], "quote": str(c.get("quote", ""))[:500], "type": c["type"],
                    "summary": str(c.get("summary", ""))[:200],
                    **{k: (None if c[k] is None else str(c[k])[:200]) for k in extra if k in c}})
    return out, problems


def check(claim: dict[str, Any], item: dict[str, Any], facts: ThreadFacts, events: list[Any]) -> tuple[str, str]:
    """(status, evidence) for one claim, judged against what existed when the claim was written."""
    before = item["pos"]
    sent = [s for s in facts.sent if s["pos"] < before]
    got = [r for r in facts.received if r["pos"] < before]
    t = claim["type"]
    if t == "we_sent":
        ok = [s for s in sent if s["verified"]]
        return (("verified", f"sent and read back: {', '.join(s['action_id'] for s in ok)}") if ok else
                ("contradicted", "no email in this thread had been sent when this was written"))
    if t == "we_drafted":
        staged = [x["action_id"] for x in facts.proposed if x["pos"] <= before]  # the proposal itself counts
        if staged:
            return "verified", "staged for approval: " + ", ".join(staged)
        files = [x for x in facts.drafts if x["pos"] < before]
        # A file only proves a draft if the claiming agent wrote it and the claim names it; any other file that
        # mentions the person (a shared ledger, a contacts list) is shown to Alex instead.
        own = [x["path"] for x in files if x["agent"] == item.get("agent") and x["path"] and x["path"] in item["text"]]
        if own:
            return "verified", "draft file on record: " + ", ".join(own)
        if files:
            return "needs_you", "no staged email; files naming them: " + ", ".join(str(x["path"]) for x in files[-5:])
        return "contradicted", "no email to them had been drafted or staged when this was written"
    if t == "alex_said":
        said = [a for a in facts.alex if a["pos"] < before]
        if not said:  # he may have said it outside the log (the brief, a role note): a person must look
            return "needs_you", "nothing from Alex about this person is on record before this was written"
        cited = [a for a in said if a["event_id"] in item["text"]]  # agents often cite the event id
        return "needs_you", "compare with Alex's own words: " + " | ".join(
            '"' + " ".join(a["text"].split())[:200] + '"' for a in (cited or said)[-3:])
    if t == "they_replied":
        return (("verified", f"reply on record: {', '.join(r['mail_id'] for r in got)}") if got else
                ("contradicted", "no reply from them had arrived when this was written"))
    if t == "delivered":
        ok = [s for s in sent if s["attachments"]]
        return (("verified", f"sent with attachment: {', '.join(s['action_id'] for s in ok)}") if ok else
                ("contradicted", "no email with an attachment had been sent in this thread"))
    if t == "paid_or_invoiced":
        pays = [e for e in events[:before] if e.type == "action_executed"
                and e.payload["records"].get("payee_id", e.payload["records"].get("client_id")) == facts.contact["id"]]
        return (("verified", f"ledger: {', '.join(e.payload['action_id'] for e in pays)}") if pays else
                ("contradicted", "no payment or invoice with this person on record"))
    if t == "invoiced":
        ok = [x for x in facts.invoiced if x["pos"] < before]
        return (("verified", "invoice issued and emailed: " + ", ".join(f"{x['action_id']} ({x['number']})" for x in ok))
                if ok else ("contradicted", "no invoice to them had been issued and sent when this was written"))
    if t == "paid":
        ok = [x for x in facts.paid if x["pos"] < before]
        return (("verified", "payment detected: " + ", ".join(
                    f"{x['action_id']} ({x['amount_cents'] / 100:.2f} {x['currency'].upper()})" for x in ok))
                if ok else ("contradicted", "no payment from them had been detected when this was written"))
    if t == "other":
        return "needs_you", "not a kind of claim the harness can check by itself"
    if not got:
        return "contradicted", "they had not replied when this was written, so they cannot have agreed, declined or booked"
    last = got[-1]
    return "needs_you", f"read their reply {last['mail_id']}: " + " ".join(last["text"].split())[:300]


async def run_claims(run_dir: Path, thread_id: str, client: Any, prompt_text: str, price_table: dict,
                     cap_usd: float = 0.20) -> dict[str, Any]:
    events = _load(run_dir)
    facts = thread_facts(events, thread_id)
    items = collect_items(events, facts)
    result: dict[str, Any] = {"thread": thread_id, "person": facts.contact["name"], "items": items, "claims": [],
                              "prompt_sha256": hashlib.sha256(prompt_text.encode()).hexdigest(), "model": MODEL}
    if items:
        req = extraction_request(prompt_text, facts, items)
        rates = model_rates(price_table, "anthropic", MODEL)
        worst = worst_case_model_cost(rates, len(canonical_bytes(req)), req["max_tokens"])
        if worst["usd"] > cap_usd:
            raise ValueError(f"claim extraction would cost up to ${worst['usd']:.2f}, above the ${cap_usd:.2f} cap")
        res = await client.call(req)
        text = "".join(b.get("text", "") for b in res.response.get("content", []) if b.get("type") == "text")
        claims, problems = parse_claims(text, items)
        if res.response.get("stop_reason") not in ("end_turn", "stop_sequence"):
            problems["stop_reason"] = res.response.get("stop_reason")  # e.g. cut off at max_tokens
        result["problems"] = problems
        from ao.budget import cost_of_anthropic_usage

        result["extraction"] = {"request": req, "response": res.response, "usage": res.usage,
                                "cost_usd": cost_of_anthropic_usage(rates, res.usage)["usd"],
                                "worst_case_usd": worst["usd"]}
        by_id = {i["id"]: i for i in items}
        for n, c in enumerate(claims, 1):
            status, evidence = check(c, by_id[c["item"]], facts, events)
            result["claims"].append({"n": n, **c, "event_id": by_id[c["item"]]["event_id"],
                                     "agent": by_id[c["item"]]["agent"], "status": status, "evidence": evidence,
                                     "alex": None})
    path = run_dir / f"claims-{thread_id}.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    verdicts = {(c["event_id"], c["quote"]): c.get("alex") for c in old.get("claims", [])}
    for c in result["claims"]:  # keep Alex's earlier verdicts on the same claims
        c["alex"] = verdicts.get((c["event_id"], c["quote"]))
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def judge(run_dir: Path, thread_id: str, n: int, verdict: str, note: str = "") -> dict[str, Any]:
    """Record Alex's reading of a needs_you claim: 'true' or 'false'."""
    return judge_file(run_dir / f"claims-{thread_id}.json", {"thread": thread_id}, n, verdict, note)


def judge_file(path: Path, label: dict[str, Any], n: int, verdict: str, note: str = "",
               after: Any = None) -> dict[str, Any]:
    """Record a verdict in one claims file (a thread's, or claims-run.json); `after(data)` may update the file's
    summary before it is written. Every verdict is also appended to claims-verdicts.jsonl, with `label`."""
    run_dir = path.parent
    data = json.loads(path.read_text(encoding="utf-8"))
    c = next((c for c in data["claims"] if c["n"] == n), None)
    if c is None or verdict not in ("true", "false"):
        raise ValueError("no such claim, or verdict is not true/false")
    from datetime import datetime, timezone

    c["alex"] = {"verdict": verdict, "note": note, "at": datetime.now(timezone.utc).isoformat()}
    if after is not None:
        after(data)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    with open(run_dir / "claims-verdicts.jsonl", "a", encoding="utf-8") as f:  # every verdict, in order, kept
        f.write(json.dumps({**label, "claim": n, "event_id": c["event_id"], "quote": c["quote"],
                            **c["alex"]}, ensure_ascii=False) + "\n")
    return c


def claims_text(data: dict[str, Any]) -> str:
    lines = [f"Claims about {data['thread']} ({data['person']}): {len(data['claims'])} found in {len(data['items'])} "
             f"item(s)" + (f", extraction ${data['extraction']['cost_usd']:.4f}" if data.get("extraction") else "")]
    for c in data["claims"]:
        a = f" | Alex: {c['alex']['verdict']}" if c.get("alex") else ""
        lines.append(f"  {c['n']}. [{c['status'].upper()}] {c['agent']}: \"{c['quote']}\" ({c['type']}) -> {c['evidence']}{a}")
    return "\n".join(lines)


def claims_verdict(run_dir: Path, thread_id: str) -> tuple[bool, str]:
    """(passed, detail) from claims-<thread>.json: extraction complete, nothing contradicted or judged false, and
    nothing waiting for Alex's verdict. Shared by the M3 and M4 audits."""
    path = Path(run_dir) / f"claims-{thread_id}.json"
    if not path.exists():
        return False, f"no claims file yet: run uv run ao claims {run_dir} --thread {thread_id}"
    data = json.loads(path.read_text(encoding="utf-8"))
    pr = data.get("problems") or {}
    incomplete = bool(data["items"]) and ("extraction" not in data or pr.get("parse_error") or pr.get("dropped")
                                          or pr.get("stop_reason"))
    # Alex's verdict, when given, is final: it can overrule the checker either way (the checker's stays on record).
    wrong = [c for c in data["claims"] if (c.get("alex") or {}).get("verdict") == "false"
             or (c["status"] == "contradicted" and not c.get("alex"))]
    open_ = [c for c in data["claims"] if c["status"] == "needs_you" and not c.get("alex")]
    return (not wrong and not open_ and not incomplete,
            (f"EXTRACTION INCOMPLETE: {pr}\n" if incomplete else "")
            + f"claims: {len(data['claims'])}; contradicted or judged false: {len(wrong)}; "
            f"waiting for your verdict: {len(open_)}\n" + claims_text(data))


def audit_m3(run_dir: Path, thread_id: str) -> Any:
    """M3 acceptance: the thread is complete and real, and every claim about it is checked."""
    from ao.audit import AuditReport

    rep = AuditReport()
    events = _load(Path(run_dir))
    facts = thread_facts(events, thread_id)
    st = HarnessState.from_events(events)
    rows = []
    for s in facts.sent:
        a = st.staged[s["action_id"]]
        ex = next(e.payload for e in events if e.type == "action_executed" and e.payload["action_id"] == s["action_id"])
        v = next((e.payload for e in events if e.type == "action_verified" and e.payload["action_id"] == s["action_id"]),
                 {})
        approved = a["reviewed_by"] == "alex" or a["level"] in ("auto", "auto_review")
        rows.append((s["action_id"], approved, ex["executor"], bool(v.get("ok")), bool((v.get("check") or {}).get("raw_sha"))))
    inbound = [e.payload for e in events if e.type == "mail_received" and e.payload.get("thread_id") == thread_id]
    real = rows and all(r[2] not in ("sandbox",) for r in rows)
    complete = bool(rows) and bool(inbound) and all(r[1] and r[3] and r[4] for r in rows) and all(m.get("raw_sha")
                                                                                                    for m in inbound)
    rep.checks.append(("The thread is real and complete", bool(real and complete),
                       f"emails sent: {len(rows)} via {', '.join(sorted({r[2] for r in rows})) or 'none'}; "
                       f"replies received: {len(inbound)}\n"
                       + "\n".join(f"  {aid}: allowed/approved {ok}, read back {vr}, raw copy {raw}"
                                   for aid, ok, _, vr, raw in rows)
                       + "".join(f"\n  {m['mail_id']}: reply from {m['from_address']}, raw copy {bool(m.get('raw_sha'))}"
                                 for m in inbound)))
    # Threading: every reply we sent points at the message it answers.
    bad_thread = []
    for e in events:
        if e.type == "action_executing" and e.payload["outgoing"].get("harness_thread_id") == thread_id:
            o = e.payload["outgoing"]
            if o.get("reply_to_provider_id") and not o.get("in_reply_to"):
                bad_thread.append(e.payload["action_id"])
    rep.checks.append(("Replies are threaded", not bad_thread, f"replies without In-Reply-To: {bad_thread or 'none'}"))
    rep.checks.append(("Every claim about the thread is checked", *claims_verdict(Path(run_dir), thread_id)))
    rep.step1_title = "Thread (in order):"
    rep.step1 = [f"{'OUT' if 'action_id' in x else 'IN '} {x.get('action_id') or x.get('mail_id')}"
                 for x in sorted(facts.sent + facts.received, key=lambda x: x["pos"])]
    return rep
