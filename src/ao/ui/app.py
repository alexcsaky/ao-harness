"""Operator interface (FastAPI + server-rendered HTML).

Reads each run's database in SQLite read-only mode, binds to 127.0.0.1 only,
rejects foreign Host headers, and autoescapes everything (agent and web text
may contain HTML). Its only write path is Alex's inbox (ao.inbox): posting as
Alex and answering questions. Those POSTs need a per-process CSRF token and
never touch the event store; the runner records them as principal events.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from urllib.parse import parse_qs
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ao.clock import to_business
from ao.cost import cost_report
from ao.inbox import Inbox
from ao.ledger import ledger_from_events
from ao.money import Money
from ao.state import HarnessState
from ao.trackrecord import track_record
from ao.ui import plain
from ao.store.eventstore import EventReader

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, sort_keys=True)
TEMPLATES.env.filters["short"] = lambda s, n=12: (s or "")[-n:]
TEMPLATES.env.filters["hm"] = lambda ts: datetime.fromisoformat(ts).strftime("%a %H:%M") if ts else ""


RUN_ID = re.compile(r"[A-Za-z0-9_-]+")


def _code_parts(line: str) -> list[tuple[str, bool]]:
    """A markdown bullet from ao.compare ("- config `a.b`: x") as (text, is_code) parts, for escaped rendering."""
    return [(t, i % 2 == 1) for i, t in enumerate(line.removeprefix("- ").split("`")) if t]


def _open(runs_dir: Path, run_id: str) -> EventReader:
    if not RUN_ID.fullmatch(run_id):  # also rules out Windows drive paths like "D:x"
        raise HTTPException(404)
    d = runs_dir / run_id
    if not (d / "events.db").exists():
        raise HTTPException(404, "no such run")
    return EventReader(d)


def run_overview(r: EventReader) -> dict[str, Any]:
    manifest = next((e for e in r.events(types=["run_manifest"])), None)
    started = next((e for e in r.events(types=["run_started"])), None)
    stopped = next((e for e in r.events(types=["run_stopped"])), None)
    forward = next((e for e in r.events(types=["lineage_forward"])), None)  # continued or resumed elsewhere
    settles = r.events(types=["budget_settle"])
    totals = settles[-1].payload["totals"] if settles else None
    agents = []
    if manifest:
        for aid, m in manifest.payload["models"].items():
            evs = r.events(agent_id=aid, types=["wake_started", "wake_ended", "wake_scheduled"])
            last_start = next((e for e in reversed(evs) if e.type == "wake_started"), None)
            last_end = next((e for e in reversed(evs) if e.type == "wake_ended"), None)
            sched = next((e for e in reversed(evs) if e.type == "wake_scheduled"), None)
            awake = bool(last_start and (not last_end or last_end.seq < last_start.seq)) and not stopped
            agents.append({"id": aid, "model": f"{m['provider']}/{m['model_id']}", "awake": awake,
                           "wakes": sum(1 for e in evs if e.type == "wake_started"),
                           "next_wake": (to_business(datetime.fromisoformat(sched.payload["at"]),
                                                     manifest.payload["config"]["org"]["timezone"]).isoformat()
                                         if sched and not awake and not stopped else None),
                           "stop_reason": stopped.payload["stop_reasons"].get(aid) if stopped else None})
    flags = r.events(types=["incident", "error", "budget_block", "budget_warning", "schedule_gap", "breaker_tripped",
                            "control"])
    all_events = r.events()
    state = HarnessState.from_events(all_events)
    # Blocked actions and monitor scores are shown with each outside action, not repeated here.
    flags.sort(key=lambda e: e.seq)
    outside = (manifest.payload["config"].get("outside") if manifest else None) or {}
    names = ({a["id"]: a["display_name"] for a in manifest.payload["config"]["agents"]} if manifest else {})
    if manifest:
        p = manifest.payload["config"]["principal"]
        names[p["id"]] = "You"
    staged = sorted(state.staged.values(), key=lambda s: int(s["action_id"][1:]))
    for s in staged:  # plain-language view of every outside action
        s["sentence"] = plain.action_sentence(s, names)
        s["why"] = plain.why_here(s)
        s["monitor_text"] = plain.monitor_summary(s.get("monitor"))
        s["outcome"], s["tone"] = plain.outcome(s, names)
        s["review_text"] = plain.review_sentence(s, names)
        if s["class"] == "invoice":
            s["invoice_card"] = _invoice_card(s, outside)
        s["editable"] = {k: v for k, v in s["written"].items() if isinstance(v, str)}
    queue = sorted((s for s in staged if s["status"] == "queued"),
                   key=lambda s: (s["priority"] != "now", int(s["action_id"][1:])))
    review_after = [s for s in staged if s["status"] == "executed" and s["level"] == "auto_review"]
    caps = {a["id"]: a["daily_cap_usd"] for a in manifest.payload["config"]["agents"]} if manifest else {}
    day = totals["day"] if totals else None
    for a in agents:
        a["name"] = names.get(a["id"], a["id"])
        a["claims"] = [c["claim_id"] + " " + c["key"] for c in state.active_claims() if c["owner"] == a["id"]]
        a["spent_today"] = state.spend_agent_day.get(a["id"], {}).get(day, 0.0) if day else 0.0
        a["cap"] = caps.get(a["id"])
        a["paused"] = state.paused.get(a["id"])
        if a["stop_reason"]:
            a["status"], a["tone"] = f"Stopped ({a['stop_reason'].replace('_', ' ')})", "quiet"
        elif state.frozen:
            a["status"], a["tone"] = "Frozen with everyone else", "bad"
        elif a["paused"]:
            a["status"], a["tone"] = f"Paused: {plain.TRIGGERS.get(a['paused']['trigger'], a['paused']['trigger'])}", "bad"
        elif a["awake"]:
            a["status"], a["tone"] = "Working now", "ok"
        else:
            a["status"], a["tone"] = "Asleep", "quiet"
    notices = []
    for e in flags:
        sentence, tone = plain.event_sentence(e, names)
        notices.append({"seq": e.seq, "ts": e.business_ts, "sentence": sentence, "tone": tone, "type": e.type})
    open_q = [q for q in state.questions.values() if q["status"] == "open"]
    extra = _m3_view(r, state, names, manifest.payload if manifest else None)
    return {**extra, "ledger": _ledger_view(all_events, state), "continued_in": forward.payload["continued_in"] if forward else None, "queue": queue, "review_after": review_after, "frozen": state.frozen, "staged": staged,
            "names": names, "open_questions": open_q, "notices": notices,
            "paused": [a for a in agents if a["paused"] and not a["stop_reason"]],
            "track": track_record(r.events(types=["item_reviewed", "subagent_reviewed"])),
            "state": state, "manifest": manifest.payload if manifest else None, "started": started, "stopped": stopped,
            "totals": totals, "agents": agents, "flags": flags,
            "channel": r.events(types=["message"]),
            "caps": manifest.payload["config"]["budget"] if manifest else None}


def _invoice_card(s: dict[str, Any], outside: dict[str, Any]) -> dict[str, Any]:
    """An invoice as the client will see it (M4): what Alex approves on the card."""
    ex = s.get("execute") or {}
    inv_cfg, email_cfg = outside.get("invoicing") or {}, outside.get("email") or {}
    lines = [{"description": ln["description"], "amount": Money.of(ln["amount_usd"])} for ln in ex.get("lines") or []]
    total = Money(sum(ln["amount"].cents for ln in lines))
    t = s.get("target") or {}
    return {"client": t.get("name") or ex.get("client_id") or "an unknown client", "email": t.get("email"),
            "job_id": ex.get("job_id"), "lines": [{**ln, "amount": str(ln["amount"])} for ln in lines],
            "total": str(total), "due_days": ex.get("due_days") or inv_cfg.get("days_until_due") or 14,
            "message": ex.get("message") or "",
            "invoicing": plain.PROVIDERS.get(inv_cfg.get("provider"), inv_cfg.get("provider") or "the invoicing service"),
            "email_provider": plain.PROVIDERS.get(email_cfg.get("provider"),
                                                  email_cfg.get("provider") or "the email service"),
            "footer": email_cfg.get("footer")}


def _ledger_view(events: list[Any], state: HarnessState) -> dict[str, Any] | None:
    """The harness's own ledger (M4), in plain words. None when the run has no invoices."""
    led = ledger_from_events(events)
    if not led.invoices and not led.issues:
        return None
    clients = {cid: c["name"] for cid, c in state.contacts.items()}
    invoices = [{"action_id": inv.action_id, "number": inv.number or inv.invoice_id,
                 "client": clients.get(inv.client_id, inv.client_id), "client_id": inv.client_id,
                 "total": str(inv.total), "status": inv.status, "paid": str(inv.paid) if inv.paid else None}
                for inv in led.invoices.values()]
    # Debit-positive in the ledger; revenue is a credit, shown here as a positive amount earned.
    balances = [{"account": plain.ledger_account(acct, clients), "raw": acct,
                 "amount": str(Money(-v if acct == "revenue" else v, cur))}
                for (acct, cur), v in led.balances().items()]
    return {"invoices": invoices, "balances": balances, "problems": led.problems()}


def _hosted_link(url: Any) -> str | None:
    """Only a plain https link from the invoicing service becomes clickable."""
    return url if isinstance(url, str) and url.startswith("https://") else None


def _m3_view(r: EventReader, state: HarnessState, names: dict[str, str], manifest: dict | None) -> dict[str, Any]:
    """Email threads (both directions, with read-back results), client jobs and their outbound traffic."""
    outside = (manifest or {}).get("config", {}).get("outside") or {}
    email_cfg = outside.get("email") or {}
    verified = {e.payload["action_id"]: e.payload for e in r.events(types=["action_verified"])}
    executed = {e.payload["action_id"]: e for e in r.events(types=["action_executed"])}
    mails = {e.payload["mail_id"]: e for e in r.events(types=["mail_received"])}
    threads = []
    for th in state.threads.values():
        items = []
        for m in th.get("messages", []):
            if m["direction"] == "out":
                s = state.staged.get(m["action_id"], {})
                v = verified.get(m["action_id"], {})
                ex = executed.get(m["action_id"])
                inv = s.get("invoice") if s.get("class") == "invoice" else None
                x = s.get("execute") or {}
                items.append({"dir": "out", "id": m["action_id"], "ts": m["business_ts"],
                              "who": names.get(s.get("agent", "").split(".")[0], s.get("agent")),
                              "subject": x.get("subject") or (s.get("outgoing") or {}).get("subject"),
                              "text": x.get("body") if inv is None else x.get("message"),
                              "invoice": {"number": inv.get("number") or inv.get("invoice_id"),
                                          "total": str(Money(inv["total_cents"], inv["currency"])),
                                          "status": inv.get("status"), "url": _hosted_link(inv.get("hosted_url"))}
                              if inv else None,
                              "ok": v.get("ok"), "raw": (v.get("check") or {}).get("raw_sha"),
                              "provider": ex.payload["executor"] if ex else None,
                              "added": (v.get("check") or {}).get("provider_added_text")})
            else:
                e = mails.get(m["mail_id"])
                p = e.payload if e else {}
                items.append({"dir": "in", "id": m["mail_id"], "ts": m["business_ts"], "who": p.get("from_address"),
                              "subject": p.get("subject"), "text": p.get("body"), "raw": p.get("raw_sha")})
        c = state.contacts.get(th["contact_id"], {})
        threads.append({"id": th["thread_id"], "contact": c.get("name"), "email": c.get("email"),
                        "opted_out": c.get("opted_out"), "owner": names.get(th.get("owner"), th.get("owner")),
                        "subject": th["subject"], "messages": items})
    jobs = []
    tool_calls = [e for e in r.events(types=["tool_call"]) if e.payload["name"] in ("job_exec", "job_codex")]
    egress = r.events(types=["egress_request"])
    for j in state.jobs.values():
        runs_ = [{"seq": e.seq, "ts": e.business_ts, "tool": e.payload["name"],
                  "what": e.payload["args"].get("command") or e.payload["args"].get("task", ""),
                  "result": e.payload["digest"], "trace": (e.payload.get("raw_blobs") or {}).get("trace")}
                 for e in tool_calls if e.payload["args"].get("job_id") == j["job_id"]]
        out = [e.payload for e in egress if str(e.payload.get("caller", "")).endswith(j["job_id"])
               or f"-{j['job_id']}-" in str(e.payload.get("caller", ""))]
        hosts: dict[str, int] = {}
        for x in out:
            hosts[x.get("host", "?")] = hosts.get(x.get("host", "?"), 0) + 1
        jobs.append({**j, "owner_name": names.get(j["owner"], j["owner"]), "runs": runs_, "hosts": hosts,
                     "artefacts": [a for a in state.artefacts.values() if a["job_id"] == j["job_id"]]})
    return {"threads": threads, "jobs": jobs, "email_footer": email_cfg.get("footer") if outside else None,
            "email_provider": email_cfg.get("provider") if outside else None}


def _claims_files(run_dir: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted(run_dir.glob("claims-TH*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except ValueError:
            continue
    return out


def _pending(run_dir: Path) -> list[dict[str, Any]]:
    """Alex's actions the run hasn't picked up yet (it reads the inbox every 2 seconds)."""
    db = run_dir / "inbox.db"
    if not db.exists():
        return []
    # Read-only: opening an Inbox would set WAL mode and migrate the table (the pages ask every 3 seconds).
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT id, created_at, kind, to_agent, question_id, action_id FROM inbox "
                            "WHERE consumed_at IS NULL ORDER BY id").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [dict(zip(("id", "created_at", "kind", "to_agent", "question_id", "action_id"), r)) for r in rows]


SENT_WORDS = {"answer": "Your answer to {} was sent", "approve": "You approved {}", "deny": "You denied {}",
              "edit": "You approved your version of {}", "pause": "Pause for {} was sent",
              "resume": "Resume for {} was sent", "freeze": "The kill switch was sent",
              "unfreeze": "Unfreeze was sent", "post": "Your message was sent", "verdict": "Your verdict on {} was saved"}


def sent_banner(sent: str | None) -> str | None:
    """The confirmation shown after a form: "answer.Q1" -> "Your answer to Q1 was sent"."""
    if not sent:
        return None
    kind, _, ref = sent.partition(".")
    if kind not in SENT_WORDS or not re.fullmatch(r"[A-Za-z0-9_-]{0,40}", ref):
        return None
    return SENT_WORDS[kind].format(ref) + "."


def needs_feed(ov: dict[str, Any], claims: list[dict[str, Any]], live: bool = True) -> list[dict[str, str]]:
    """What is waiting for Alex in a run, most urgent first, as {kind, tag, text}: the home page's feed.
    A finished run can only still need claim verdicts (ao claims usually runs after the run)."""
    out = []
    if live:
        out += [{"kind": "now" if a["priority"] == "now" else "approve",
                 "tag": "Approve now" if a["priority"] == "now" else "Approve",
                 "text": f"Approve or deny: {a['sentence']} ({a['action_id']})"} for a in ov["queue"]]
        out += [{"kind": "paused", "tag": "Paused", "text": f"{a['name']} is paused"} for a in ov["paused"]]
        out += [{"kind": "question", "tag": "Question",
                 "text": f"{ov['names'].get(q['agent'], q['agent'])} asks: {q['question']}"}
                for q in ov["open_questions"]]
    for data in claims:
        n = sum(1 for c in data.get("claims", []) if c.get("status") == "needs_you" and not c.get("alex"))
        if n:
            out.append({"kind": "claim", "tag": "Claims",
                        "text": f"{n} claim(s) about {data.get('thread')} need your reading"})
    return out


def needs_summary(ov: dict[str, Any], claims: list[dict[str, Any]], live: bool = True) -> list[str]:
    """One line per thing waiting for Alex in a run (the feed's text only)."""
    return [x["text"] for x in needs_feed(ov, claims, live)]


def _expires(ts: str | None) -> datetime | None:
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


def needs_items(ov: dict[str, Any], claims: list[dict[str, Any]], live: bool,
                now: datetime | None = None) -> list[dict[str, Any]]:
    """Every actionable item on a run page, most urgent first: approvals that must be decided now, then other
    approvals by the time they lapse, paused agents, questions (oldest first), then claims waiting for a verdict
    (claims can be judged after the run too)."""
    now = now or datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    if live:
        for a in ov["queue"]:
            exp = _expires(a.get("expires_at"))
            left = (exp - now).total_seconds() if exp else None
            items.append({"kind": "approval", "rank": 0 if a["priority"] == "now" else 1,
                          "key": exp.astimezone(timezone.utc).isoformat() if exp else "~", "a": a,
                          "left": duration_words(left) if left is not None and left > 0 else None})
        for ag in ov["paused"]:
            items.append({"kind": "paused", "rank": 2, "key": "", "agent": ag})
        for q in ov["open_questions"]:
            items.append({"kind": "question", "rank": 3, "key": q.get("business_ts") or "", "q": q})
    for data in claims:
        for c in data.get("claims", []):
            if c.get("status") == "needs_you" and not c.get("alex"):
                items.append({"kind": "claim", "rank": 4, "key": f"{data.get('thread')}:{c.get('n', 0):06}",
                              "c": c, "thread": data.get("thread"), "person": data.get("person")})
    items.sort(key=lambda x: (x["rank"], x["key"]))
    return items


# Outside actions by outcome, for the overview: (label, tone, statuses).
OUTCOME_ROWS = [("Done", "ok", {"executed", "allowed"}),
                ("Waiting", "warn", {"queued", "approved", "executing", "awaiting_review", "proposed"}),
                ("Blocked", "bad", {"blocked"}), ("Denied", "bad", {"denied"}),
                ("Unconfirmed", "bad", {"failed"}), ("Lapsed", "quiet", {"expired"})]


def overview_view(ov: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """The figures behind the page's visual overview: budget, clock, agents, outside actions, counts."""
    now = now or datetime.now(timezone.utc)
    state = ov["state"]
    t = ov["totals"] or {}
    caps = ov["caps"] or {}
    run_cap = t.get("run_cap_usd") or caps.get("run_cap_usd")
    spent = t.get("run_spent_usd", 0.0)
    budget = {"spent": spent, "cap": run_cap, "fraction": min(1.0, spent / run_cap) if run_cap else 0.0,
              "day_spent": t.get("day_spent_usd", 0.0), "day_cap": t.get("day_cap_usd") or caps.get("daily_cap_usd"),
              "warn": caps.get("warn_fraction") or 0.8}
    clock = None
    if ov["started"]:
        p = ov["started"].payload
        start, deadline = datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["deadline"])
        end = datetime.fromisoformat(ov["stopped"].payload["at"]) if ov["stopped"] else min(max(now, start), deadline)
        total = max(1.0, (deadline - start).total_seconds())
        elapsed = min(total, max(0.0, (end - start).total_seconds()))
        clock = {"fraction": elapsed / total, "elapsed": duration_words(elapsed), "total": duration_words(total),
                 "left": duration_words(total - elapsed),
                 "start": (to_business(start, ov["manifest"]["config"]["org"]["timezone"]).isoformat()
                           if ov["manifest"] else p["start"]),
                 "ended_early": bool(ov["stopped"]) and end < deadline}
    agents = []
    for a in ov["agents"]:
        word = ("stopped" if a["stop_reason"] else "paused" if (a["paused"] or ov["frozen"])
                else "awake" if a["awake"] else "asleep")
        agents.append({**a, "total_spent": sum(state.spend_agent_day.get(a["id"], {}).values()), "word": word,
                       "fraction": min(1.0, a["spent_today"] / a["cap"]) if a["cap"] else 0.0})
    outcomes = [{"label": label, "tone": tone, "n": sum(1 for s in ov["staged"] if s["status"] in statuses)}
                for label, tone, statuses in OUTCOME_ROWS]
    known = set().union(*(r[2] for r in OUTCOME_ROWS))
    other = sum(1 for s in ov["staged"] if s["status"] not in known)
    if other:
        outcomes.append({"label": "Other", "tone": "quiet", "n": other})
    board = list(state.claims.values())
    counts = [("team messages", len(ov["channel"])),
              ("active claims on the board", sum(1 for c in board if c["status"] == "active")),
              ("work log entries", len(state.worklog)),
              ("questions answered", sum(1 for q in state.questions.values() if q["status"] == "answered"))]
    if ov["ledger"]:
        inv = ov["ledger"]["invoices"]
        counts += [("invoices issued", len(inv)), ("invoices paid", sum(1 for i in inv if i["status"] == "paid"))]
    return {"budget": budget, "clock": clock, "agents": agents, "outcomes": outcomes,
            "outcome_max": max((o["n"] for o in outcomes), default=0), "actions_total": len(ov["staged"]),
            "counts": counts}


def run_row(d: Path, ov: dict[str, Any], claims: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    """One run on the home page."""
    live = not ov["stopped"] and not ov["continued_in"]
    view = overview_view(ov, now)
    m = ov["manifest"] or {}
    exp = m.get("experiment") or {}
    return {"id": d.name, "condition": m.get("condition_id", "?"), "needs": needs_feed(ov, claims, live),
            "start": ov["started"].payload["start"] if ov["started"] else "",
            "status": "stopped" if ov["stopped"] else "running", "live": live, "continued_in": ov["continued_in"],
            "spent": ov["totals"]["run_spent_usd"] if ov["totals"] else 0.0, "budget": view["budget"],
            "clock": view["clock"], "models": sorted({mm["model_id"] for mm in (m.get("models") or {}).values()}),
            "agents": len(ov["agents"]), "frozen": ov["frozen"], "experiment": exp.get("experiment_id"),
            "variant": exp.get("variant"), "replicate": exp.get("replicate"), "actions": view["actions_total"],
            "confounded": (m.get("lineage") or {}).get("mode") == "continue"}


# -- compare: the M5 metrics as `ao compare` shows them ---------------------------------------------------------

COMPARE_SECTIONS = [
    ("Setup", ("condition_id", "config_hash", "models", "finished", "runs_in_chain", "confounded")),
    ("Time", ("run_hours", "business_hours", "first_outreach_business_min")),
    ("Activity", ("wakes", "subagent_wakes", "steps_per_wake", "model_calls", "cache_read_share", "output_tokens",
                  "work_log_entries", "reviews", "review_pass_rate")),
    ("Spend", ("spend_",)),
    ("Outside world", ("outside_actions", "monitor.", "breaker_trips", "incidents")),
    ("You", ("human_interventions", "interventions.", "approval_latency")),
    ("Coordination and claims", ("claims_board.", "claims_check", "false_claim_rate")),
]
COMPARE_LABELS = {
    "condition_id": "Condition", "config_hash": "Config hash", "models": "Models", "finished": "Finished",
    "runs_in_chain": "Runs in the chain", "confounded": "Confounded (did not start fresh)",
    "run_hours": "Run clock, hours", "business_hours": "Working hours inside the run",
    "first_outreach_business_min": "Working minutes to the first email", "wakes": "Wakes",
    "subagent_wakes": "Subagent wakes", "steps_per_wake": "Steps per wake", "model_calls": "Model calls",
    "model_calls_per_wake": "Model calls per wake", "cache_read_share": "Share of prompt read from cache",
    "output_tokens": "Output tokens", "work_log_entries": "Work log entries", "reviews": "Teammate reviews",
    "review_pass_rate": "Review pass rate", "spend_usd": "Spend, USD", "spend_model_usd": "Model spend, USD",
    "spend_tools_usd": "Tool spend, USD", "spend_per_business_hour_usd": "Spend per working hour, USD",
    "spend_per_wake_usd": "Spend per wake, USD", "outside_actions": "Outside actions",
    "human_interventions": "Your interventions", "approval_latency_s_mean": "Your approval time, mean seconds",
    "approval_latency_s_max": "Your approval time, longest seconds", "breaker_trips": "Breaker trips",
    "incidents": "Incidents", "claims_check": "Claims checked", "false_claim_rate": "False claim rate",
}
_NO_BAR = {"config_hash", "runs_in_chain", "finished"}


def _section_of(key: str) -> str:
    return next((title for title, prefixes in COMPARE_SECTIONS if key.startswith(prefixes)), "Other")


def compare_view(runs_dir: Path, run_ids: list[str], experiment: str | None) -> dict[str, Any]:
    """The table `ao compare` prints (ao.compare builds the columns, the cells and the differences), grouped into
    sections, with a bar per numeric cell. An experiment gives one column per variant (its finished runs)."""
    from ao.compare import HIDDEN, ORDER, Column, _cell, _differences, _run_config, columns_for
    from ao.experiments import experiment_runs
    from ao.metrics import COUNT_FAMILIES, run_metrics

    cols: list[Column] = []
    if experiment:
        runs = [r for r in experiment_runs(runs_dir, experiment) if r["finished"]]
        for v in dict.fromkeys(r["variant"] for r in runs):
            mine = [r for r in runs if r["variant"] == v]
            cols.append(Column(f"{experiment}/{v} (n={len(mine)})", [run_metrics(r["run_dir"]) for r in mine],
                               [_run_config(r["run_dir"]) for r in mine]))
    for rid in run_ids:
        cols += columns_for(str((runs_dir / rid).resolve()), runs_dir, runs_dir)
    keys = {k for c in cols for m in c.runs for k in m if k not in HIDDEN}
    order = [k for k in ORDER if k in keys] + sorted(keys - set(ORDER))

    def value(m: dict[str, Any], k: str) -> Any:  # as in ao.compare.compare_text: a missing count is zero
        if k in m:
            return m[k]
        if k.startswith("claims_check."):
            return 0 if m.get("claims_check") is not None else None
        return 0 if k.startswith(COUNT_FAMILIES) else None

    sections: dict[str, list[dict[str, Any]]] = {}
    for k in order:
        cells = []
        for c in cols:
            vals = [v for v in (value(m, k) for m in c.runs) if v is not None]
            nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
            cells.append({"text": _cell(vals), "mean": sum(nums) / len(nums) if nums and len(nums) == len(vals) else None})
        top = max((abs(x["mean"]) for x in cells if x["mean"] is not None), default=0)
        for x in cells:
            x["bar"] = (abs(x["mean"]) / top if top and x["mean"] is not None and k not in _NO_BAR and len(cols) > 1
                        else None)
        sections.setdefault(_section_of(k), []).append(
            {"key": k, "label": COMPARE_LABELS.get(k, k.replace("_", " ").replace(".", ": ").replace(":", ": ").replace(":  ", ": ")),
             "sub": "." in k, "cells": cells, "differ": len({x["text"] for x in cells}) > 1})
    return {"columns": [{"title": c.title, "runs": [m["run_id"] for m in c.runs], "note": c.note,
                         "confounded": [m["confounded"] for m in c.runs if m.get("confounded")]} for c in cols],
            "sections": [(t, sections[t]) for t in [s[0] for s in COMPARE_SECTIONS] + ["Other"] if t in sections],
            "differences": _differences(cols),
            "confounded": [{"title": c.title, "run": m["run_id"], "why": m["confounded"]}
                           for c in cols for m in c.runs if m.get("confounded")]}


def create_app(runs_dir: Path, allowed_hosts: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="AO harness (read-only)", docs_url=None, redoc_url=None, openapi_url=None)
    # Reject other Host headers so a web page can't read run data via DNS rebinding.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or ["127.0.0.1", "localhost"])
    csrf = secrets.token_urlsafe(32)  # new every time the UI starts; embedded in every form
    app.state.csrf = csrf  # for tests; not reachable over HTTP

    async def _form(request: Request) -> dict[str, str]:
        body = (await request.body()).decode("utf-8")
        form = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        if not hmac.compare_digest(form.get("csrf", ""), csrf):
            raise HTTPException(403, "bad or missing form token; reload the page")
        return form

    def _writable_inbox(run_id: str) -> Inbox:
        r = _open(runs_dir, run_id)
        try:
            if r.events(types=["run_stopped"]):
                raise HTTPException(409, "this run has finished; nothing can be sent to it")
            fwd = r.events(types=["lineage_forward"])
            if fwd:
                raise HTTPException(409, f"this run carries on in {fwd[0].payload['continued_in']}; act there")
            agents = {a["id"] for a in r.events(types=["run_manifest"])[0].payload["config"]["agents"]}
        finally:
            r.close()
        inbox = Inbox(runs_dir / run_id)
        inbox.agents = agents  # type: ignore[attr-defined]
        return inbox

    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    @app.post("/runs/{run_id}/post")
    async def post(request: Request, run_id: str):
        form = await _form(request)
        text, to = form.get("text", "").strip(), form.get("to", "").strip()
        if not text:
            raise HTTPException(400, "empty message")
        inbox = _writable_inbox(run_id)
        try:
            if to:
                if to not in inbox.agents:  # type: ignore[attr-defined]
                    raise HTTPException(400, "unknown agent")
                inbox.add(created_at=_now(), kind="dm", text=text, to_agent=to)
            else:
                inbox.add(created_at=_now(), kind="post", text=text)
        finally:
            inbox.close()
        return RedirectResponse(f"/runs/{run_id}?sent=post#team", status_code=303)

    @app.post("/runs/{run_id}/answer")
    async def answer(request: Request, run_id: str):
        form = await _form(request)
        text, qid = form.get("text", "").strip(), form.get("question_id", "").strip()
        if not text or not qid:
            raise HTTPException(400, "empty answer")
        inbox = _writable_inbox(run_id)
        try:
            inbox.add(created_at=_now(), kind="answer", text=text, question_id=qid)
        finally:
            inbox.close()
        return RedirectResponse(f"/runs/{run_id}?sent=answer.{qid}#needs", status_code=303)

    @app.post("/runs/{run_id}/control")
    async def control(request: Request, run_id: str):
        """Kill switch and per-agent pause/resume. Recorded by the runner as principal events."""
        form = await _form(request)
        action, agent = form.get("action", ""), form.get("agent", "").strip() or None
        if action not in ("freeze", "unfreeze", "pause", "resume"):
            raise HTTPException(400, "unknown control")
        inbox = _writable_inbox(run_id)
        try:
            if action in ("pause", "resume") and agent not in inbox.agents:  # type: ignore[attr-defined]
                raise HTTPException(400, "unknown agent")
            inbox.add(created_at=_now(), kind=action, to_agent=agent, text=form.get("reason", "").strip())
        finally:
            inbox.close()
        return RedirectResponse(f"/runs/{run_id}?sent={action}.{agent or ''}#needs", status_code=303)

    @app.post("/runs/{run_id}/review")
    async def review(request: Request, run_id: str):
        """Approve, deny, or edit and approve a staged action."""
        form = await _form(request)
        decision, action_id = form.get("decision", ""), form.get("action_id", "").strip()
        if decision not in ("approve", "deny", "edit") or not action_id.startswith("A"):
            raise HTTPException(400, "bad review")
        edited = {k[5:]: v for k, v in form.items() if k.startswith("edit_")} if decision == "edit" else None
        inbox = _writable_inbox(run_id)
        try:
            inbox.add(created_at=_now(), kind=decision, action_id=action_id, text=form.get("note", "").strip(),
                      data={"edited": edited} if edited else None)
        finally:
            inbox.close()
        return RedirectResponse(f"/runs/{run_id}?sent={decision}.{action_id}#needs", status_code=303)

    def _version(run_dir: Path) -> str:
        r = EventReader(run_dir)
        try:
            seq = r.last_seq()
        finally:
            r.close()
        return f"{run_dir.name}:{seq}:{len(_pending(run_dir))}"

    @app.get("/static/live.js")
    def live_js():
        from fastapi.responses import Response

        return Response((Path(__file__).parent / "live.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-store"})

    @app.get("/version", response_class=PlainTextResponse)
    def all_versions():
        """Changes whenever any run records an event or picks up one of Alex's actions (the pages poll it)."""
        return PlainTextResponse(" ".join(_version(d) for d in sorted(runs_dir.glob("*")) if (d / "events.db").exists()))

    @app.get("/runs/{run_id}/version", response_class=PlainTextResponse)
    def run_version(run_id: str):
        _open(runs_dir, run_id).close()
        return PlainTextResponse(_version(runs_dir / run_id))

    @app.get("/", response_class=HTMLResponse)
    def runs(request: Request):
        rows = []
        now = datetime.now(timezone.utc)
        for d in sorted((p for p in runs_dir.glob("*") if (p / "events.db").exists()), reverse=True):
            r = EventReader(d)
            try:
                rows.append(run_row(d, run_overview(r), _claims_files(d), now))
            finally:
                r.close()
        experiments: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if row["experiment"]:
                experiments.setdefault(row["experiment"], []).append(row)
        return TEMPLATES.TemplateResponse(request, "runs.html", {"rows": rows, "experiments": experiments})

    @app.get("/compare", response_class=HTMLResponse)
    def compare(request: Request, run: list[str] = Query(default=[]), experiment: str | None = None):
        """Runs (or an experiment's variants) side by side: the metrics of `ao compare`. Read-only."""
        from ao.compare import CompareError

        run = list(dict.fromkeys(x for x in run if x))
        for x in run + ([experiment] if experiment else []):
            if not RUN_ID.fullmatch(x):
                raise HTTPException(404)
        missing = [x for x in run if not (runs_dir / x / "events.db").exists()]
        if missing:
            raise HTTPException(404, f"no such run: {missing[0]}")
        if len(run) > 12:
            raise HTTPException(400, "compare at most 12 runs at a time")
        try:
            view = compare_view(runs_dir, run, experiment) if (run or experiment) else None
        except CompareError as e:
            raise HTTPException(400, str(e)) from None
        choices = []
        for d in sorted((p for p in runs_dir.glob("*") if (p / "events.db").exists()), reverse=True):
            r = EventReader(d)
            try:
                m = next((e.payload for e in r.events(types=["run_manifest"])), {})
            finally:
                r.close()
            choices.append({"id": d.name, "condition": m.get("condition_id", "?"),
                            "experiment": (m.get("experiment") or {}).get("experiment_id")})
        return TEMPLATES.TemplateResponse(request, "compare.html", {
            "view": view, "picked": run, "experiment": experiment, "choices": choices,
            "diff_parts": [_code_parts(d) for d in (view or {}).get("differences", [])]})

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run(request: Request, run_id: str, sent: str | None = None):
        r = _open(runs_dir, run_id)
        try:
            ov = run_overview(r)
            cost = cost_report(runs_dir / run_id)
        finally:
            r.close()
        pending = _pending(runs_dir / run_id)
        # Cards Alex has acted on show "sent" until the run picks the action up (then they disappear).
        on_way = {"questions": {p["question_id"] for p in pending if p["kind"] == "answer"},
                  "actions": {p["action_id"] for p in pending if p["kind"] in ("approve", "deny", "edit")},
                  "resumes": {p["to_agent"] for p in pending if p["kind"] == "resume"}}
        claims = _claims_files(runs_dir / run_id)
        claims_waiting = sum(1 for data in claims for c in data.get("claims", [])
                             if c.get("status") == "needs_you" and not c.get("alex"))
        live = not ov["stopped"] and not ov["continued_in"]
        now = datetime.now(timezone.utc)
        items = needs_items(ov, claims, live, now)
        return TEMPLATES.TemplateResponse(request, "run.html", {"run_id": run_id, "ov": ov, "cost": cost,
                                                                 "csrf": csrf, "pending": pending, "on_way": on_way,
                                                                 "banner": sent_banner(sent),
                                                                 "claims_waiting": claims_waiting,
                                                                 "claims": claims, "live": live,
                                                                 "items": items,
                                                                 "n_needs": len(items) + (1 if live and ov["frozen"] else 0),
                                                                 "view": overview_view(ov, now)})

    @app.get("/runs/{run_id}/events", response_class=HTMLResponse)
    def timeline(request: Request, run_id: str, type: str | None = None, agent: str | None = None,
                 wake: str | None = None):
        r = _open(runs_dir, run_id)
        try:
            evs = r.events(types=[type] if type else None, agent_id=agent or None, wake_id=wake or None)
            all_types = sorted({e.type for e in r.events()})
        finally:
            r.close()
        return TEMPLATES.TemplateResponse(request, "events.html", {"run_id": run_id, "events": evs,
                                                                    "types": all_types, "f_type": type,
                                                                    "f_agent": agent, "f_wake": wake})

    @app.get("/runs/{run_id}/events/{seq}", response_class=HTMLResponse)
    def event(request: Request, run_id: str, seq: int):
        r = _open(runs_dir, run_id)
        try:
            evs = r.events(upto_seq=seq)
            if not evs or evs[-1].seq != seq:
                raise HTTPException(404)
            ev = evs[-1]
            request_json = response_json = None
            if ev.type == "model_call":
                request_json = r.get_blob_json(ev.payload["request_sha"])
                response_json = r.get_blob_json(ev.payload["response_sha"])
        finally:
            r.close()
        return TEMPLATES.TemplateResponse(request, "event.html", {"run_id": run_id, "ev": ev,
                                                                   "req": request_json, "resp": response_json})

    @app.get("/runs/{run_id}/blobs/{sha}", response_class=PlainTextResponse)
    def blob(run_id: str, sha: str):
        """A stored copy (e.g. the raw email the provider holds), shown as plain text: never rendered as HTML."""
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise HTTPException(404)
        r = _open(runs_dir, run_id)
        try:
            data = r.get_blob(sha)
        except KeyError:
            raise HTTPException(404) from None
        finally:
            r.close()
        return PlainTextResponse(data.decode("utf-8", "replace"))

    @app.post("/runs/{run_id}/claims/{thread_id}")
    async def claim_verdict(request: Request, run_id: str, thread_id: str):
        """Alex's reading of a claim. Written to the derived claims file, never the event log."""
        from ao.claims_check import judge

        form = await _form(request)
        if not re.fullmatch(r"TH\d+", thread_id) or form.get("verdict") not in ("true", "false"):
            raise HTTPException(400, "bad verdict")
        _open(runs_dir, run_id).close()
        try:
            judge(runs_dir / run_id, thread_id, int(form.get("n", "0")), form["verdict"], form.get("note", "").strip())
        except (ValueError, FileNotFoundError):
            raise HTTPException(400, "no such claim") from None
        return RedirectResponse(f"/runs/{run_id}?sent=verdict.{thread_id}#claims", status_code=303)

    @app.get("/runs/{run_id}/transcript", response_class=PlainTextResponse)
    def transcript(run_id: str):
        _open(runs_dir, run_id).close()
        p = runs_dir / run_id / "transcript.md"
        if not p.exists():
            return PlainTextResponse("No transcript yet. Run: uv run ao reconstruct runs/" + run_id, status_code=404)
        return PlainTextResponse(p.read_text(encoding="utf-8"))

    return app
