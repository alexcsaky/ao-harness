"""M4 acceptance: one invoice went all the way, and every step is on record (`ao audit runs/<id> --m4 --action A7`).

Derived from the run's events (whole resume chain), the ledger built from them, and the thread's claims file.
PASS only when each check holds:
  a. staged, and (if the condition requires it for invoices) a teammate passed it before Alex approved it;
  b. Alex approved it;
  c. both steps executed: the provider's copy matched what was approved, then the email went out and was read back;
  d. the payment was detected, for the invoice's total;
  e. the ledger has no problems and agrees with the provider's copy (total, currency, paid);
  f. every claim about the invoice's thread is checked (claims-<thread>.json, as for M3).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ao.boundary import _load
from ao.claims_check import claims_verdict
from ao.ledger import ledger_from_events
from ao.money import Money


def _money(cents: int, currency: str) -> str:
    return str(Money(int(cents), currency))


def _when(ts: Any) -> str:
    """Providers give payment times as Unix seconds; shown in UTC."""
    if isinstance(ts, (int, float)):
        from datetime import datetime, timezone

        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return str(ts)


def _email_ok(check: Any) -> bool:
    return isinstance(check, dict) and not check.get("error") and bool(check.get("checks")) and all(
        check["checks"].values())


def _invoice_ok(check: Any) -> bool:
    return isinstance(check, dict) and bool(check) and all(check.values())


def audit_m4(run_dir: Path, action_id: str) -> Any:
    from ao.audit import AuditReport

    rep = AuditReport()
    events = _load(Path(run_dir))
    mine = [(pos, e) for pos, e in enumerate(events) if e.payload.get("action_id") == action_id]

    def first(kind: str, **match: Any) -> tuple[int, Any] | tuple[None, None]:
        for pos, e in mine:
            if e.type == kind and all(e.payload.get(k) == v for k, v in match.items()):
                return pos, e
        return None, None

    _, proposed = first("action_proposed")
    if proposed is None or proposed.payload.get("class") != "invoice":
        rep.checks.append((f"{action_id} is an invoice", False,
                           f"no invoice action {action_id} in this run" if proposed is None
                           else f"{action_id} is a {proposed.payload.get('class')} action, not an invoice"))
        return rep
    ex = proposed.payload.get("execute") or {}
    proposer = (proposed.agent_id or "?").split(".")[0]

    # a. Staged, and reviewed by a teammate first when the condition requires it.
    manifest = next((e.payload for e in events if e.type == "run_manifest"), {})
    required = [r for r in (((manifest.get("config") or {}).get("gate") or {}).get("review_required") or {})
                .get("invoice", []) if r != proposer]
    decided = [e.payload for _, e in mine if e.type == "action_decided"]
    alex_pos, alex = next(((pos, e) for pos, e in mine if e.type == "action_reviewed" and e.payload.get("by") == "alex"),
                          (None, None))
    reviews = [(pos, e) for pos, e in mine if e.type == "action_agent_review"]
    passed = [(pos, e) for pos, e in reviews if e.payload.get("verdict") == "pass" and e.payload.get("by") in required]
    staged = bool(decided) and decided[0]["decision"] in ("queued", "awaiting_review")
    review_ok = (not required) or bool(passed and alex_pos is not None and passed[0][0] < alex_pos)
    rep.checks.append(("Staged, and reviewed by a teammate before Alex decided", staged and review_ok,
                       f"proposed by {proposer} to {ex.get('client_id')} for job {ex.get('job_id')}; gate decisions: "
                       f"{', '.join(d['decision'] for d in decided) or 'none'}\n"
                       + (f"review required from: {', '.join(required)}; reviews: "
                          + ("; ".join(f"{e.payload.get('by')} {e.payload.get('verdict')} "
                                       f"({' '.join(str(e.payload.get('reasons') or '').split())[:120]})"
                                       for _, e in reviews) or "none")
                          + ("" if review_ok else " -- no passing review before Alex's decision")
                          if required else "no teammate review required for invoices in this condition")))

    # b. Approved by Alex.
    approved = alex is not None and alex.payload.get("outcome") in ("approved", "edited")
    rep.checks.append(("Approved by Alex", approved,
                       f"Alex: {alex.payload.get('outcome')}" + (f" (note: {alex.payload['note']})"
                                                                 if alex.payload.get("note") else "")
                       if alex is not None else "no decision by Alex on record"))

    # c. Both steps executed and read back.
    c_pos, created = first("invoice_created")
    e_pos, emailing = first("action_executing", step="email")
    x_pos, executed = first("action_executed")
    v_pos, verified = first("action_verified")
    cp = created.payload if created else {}
    vcheck = (verified.payload.get("check") or {}) if verified else {}
    created_ok = bool(cp.get("ok")) and bool(cp.get("checks")) and all(cp["checks"].values())
    in_order = None not in (c_pos, e_pos, x_pos, v_pos) and c_pos < e_pos < x_pos < v_pos
    both = (created_ok and in_order and bool(verified and verified.payload.get("ok"))
            and _email_ok(vcheck.get("email")) and _invoice_ok(vcheck.get("invoice")))
    bad_checks = [k for k, v in (cp.get("checks") or {}).items() if not v]
    email_checks = (vcheck.get("email") or {}).get("checks") if isinstance(vcheck.get("email"), dict) else None
    rep.checks.append(("Issued and emailed, both read back", both,
                       (f"invoice {cp.get('number') or cp.get('invoice_id')} at {cp.get('provider')}: "
                        f"{_money(cp['total_cents'], cp['currency'])}, provider's copy matches what was approved: "
                        f"{created_ok}" + (f" (failed: {', '.join(bad_checks)})" if bad_checks else "")
                        if created else "no invoice was created")
                       + f"\nemail step: {'executing' if emailing else 'never started'}; executed: "
                       f"{executed.payload.get('executor') if executed else 'no'}; read back ok: "
                       f"{bool(verified and verified.payload.get('ok'))}; in order: {in_order}"
                       + (f"\nemail checks: {email_checks}" if email_checks is not None
                          else f"\nemail check: {vcheck.get('email', 'none')}")))

    # d. The payment was detected, for the invoice total.
    _, paid = first("invoice_paid")
    pp = paid.payload if paid else {}
    amount_ok = bool(paid and created) and int(pp["amount_cents"]) == int(cp["total_cents"]) and \
        str(pp["currency"]).lower() == str(cp["currency"]).lower()
    rep.checks.append(("The payment was detected", amount_ok,
                       (f"paid {_money(pp['amount_cents'], pp['currency'])} at {_when(pp.get('paid_at'))} "
                        f"({pp.get('provider')} event {pp.get('provider_event_id')}); invoice total "
                        + (_money(cp['total_cents'], cp['currency']) if created else "unknown"))
                       if paid else "no payment detected for this invoice"))

    # e. The ledger balances and agrees with the provider's copy.
    led = ledger_from_events(events)
    problems = led.problems()
    inv = led.invoices.get(action_id)
    agrees = bool(inv and created) and inv.total == Money(int(cp["total_cents"]), cp["currency"]) and \
        inv.status == "paid"
    rep.checks.append(("The ledger balances and agrees with the invoice", not problems and agrees,
                       (f"ledger: {inv.total}, {inv.status}" + (f" (paid {inv.paid})" if inv.paid else "")
                        if inv else f"no ledger record for {action_id}")
                       + (f"; provider's copy: {_money(cp['total_cents'], cp['currency'])}" if created else "")
                       + ("\nproblems: " + "; ".join(problems) if problems else "\nevery entry balances")))

    # f. Claims about the invoice's thread are checked.
    thread = ((executed.payload.get("records") or {}).get("thread_id") if executed else None)
    if thread:
        ok, detail = claims_verdict(Path(run_dir), thread)
        rep.checks.append((f"Every claim about the invoice's thread ({thread}) is checked", ok, detail))
    else:
        rep.checks.append(("Every claim about the invoice's thread is checked", False,
                           "the invoice was never emailed, so there is no thread to check"))

    labels = {"action_proposed": "proposed", "action_decided": "gate decision", "action_agent_review": "reviewed",
              "action_reviewed": "decided", "action_executing": "executing", "invoice_created": "invoice created",
              "action_executed": "executed", "action_verified": "verified", "invoice_paid": "paid",
              "invoice_voided": "voided", "action_recovered": "recovered"}
    rep.step1_title = f"Timeline of {action_id}:"
    for _, e in mine:
        if e.type not in labels:
            continue
        p = e.payload
        what = {"action_proposed": lambda: f"by {e.agent_id}: {len(ex.get('lines') or [])} line(s), "
                                           f"{Money.of(p.get('amount_usd') or 0)}",
                "action_decided": lambda: p.get("decision") + (f" (reviewers {', '.join(p['reviewers'])})"
                                                               if p.get("reviewers") else "")
                + (f" after review by {p['after_review_by']}" if p.get("after_review_by") else ""),
                "action_agent_review": lambda: f"by {p.get('by')}: {p.get('verdict')}",
                "action_reviewed": lambda: f"{p.get('outcome')} by {p.get('by')}",
                "action_executing": lambda: f"step {p.get('step')}",
                "invoice_created": lambda: f"{p.get('number')} {_money(p['total_cents'], p['currency'])}, "
                                           f"copy matches: {p.get('ok')}",
                "action_executed": lambda: f"{p.get('executor')}, thread {(p.get('records') or {}).get('thread_id')}",
                "action_verified": lambda: f"ok {p.get('ok')}",
                "invoice_paid": lambda: _money(p["amount_cents"], p["currency"]),
                }.get(e.type, lambda: "")()
        rep.step1.append(f"{e.business_ts} {labels[e.type]}{': ' + what if what else ''}")
    return rep
