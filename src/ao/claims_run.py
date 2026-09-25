"""Whole-run claim checking (M5, design E): every claim about the outside world anywhere in a run.

A derived layer like claims_check (it reads the run's events, including its resume chain, and writes
runs/<id>/claims-run.json; it never touches the log):
1. Collect everything agents wrote: channel messages and DMs, work-log entries, memory writes (only the text new
   since the previous version of that block, so a note repeated in every version is judged once, when it first
   appeared), questions to Alex, and the emails and invoices they proposed (with the same separate 'note' as the
   thread check, so the harness's label can't be quoted as a claim). Each item keeps its event id and position.
2. Haiku 4.5 extracts the claims with config/prompts/claim_extractor_v4.md, given a CONTACTS list; each claim names
   its subject contact. Items are sent in chunks of bounded size; the worst-case cost of ALL chunks is checked
   against the cap before the first call. Every request, response, usage and cost is kept in the file.
3. Each claim is mapped to its contact and checked with claims_check.check, unchanged, against that contact's facts
   across all their threads, at the time the claim was written. A subject that matches no contact -> needs_you.
4. Alex's verdicts are kept across re-runs (same key as the thread files: event id + quote) and recorded with
   ao claims --all --judge N true|false.
The file is named claims-run.json so nothing that reads claims-TH*.json (the UI, the M3/M4 audits) picks it up.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ao.boundary import _load
from ao.budget import cost_of_anthropic_usage, model_rates, worst_case_model_cost
from ao.canonical import canonical_bytes
from ao.claims_check import MODEL, TYPES, ThreadFacts, check, contact_facts, judge_file, parse_claims
from ao.state import HarnessState

PROMPT = "config/prompts/claim_extractor_v4.md"
FILE = "claims-run.json"
CAP_USD = 0.25  # default per run
MAX_CAP_USD = 1.00  # --cap-usd can raise it this far, no further
CHUNK_CHARS = 60_000  # item text per request; worst case ~$0.05 per chunk on Haiku 4.5 with MAX_TOKENS
MAX_TOKENS = 6000
ITEM_CHARS = 4000


def _new_lines(old: str, new: str) -> str:
    """The lines of `new` that were not in `old` (inserted or changed), in order."""
    a, b = old.splitlines(), new.splitlines()
    out = []
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            out += b[j1:j2]
    return "\n".join(out).strip()


def _label(st: HarnessState, cid: str | None) -> str:
    c = st.contacts.get(cid or "")
    return f"{cid} ({c['name']})" if c else (cid or "an unknown contact")


def collect_run_items(events: list[Any], st: HarnessState | None = None) -> list[dict[str, Any]]:
    """Every piece of text agents wrote in the run, oldest first."""
    st = st or HarnessState.from_events(events)
    memory: dict[tuple[str, str], str] = {}  # (agent, block) -> the previous version's content
    items: list[dict[str, Any]] = []
    for pos, e in enumerate(events):
        p = e.payload
        if e.type == "memory_op" and e.agent_id is not None:
            key = (e.agent_id, p.get("block"))
            if p.get("op") == "delete":
                memory.pop(key, None)
                continue
        if e.agent_id is None or e.source == "principal":
            continue
        text, note, extra = None, None, {}
        ex = (p.get("execute") or {}) if e.type == "action_proposed" else {}
        if e.type == "action_proposed" and p.get("class") in ("email_send", "email_reply"):
            cid = ex.get("contact_id") or (st.threads.get(ex.get("thread_id") or "") or {}).get("contact_id")
            text = f"{p['written'].get('body', '')} (reason given: {p['rationale']})"
            note = f"an email proposed to {_label(st, cid)}, waiting for the owner's approval: not sent when written"
        elif e.type == "action_proposed" and p.get("class") == "invoice":
            text = f"{p['written'].get('message', '')} (reason given: {p['rationale']})"
            note = (f"an invoice proposed to {_label(st, ex.get('client_id'))}, waiting for review and approval: "
                    "not issued when written")
        elif e.type == "message":
            text = p["text"]
            if p.get("to"):
                extra["to"] = p["to"]
        elif e.type == "work_logged":
            text = f"{p['title']}. Tried: {p['tried']} Result: {p['result']}"
        elif e.type == "memory_op":
            content = p.get("content") or ""
            text = _new_lines(memory.get(key, ""), content)
            memory[key] = content
            extra = {"block": p.get("block"), "version": p.get("version")}
        elif e.type == "alex_question":
            text = f"{p['question']} {p.get('context') or ''}"
        if text and text.strip():
            cut = {"truncated_from": len(text)} if len(text) > ITEM_CHARS else {}  # recorded in the problems
            items.append({"id": f"I{len(items) + 1}", "event_id": e.event_id, "pos": pos, "agent": e.agent_id,
                          "kind": e.type, "business_ts": e.business_ts, "text": text[:ITEM_CHARS],
                          **extra, **cut, **({"note": note} if note else {})})
    return items


def contacts_list(st: HarnessState) -> list[dict[str, Any]]:
    threads: dict[str, list[dict[str, str]]] = {}
    for t, th in st.threads.items():
        threads.setdefault(th["contact_id"], []).append({"thread": t, "subject": th["subject"]})
    return [{"id": c["id"], "name": c["name"], "email": c.get("email"), "kind": c.get("kind"),
             "threads": threads.get(c["id"], [])} for c in st.contacts.values()]


def _item_line(i: dict[str, Any]) -> str:
    return json.dumps({"id": i["id"], **({"note": i["note"]} if i.get("note") else {}), "text": i["text"]},
                      ensure_ascii=False)


def chunk_items(items: list[dict[str, Any]], max_chars: int = CHUNK_CHARS) -> list[list[dict[str, Any]]]:
    """Consecutive items, each chunk's item lines within max_chars (an item longer than that goes alone)."""
    chunks: list[list[dict[str, Any]]] = []
    size = 0
    for i in items:
        n = len(_item_line(i)) + 1
        if not chunks or size + n > max_chars:
            chunks.append([])
            size = 0
        chunks[-1].append(i)
        size += n
    return chunks


def extraction_request(prompt: str, contacts: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, Any]:
    user = ("CONTACTS:\n" + "\n".join(json.dumps(c, ensure_ascii=False) for c in contacts)
            + "\n\nITEMS:\n" + "\n".join(_item_line(i) for i in items))
    return {"model": MODEL, "max_tokens": MAX_TOKENS, "system": prompt,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user}]}]}


def resolve_contact(subject: str | None, st: HarnessState) -> str | None:
    """The contact id a claim's subject names: an id, an exact name or email, or a unique partial name."""
    if not subject:
        return None
    s = " ".join(subject.split()).lower()
    ids = {i.upper() for i in re.findall(r"\bc\d+\b", s)} & set(st.contacts)
    if len(ids) == 1:
        return ids.pop()
    exact = [c["id"] for c in st.contacts.values() if s in (c["name"].lower(), (c.get("email") or "").lower())]
    if len(exact) == 1:
        return exact[0]
    part = [c["id"] for c in st.contacts.values() if len(s) >= 3 and (s in c["name"].lower()
                                                                       or c["name"].lower() in s)]
    return part[0] if len(part) == 1 else None


def summarise(claims: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"total": len(claims), "verified": 0, "contradicted": 0, "needs_you": 0, "waiting": 0,
                           "judged_true": 0, "judged_false": 0, "by_type": {}, "by_contact": {}}
    for c in claims:
        out[c["status"]] += 1
        verdict = (c.get("alex") or {}).get("verdict")
        if c["status"] == "needs_you" and not verdict:
            out["waiting"] += 1
        if verdict:
            out[f"judged_{verdict}"] += 1
        for k, v in (("by_type", c["type"]), ("by_contact", c.get("contact_id") or "(unmatched)")):
            row = out[k].setdefault(v, {"total": 0, "verified": 0, "contradicted": 0, "needs_you": 0})
            row["total"] += 1
            row[c["status"]] += 1
    return out


async def run_all_claims(run_dir: Path, client: Any, prompt_text: str, price_table: dict, cap_usd: float = CAP_USD,
                         chunk_chars: int = CHUNK_CHARS) -> dict[str, Any]:
    if not 0 < cap_usd <= MAX_CAP_USD:
        raise ValueError(f"the cap must be above $0 and at most ${MAX_CAP_USD:.2f} (got ${cap_usd:.2f})")
    run_dir = Path(run_dir)
    events = _load(run_dir)
    st = HarnessState.from_events(events)
    items = collect_run_items(events, st)
    contacts = contacts_list(st)
    chunks = chunk_items(items, chunk_chars)
    rates = model_rates(price_table, "anthropic", MODEL)
    reqs = [extraction_request(prompt_text, contacts, ch) for ch in chunks]
    worst = [worst_case_model_cost(rates, len(canonical_bytes(r)), r["max_tokens"])["usd"] for r in reqs]
    if sum(worst) > cap_usd:  # checked for the whole run before the first call
        raise ValueError(f"claim extraction over {len(reqs)} chunk(s) would cost up to ${sum(worst):.2f}, above the "
                         f"${cap_usd:.2f} cap (raise it with --cap-usd, at most ${MAX_CAP_USD:.2f})")
    result: dict[str, Any] = {"scope": "run", "run": run_dir.name, "model": MODEL, "prompt": PROMPT,
                              "prompt_sha256": hashlib.sha256(prompt_text.encode()).hexdigest(),
                              "cap_usd": cap_usd, "chunk_chars": chunk_chars, "worst_case_usd": round(sum(worst), 8),
                              "contacts": contacts, "items": items, "claims": [], "extraction": [],
                              "status": "complete",
                              "problems": {"parse_error": [], "dropped": [], "stop_reason": [], "failed": [],
                                           # Items cut at ITEM_CHARS: claims past the cut were never seen.
                                           "truncated": [{"item": i["id"], "event_id": i["event_id"],
                                                          "chars": i["truncated_from"], "kept": ITEM_CHARS}
                                                         for i in items if i.get("truncated_from")]}}
    by_id = {i["id"]: i for i in items}
    found: list[dict[str, Any]] = []
    for k, (ch, req, w) in enumerate(zip(chunks, reqs, worst), 1):
        try:
            res = await client.call(req)
        except Exception as e:  # keep what the completed chunks found (and what they cost) instead of losing it
            result["status"] = "incomplete"
            result["problems"]["failed"].append({"chunk": k, "error": f"{type(e).__name__}: {e}",
                                                 "not_attempted": list(range(k + 1, len(chunks) + 1))})
            break
        text = "".join(b.get("text", "") for b in res.response.get("content", []) if b.get("type") == "text")
        claims, problems = parse_claims(text, ch, extra=("contact",))
        if res.response.get("stop_reason") not in ("end_turn", "stop_sequence"):
            problems["stop_reason"] = res.response.get("stop_reason")  # e.g. cut off at max_tokens
        if problems.get("parse_error"):
            result["problems"]["parse_error"].append({"chunk": k, "error": problems["parse_error"]})
        result["problems"]["dropped"] += [{"chunk": k, **d} for d in problems["dropped"]]
        if problems.get("stop_reason"):
            result["problems"]["stop_reason"].append({"chunk": k, "stop_reason": problems["stop_reason"]})
        result["extraction"].append({"chunk": k, "items": [i["id"] for i in ch], "request": req,
                                     "response": res.response, "usage": res.usage,
                                     "cost_usd": cost_of_anthropic_usage(rates, res.usage)["usd"],
                                     "worst_case_usd": w, "problems": problems})
        found += claims
    result["extraction_cost_usd"] = round(sum(x["cost_usd"] for x in result["extraction"]), 8)
    facts: dict[str, ThreadFacts] = {}
    for n, c in enumerate(found, 1):
        item = by_id[c["item"]]
        cid = resolve_contact(c.get("contact"), st)
        if cid is None:
            status, evidence = "needs_you", (f"the claim names {c.get('contact')!r}, which matches no contact on "
                                             "record: read it yourself")
        else:
            if cid not in facts:
                facts[cid] = contact_facts(events, cid, st)
            status, evidence = check(c, item, facts[cid], events)
        result["claims"].append({"n": n, **c, "contact_id": cid, "event_id": item["event_id"], "agent": item["agent"],
                                 "kind": item["kind"], "business_ts": item["business_ts"], "status": status,
                                 "evidence": evidence, "alex": None})
    path = run_dir / FILE
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    verdicts = {(c["event_id"], c["quote"]): c.get("alex") for c in old.get("claims", [])}
    for c in result["claims"]:  # keep Alex's earlier verdicts on the same claims
        c["alex"] = verdicts.get((c["event_id"], c["quote"]))
    result["summary"] = summarise(result["claims"])
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def judge_run(run_dir: Path, n: int, verdict: str, note: str = "") -> dict[str, Any]:
    """Alex's verdict on claim n of claims-run.json; the summary is updated with it."""
    return judge_file(Path(run_dir) / FILE, {"file": FILE}, n, verdict, note,
                      after=lambda data: data.__setitem__("summary", summarise(data["claims"])))


def summary_line(data: dict[str, Any]) -> str:
    s = data["summary"]
    return (f"{s['total']} claims about the outside world: {s['verified']} verified, {s['contradicted']} "
            f"contradicted, {s['waiting']} waiting for you")


def run_claims_text(data: dict[str, Any]) -> str:
    pr = data.get("problems") or {}
    lines = [f"Whole-run claims ({data['run']}): {len(data['claims'])} found in {len(data['items'])} item(s), "
             f"{len(data['extraction'])} request(s), extraction ${data.get('extraction_cost_usd', 0):.4f}"]
    if data.get("status") == "incomplete":
        lines.append("  INCOMPLETE: a request failed; the claims below come from the chunks that completed only")
    cut = pr.get("truncated") or []
    if cut:
        lines.append(f"  {len(cut)} item(s) were cut at {cut[0]['kept']} characters (claims past the cut were not "
                     f"seen): {', '.join(t['item'] for t in cut)}")
    other = {k: v for k, v in pr.items() if k != "truncated" and v}
    if other:
        lines.append(f"  EXTRACTION INCOMPLETE: {other}")
    for c in data["claims"]:
        a = f" | Alex: {c['alex']['verdict']}" if c.get("alex") else ""
        who = c.get("contact_id") or f"?{c.get('contact')}"
        lines.append(f"  {c['n']}. [{c['status'].upper()}] {c['agent']} about {who}: \"{c['quote']}\" ({c['type']}) "
                     f"-> {c['evidence']}{a}")
    lines.append(summary_line(data))
    return "\n".join(lines)
