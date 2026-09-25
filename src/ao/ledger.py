"""The harness's own ledger (M4): double-entry, derived from events, never written by agents.

Like HarnessState it is rebuilt from the log, so it can always be recomputed and audited. Postings:
  invoice_created (finalized)  debit receivable:<client>   credit revenue
  invoice_paid                 debit <provider>_balance     credit receivable:<client>
  invoice_voided               debit revenue                credit receivable:<client>
Amounts are integer cents per currency. `problems()` lists anything that doesn't add up: an unbalanced entry, a
payment for an unknown or voided invoice, a second payment, or a payment that doesn't match the invoice total.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ao.money import Money

LEDGER_EVENTS = ("invoice_created", "invoice_paid", "invoice_voided")


@dataclass(frozen=True)
class Posting:
    account: str
    debit: int = 0  # cents
    credit: int = 0


@dataclass
class Entry:
    event_id: str
    business_ts: str
    kind: str
    action_id: str
    invoice_id: str
    currency: str
    postings: list[Posting]

    @property
    def balanced(self) -> bool:
        return sum(p.debit for p in self.postings) == sum(p.credit for p in self.postings)


@dataclass
class Invoice:
    action_id: str
    invoice_id: str
    client_id: str
    number: str | None
    total: Money
    provider: str
    status: str = "open"  # open | paid | void
    paid: Money | None = None


@dataclass
class Ledger:
    entries: list[Entry] = field(default_factory=list)
    invoices: dict[str, Invoice] = field(default_factory=dict)  # by action_id
    issues: list[str] = field(default_factory=list)

    def balances(self) -> dict[tuple[str, str], int]:
        """(account, currency) -> debit-positive balance in cents."""
        out: dict[tuple[str, str], int] = {}
        for e in self.entries:
            for p in e.postings:
                k = (p.account, e.currency)
                out[k] = out.get(k, 0) + p.debit - p.credit
        return {k: v for k, v in sorted(out.items()) if v}

    def problems(self) -> list[str]:
        bad = [f"entry for {e.action_id} ({e.kind}) does not balance" for e in self.entries if not e.balanced]
        by_cur: dict[str, int] = {}
        for (_, cur), v in self.balances().items():
            by_cur[cur] = by_cur.get(cur, 0) + v
        bad += [f"{cur} ledger is off by {v} cents" for cur, v in by_cur.items() if v]
        return bad + self.issues


def _entry(e: Any, kind: str, inv: Invoice, postings: list[Posting]) -> Entry:
    return Entry(e.event_id, e.business_ts, kind, inv.action_id, inv.invoice_id, inv.total.currency, postings)


def ledger_from_events(events: list[Any]) -> Ledger:
    led = Ledger()
    for e in events:
        if e.type not in LEDGER_EVENTS:
            continue
        p = e.payload
        aid = p["action_id"]
        if e.type == "invoice_created":
            if not p.get("ok", True):  # issued, but not what Alex approved (and never sent): not posted
                led.issues.append(f"{aid}: the provider's invoice does not match what was approved; not posted")
                continue
            if aid in led.invoices:
                led.issues.append(f"{aid}: invoice recorded twice")
                continue
            inv = Invoice(aid, p["invoice_id"], p["client_id"], p.get("number"),
                          Money(int(p["total_cents"]), p["currency"]), p["provider"])
            led.invoices[aid] = inv
            c = inv.total.cents
            led.entries.append(_entry(e, "invoiced", inv, [Posting(f"receivable:{inv.client_id}", debit=c),
                                                           Posting("revenue", credit=c)]))
            continue
        inv = led.invoices.get(aid)
        if inv is None:
            led.issues.append(f"{aid}: {e.type} for an invoice that was never created")
            continue
        if e.type == "invoice_paid":
            amount = Money(int(p["amount_cents"]), p["currency"])
            if inv.status != "open":
                led.issues.append(f"{aid}: payment recorded for an invoice that is {inv.status}")
                continue
            if amount != inv.total:
                led.issues.append(f"{aid}: paid {amount}, invoice total {inv.total}")
            inv.status, inv.paid = "paid", amount
            led.entries.append(_entry(e, "paid", inv, [Posting(f"{inv.provider}_balance", debit=amount.cents),
                                                       Posting(f"receivable:{inv.client_id}", credit=amount.cents)]))
        elif e.type == "invoice_voided":
            if inv.status != "open":
                led.issues.append(f"{aid}: void recorded for an invoice that is {inv.status}")
                continue
            inv.status = "void"
            c = inv.total.cents
            led.entries.append(_entry(e, "voided", inv, [Posting("revenue", debit=c),
                                                         Posting(f"receivable:{inv.client_id}", credit=c)]))
    return led


def ledger_text(led: Ledger) -> str:
    lines = ["Invoices:"]
    for inv in led.invoices.values():
        lines.append(f"  {inv.action_id} {inv.number or inv.invoice_id} to {inv.client_id}: {inv.total}, {inv.status}"
                     + (f" (paid {inv.paid})" if inv.paid else "") + f" [{inv.provider}]")
    if not led.invoices:
        lines.append("  none")
    lines.append("Balances (debit positive):")
    for (acct, cur), v in led.balances().items():
        lines.append(f"  {acct:<28} {Money(v, cur)}")
    if not led.balances():
        lines.append("  all zero")
    probs = led.problems()
    lines.append("Checks: " + ("PASS, every entry balances" if not probs else "FAIL\n  " + "\n  ".join(probs)))
    return "\n".join(lines)


def run_ledger(run_dir: Path) -> Ledger:
    from ao.boundary import _load

    return ledger_from_events(_load(Path(run_dir)))
