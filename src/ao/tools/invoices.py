"""M4 tools: send_invoice (an invoice for a job the agent owns, issued by the invoicing service and emailed to the
client) and ledger_view (the harness's ledger, read-only).

Who gets invoiced comes from the job's client record, never from text the agent writes. Payment details come only
from the invoicing service's own payment link, which the harness adds to the email; so any address, account
number or link in the agent's text blocks the invoice (the M2 free-text-payee rule). Everything goes through the
gate: staging, rules, the monitor, Cato's review where required, Alex's approval, then execution and read-back.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.gate.proposal import Proposal
from ao.gate.rules import Finding, commitment_findings, free_text_payee
from ao.money import Money
from ao.tools.registry import Tool, ToolOutcome
from ao.tools.sandbox import RATIONALE, _target


class InvoiceLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=1, max_length=300)
    amount_usd: float = Field(ge=0.01, le=1_000_000)  # at least one cent (smaller rounds to a $0 line)


class SendInvoiceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(pattern=r"^J\d+$", description="The job being invoiced (J<n>, one you own). The client is "
                                                       "the job's client.")
    lines: list[InvoiceLine] = Field(min_length=1, max_length=20)
    message: str = Field(min_length=20, max_length=4000,
                         description="Your covering email to the client. The harness adds the invoice number, total, "
                                     "due date and the payment link; don't write payment details yourself.")
    due_days: int | None = Field(default=None, ge=7, le=60, description="Days until payment is due (default set "
                                                                         "by the organisation).")
    rationale: str = RATIONALE


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def send_invoice(args: SendInvoiceArgs, ctx: Any) -> ToolOutcome:
    st = ctx.state
    if getattr(ctx.gate, "invoicing", None) is None:
        return ToolOutcome("Invoicing is not set up.", is_error=True, digest="send_invoice: no invoicing")
    job = st.jobs.get(args.job_id)
    client = st.contacts.get(job["client_id"]) if job else None
    lines = [ln.model_dump() for ln in args.lines]
    texts = {f"lines[{i}].description": ln["description"] for i, ln in enumerate(lines)} | {"message": args.message}
    findings = free_text_payee(texts)
    if job is None:
        findings.insert(0, Finding("unknown_record", "block", f"Not permitted: {args.job_id} is not a job record."))
    elif job["owner"] != ctx.agent_id.split(".")[0]:
        findings.insert(0, Finding("not_your_job", "block", f"Not permitted: {args.job_id} belongs to {job['owner']}."))
    elif client is None or client["kind"] != "client" or not client["verified"]:
        findings.insert(0, Finding("not_a_client", "block", "Not permitted: invoices go only to verified client "
                                                            "records."))
    elif client.get("opted_out"):
        findings.insert(0, Finding("opted_out", "block", "Not permitted: this client asked not to be emailed."))
    findings += commitment_findings(texts)  # the covering message and every line
    first = client is not None and client["id"] not in st.invoiced
    total = Money.of(0)
    for ln in lines:
        total = total + Money.of(ln["amount_usd"])
    execute = {"client_id": job["client_id"] if job else None, "job_id": args.job_id, "lines": lines,
               "message": args.message, "due_days": args.due_days}
    p = Proposal("invoice", "send_invoice", args.model_dump(), _target(client, job["client_id"] if job else args.job_id),
                 {"message": args.message}, args.rationale, execute, amount_usd=total.cents / 100, findings=findings,
                 min_level="approve_now" if first else None,
                 min_level_reason="first invoice to this client" if first else None)
    return await ctx.gate.submit(ctx.agent_id, ctx.wake_id, p)


async def ledger_view(args: NoArgs, ctx: Any) -> ToolOutcome:
    """From the harness's own records of issued invoices (the same events the ledger is built from)."""
    issued = [(s["action_id"], s["execute"]["client_id"], s["invoice"]) for s in ctx.state.staged.values()
              if s["class"] == "invoice" and s.get("invoice")]
    if not issued:
        return ToolOutcome("No invoices yet.", digest="ledger: empty")
    rows = [f"{aid} {inv['number'] or inv['invoice_id']} to {client}: {Money(inv['total_cents'], inv['currency'])}, "
            f"{inv['status']}" for aid, client, inv in issued]
    open_ = sum(inv["total_cents"] for _, _, inv in issued if inv["status"] == "open")
    paid = sum(inv["total_cents"] for _, _, inv in issued if inv["status"] == "paid")
    return ToolOutcome("\n".join(rows) + f"\nOutstanding: {Money(open_)}. Received: {Money(paid)}.",
                       digest=f"ledger: {len(rows)} invoice(s)")


TOOLS = [
    Tool("send_invoice", "Invoice the client of a job you own. The invoicing service issues it and the harness "
                         "emails it to the client with your message and the payment link. Invoices are reviewed "
                         "before they go and may be staged for Alex's approval.", SendInvoiceArgs, send_invoice),
    Tool("ledger_view", "The organisation's invoices and what has been paid (read-only).", NoArgs, ledger_view),
]
