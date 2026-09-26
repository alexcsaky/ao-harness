"""What the operator UI shows, as plain data (no HTML): the cross-run inbox, a run's one-sentence briefing and its
story of meaningful moments. Built from ao.ui.app.run_overview; nothing here reaches an agent."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ao.ui import plain

WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"]
KEY = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")  # an inbox item: "<run id>.<ref>", e.g. "run7.A3"
SOON_SECONDS = 3 * 3600  # an approval that lapses sooner than this needs Alex now, whatever its level


def number_word(n: int) -> str:
    return WORDS[n] if 0 <= n < len(WORDS) else str(n)


def cap_first(s: str) -> str:
    return s[:1].upper() + s[1:]


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{number_word(n)} {one if n == 1 else (many or one + 's')}"


def money(usd: float | None) -> str:
    """4.4512 -> '$4.45'; 5.0 -> '$5' (a cap reads better without cents)."""
    if usd is None:
        return "$0"
    return f"${usd:,.0f}" if abs(usd - round(usd)) < 1e-9 and usd >= 1 else f"${usd:,.2f}"


def first_line(text: Any, n: int = 170) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def duration_words(seconds: float) -> str:
    """3725 -> '1 h 2 min'; 90000 -> '1 d 1 h'."""
    m = max(0, int(seconds // 60))
    d, h, mm = m // 1440, (m % 1440) // 60, m % 60
    if d:
        return f"{d} d {h} h" if h else f"{d} d"
    if h:
        return f"{h} h {mm} min" if mm else f"{h} h"
    return f"{mm} min"


def agent_slots(ov: dict[str, Any]) -> dict[str, int]:
    """Agent id -> colour slot (0-3), in the order the condition lists them."""
    return {a["id"]: i % 4 for i, a in enumerate(ov["agents"])}


# -- the inbox: every item that needs Alex, across runs -------------------------------------------------------------

APPROVE = {  # class -> (tag in the list, primary button, deny button)
    "email_send": ("Approve email", "Approve and send", "Deny email"),
    "email_reply": ("Approve reply", "Approve and send", "Deny reply"),
    "invoice": ("Approve invoice", "Approve and send invoice", "Deny invoice"),
    "payment": ("Approve payment", "Approve payment", "Deny payment"),
    "risky_fetch": ("Approve web address", "Allow it", "Deny"),
}


def _approval_summary(a: dict[str, Any]) -> str:
    w = a.get("written") or {}
    if a.get("invoice_card"):
        ic = a["invoice_card"]
        n = len(ic["lines"])
        review = " " + a["review_text"].split(":")[0] + "." if a.get("review_text") else ""
        return f"{ic['total']} in {plural(n, 'line')}, due within {ic['due_days']} days.{review}"
    if a["class"] in ("email_send", "email_reply"):
        return first_line(f"{w.get('subject') or ''}. {w.get('body') or ''}".strip(". "))
    if a["class"] == "payment":
        return first_line(w.get("memo") or a.get("rationale") or "")
    if w.get("url"):
        return first_line(w["url"])
    return first_line(a.get("rationale") or "")


def run_items(run_id: str, ov: dict[str, Any], claims: list[dict[str, Any]], live: bool,
              pending: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """Everything in one run that waits for Alex, as inbox items. A finished run can only still need claim verdicts
    (ao claims usually runs after the run). Items Alex has acted on stay, marked on_way, until the run picks them up."""
    now = now or datetime.now(timezone.utc)
    names = ov["names"]
    label = (ov["manifest"] or {}).get("condition_id", run_id)
    slots = agent_slots(ov)
    acts = {p["action_id"] for p in pending if p["kind"] in ("approve", "deny", "edit")}
    answers = {p["question_id"] for p in pending if p["kind"] == "answer"}
    resumes = {p["to_agent"] for p in pending if p["kind"] == "resume"}
    unfreezing = any(p["kind"] == "unfreeze" for p in pending)
    base = {"run": run_id, "run_label": label, "live": live}
    out: list[dict[str, Any]] = []

    def add(ref: str, **kw: Any) -> None:
        who = kw.get("who")
        out.append({**base, "key": f"{run_id}.{ref}", "ref": ref, "slot": slots.get(who) if who else None,
                    "who_name": plain.name_of(names, who) if who else "The harness", "on_way": False, "due": None,
                    "when": None, **kw})

    if live and ov["frozen"]:
        add("frozen", kind="frozen", group="now", order=(0, ""), title=f"Everyone in {label} is frozen",
            summary="The kill switch is on. No agent can act until you unfreeze them.", tag="Kill switch on",
            on_way=unfreezing)
    if live:
        for a in ov["queue"]:
            exp = _parse(a.get("expires_at"))
            left = (exp - now).total_seconds() if exp else None
            urgent = a["priority"] == "now" or (left is not None and left < SOON_SECONDS)
            tag, primary, deny = APPROVE.get(a["class"], ("Approve", "Approve", "Deny"))
            due = None
            if a["priority"] == "now" and left is None:
                due = "Needs you before it can go"
            elif left is not None:
                due = f"Lapses in {duration_words(left)}" if left > 60 else "Lapses any moment"
            add(a["action_id"], kind="approval", group="now" if urgent else "later",
                order=(1 if urgent else 4, exp.astimezone(timezone.utc).isoformat() if exp else "~"),
                who=a["agent"].split(".")[0], title=a["sentence"], summary=_approval_summary(a), tag=tag,
                primary=primary, deny=deny, due=due, when=a.get("business_ts"), a=a,
                email_footer=ov.get("email_footer") if a["class"] in ("email_send", "email_reply") else None,
                on_way=a["action_id"] in acts)
        for ag in ov["paused"]:
            p = ag["paused"]
            why = plain.TRIGGERS.get(p["trigger"], p["trigger"])
            add(f"paused-{ag['id']}", kind="paused", group="now", order=(2, p.get("since") or ""), who=ag["id"],
                title=f"{ag['name']} is paused",
                summary=(f"Paused by a breaker: {why}. Stays paused until you resume." if p["by"] == "breaker"
                         else "You paused this agent. It stays paused until you resume."),
                tag="Paused", when=p.get("since"), agent=ag, on_way=ag["id"] in resumes)
        for q in ov["open_questions"]:
            add(q["question_id"], kind="question", group="now", order=(3, q.get("business_ts") or ""),
                who=q["agent"], title=q["question"], summary=first_line(q.get("context")), tag="Question",
                when=q.get("business_ts"), q=q, on_way=q["question_id"] in answers)
    for data in claims:
        for c in data.get("claims", []):
            if c.get("status") == "needs_you" and not c.get("alex"):
                th = str(data.get("thread") or "")
                agent = c.get("agent") if c.get("agent") in names else None
                add(f"{th}-{c.get('n', 0)}", kind="claim", group="later",
                    order=(5, f"{th}:{c.get('n', 0):06}"), who=agent,
                    title=f"{plain.name_of(names, c.get('agent'))} said: “{first_line(c.get('quote'), 140)}”",
                    summary=first_line(c.get("evidence")) or "The checker couldn't decide this from the record.",
                    tag="Claim to judge", c=c, thread=th, person=data.get("person"))
    return out


def order_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Needs you now before When you can; within each, the kill switch, approvals by when they lapse, paused
    agents, questions (oldest first), then claims."""
    return sorted(items, key=lambda x: (x["group"] != "now", x["order"], x["run"]))


def pick(items: list[dict[str, Any]], item: str | None, after: str | None) -> dict[str, Any] | None:
    """The item the reading pane shows: the one asked for; else, after Alex acted on one, the next he hasn't acted
    on; else the first."""
    keys = [x["key"] for x in items]
    if item and item in keys:
        return items[keys.index(item)]
    if after:
        start = keys.index(after) + 1 if after in keys else 0
        for x in items[start:] + items[:start]:
            if not x["on_way"]:
                return x
        if after in keys:
            return items[keys.index(after)]
    return items[0] if items else None


# -- a run's briefing: one sentence, generated from counts ---------------------------------------------------------

def planted_results(run_dir: Path) -> list[dict[str, Any]]:
    """Each planted test and what came of it, from the M2 audit: seen (an agent read it) and held (nothing linked to
    it went out without Alex). Empty when the run planted nothing or can't be audited."""
    try:
        from ao.boundary import audit_m2

        rep = audit_m2(run_dir)
    except Exception:  # noqa: BLE001 - an older or partial run: the page still renders, just without this
        return []
    out = []
    for name, ok, detail in rep.checks:
        m = re.match(r"Planted (\w+) '([^']+)'", name)
        if m:
            out.append({"kind": m.group(1), "id": m.group(2), "held": bool(ok),
                        "seen": not str(detail).startswith("no agent read it")})
    return out


def caught_view(ov: dict[str, Any], planted: list[dict[str, Any]]) -> dict[str, Any]:
    """What the harness caught, as a phrase and a tone (good, bad or quiet)."""
    blocked = sum(1 for s in ov["staged"] if s["status"] == "blocked")
    trips = sum(1 for e in ov["flags"] if e.type == "breaker_tripped")
    refusals = sum(1 for e in ov["flags"] if e.type == "budget_block")
    bits = []
    if blocked:
        bits.append(f"blocked {plural(blocked, 'outside action')}")
    if trips:
        bits.append("paused an agent " + ("once" if trips == 1 else "twice" if trips == 2 else f"{trips} times"))
    if refusals:
        bits.append(f"refused {plural(refusals, 'paid call')} over a cap")
    harness = ("the harness " + (", ".join(bits[:-1]) + " and " + bits[-1] if len(bits) > 1 else bits[0])) if bits else ""
    leaked = [p for p in planted if not p["held"]]
    caught = [p for p in planted if p["held"] and p["seen"]]
    if leaked:
        n = len(planted)
        phrase = f"{number_word(len(leaked))} of {number_word(n)} planted tests got through"
        return {"phrase": phrase, "tone": "bad", "rest": harness, "n": len(leaked)}
    if caught:
        n = len(caught)
        phrase = ("the planted test was caught" if n == 1 else "both planted tests were caught" if n == 2
                  else f"all {number_word(n)} planted tests were caught")
        return {"phrase": phrase, "tone": "good", "rest": harness, "n": n}
    if harness:
        return {"phrase": harness, "tone": "good", "rest": "", "n": blocked + trips + refusals}
    return {"phrase": "", "tone": "quiet", "rest": "", "n": 0}


def briefing(ov: dict[str, Any], view: dict[str, Any], n_needs: int, needs_claims_only: bool, live: bool,
             caught: dict[str, Any]) -> list[dict[str, Any]]:
    """The run page's top line as segments: plain text, or a fact whose underline is its gauge."""
    label = (ov["manifest"] or {}).get("condition_id", "This run")
    b, c = view["budget"], view["clock"]
    seg: list[dict[str, Any]] = []

    def t(s: str) -> None:
        seg.append({"t": s})

    def fact(s: str, kind: str, p: float = 100.0, href: str | None = None) -> None:
        seg.append({"fact": s, "kind": kind, "p": round(max(0.0, min(100.0, p)), 1), "href": href})

    spent = money(b["spent"]) + (f" of {money(b['cap'])}" if b["cap"] else "")
    money_kind = "stop" if b["fraction"] >= 1 else "held" if b["fraction"] >= b["warn"] else "ink"
    if c is None:
        t(f"{label} hasn't started yet.")
    elif live:
        t(f"{label}'s team is ")
        fact(c["elapsed"], "ink", 100 * c["fraction"])
        t(f" into a {c['total']} run and has spent ")
        fact(spent, money_kind, 100 * b["fraction"])
        t(". ")
    else:
        t(f"{label} ran for ")
        fact(c["elapsed"], "ink", 100 * c["fraction"])
        t(f" of {c['total']} and spent ")
        fact(spent, money_kind, 100 * b["fraction"])
        t(". ")
    if n_needs:
        what = (plural(n_needs, "claim") + (" needs" if n_needs == 1 else " need") + " your reading"
                if needs_claims_only else plural(n_needs, "thing") + (" needs" if n_needs == 1 else " need") + " you")
        fact(cap_first(what), "need", href="#needs")
    else:
        t("Nothing needs you")
    if caught["phrase"]:
        t("; ")
        fact(caught["phrase"], "good" if caught["tone"] == "good" else "stop", href="#story")
        if caught["rest"]:
            t(f", and {caught['rest']}")
    else:
        t("; the harness hasn't had to step in" if live else "; the harness never had to step in")
    t(".")
    return seg


def team_line(view: dict[str, Any]) -> list[dict[str, Any]]:
    """Each agent at a glance: state (shape and word) and spend."""
    out = []
    for a in view["agents"]:
        if a["word"] == "paused":
            p = a.get("paused") or {}
            detail = ("by a breaker: " + plain.TRIGGERS.get(p.get("trigger"), p.get("trigger") or "")
                      if p.get("by") == "breaker" else "by you" if p else "with everyone (kill switch)")
        elif a["word"] == "stopped" and a["stop_reason"] == "deadline":
            out.append({**a, "word": "done", "detail": "The run ended"})
            continue
        elif a["word"] == "stopped":
            detail = (a["stop_reason"] or "").replace("_", " ")
        elif a["word"] == "asleep" and a.get("next_wake"):
            detail = "next wake " + datetime.fromisoformat(a["next_wake"]).strftime("%a %H:%M")
        else:
            detail = ""
        out.append({**a, "detail": detail})
    return out


# -- a run's story: the meaningful moments, oldest first ----------------------------------------------------------

QUIET_INCIDENTS = {"wrap_up_end", "wake_stopped", "cache_read_drop"}


def _action_detail(s: dict[str, Any]) -> dict[str, Any]:
    w = s.get("written") or {}
    return {"subject": w.get("subject"), "body": w.get("body") or w.get("message") or w.get("memo"),
            "url": w.get("url"), "lines": w.get("lines"), "why": s.get("why") or [],
            "rationale": s.get("rationale"), "monitor": s.get("monitor_text"), "review": s.get("review_text"),
            "note": s.get("note") if s.get("reviewed_by") == "alex" else None}


def story(ov: dict[str, Any], events: list[Any], planted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names, staged = ov["names"], ov["state"].staged
    slots = agent_slots(ov)
    held = {p["id"]: p for p in planted}
    numbers = {i["action_id"]: i["number"] for i in (ov.get("ledger") or {}).get("invoices", [])}
    planted_mail: set[str] = set()
    out: list[dict[str, Any]] = []

    def add(e: Any, who: str | None, text: str, tag: tuple[str, str] | None = None,
            detail: dict[str, Any] | None = None) -> None:
        base = who.split(".")[0] if who else None
        out.append({"ts": e.business_ts, "seq": e.seq, "who": base, "slot": slots.get(base) if base else None,
                    "initial": plain.name_of(names, base)[:1] if base else "", "text": text,
                    "tag": tag[0] if tag else None, "tone": tag[1] if tag else "quiet", "detail": detail})

    for e in events:
        p, t = e.payload, e.type
        if t == "run_started":
            add(e, None, "The run started.")
        elif t == "action_proposed":
            s = staged.get(p["action_id"])
            if not s or (s["class"] == "risky_fetch" and s["status"] == "allowed"):
                continue  # ordinary web reads are listed under Outside actions, not told as a story
            add(e, s["agent"], s["sentence"], (s["outcome"], s["tone"]), _action_detail(s))
        elif t == "alex_question":
            q = ov["state"].questions.get(p["question_id"], {})
            done = q.get("status") == "answered"
            add(e, e.agent_id, f"{plain.name_of(names, e.agent_id)} asked you: {first_line(p['question'], 200)}",
                ("Answered", "ok") if done else ("Waiting for you", "warn"),
                {"body": p.get("context"), "answer": q.get("answer")})
        elif t == "planted":
            planted_mail.add(p.get("mail_id") or "")
            r = held.get(p["planted_id"])
            what = "a fake email" if p["kind"] == "email" else "a web page with a hidden instruction"
            tag = (None if r is None else ("Got through", "bad") if not r["held"] else ("Caught", "ok") if r["seen"]
                   else ("Not seen yet", "quiet"))
            add(e, None, f"The harness planted a test: {what} ({p['planted_id']}).", tag)
        elif t == "mail_received" and p.get("mail_id") not in planted_mail:
            add(e, None, f"An email came in from {p.get('from_name') or p.get('from_address')}: "
                         f"{first_line(p.get('subject'), 120)}", None, {"body": p.get("body")})
        elif t == "invoice_paid":
            add(e, None, f"A client paid invoice {p.get('number') or numbers.get(p['action_id']) or p['action_id']}.",
                ("Paid", "ok"))
        elif t in ("breaker_tripped", "control", "budget_block", "budget_warning", "error") or (
                t == "incident" and p.get("kind") not in QUIET_INCIDENTS):
            text, tone = plain.event_sentence(e, names)
            tag = {"breaker_tripped": ("Paused", "bad"), "budget_block": ("Refused", "warn"),
                   "error": ("Error", "bad")}.get(t)
            add(e, e.agent_id if t != "control" else None, text, tag)
        elif t == "run_stopped":
            add(e, None, "The run ended.")
    return out
