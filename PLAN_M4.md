# AO Harness — Milestone 4 plan (money: invoicing and a ledger)

> On approval this becomes `PLAN_M4.md` in the repo. Research: Stripe docs fetched 24 Sep 2026 (summarised
> below); code map of today's sandbox ledger and gate.

## Context
M3 put email and a browser behind the gate and passed its acceptance test on the thread with Jennifer. M4 adds
money coming in. Agents invoice a client through a real invoicing system, and the harness keeps its own ledger.

Today invoices exist only in the M2 sandbox, as one row per action in `sandbox.db`, with no provider, no crash
recovery, no tests and no currency.

**Acceptance (brief):** a test invoice goes through staging, approval, execution and verification.

## Decisions (interview, 25 Sep)
| Topic | Decision |
|---|---|
| Provider | **Stripe, in test mode (a Stripe "sandbox")**. No real money, and no identity checks needed. |
| Test invoice | Test mode, **invoiced to you** (you are a test client record). |
| Currency | **USD** everywhere. Amounts are stored as integer cents, with a currency field so GBP can be added later without a migration. |
| Delivery | Stripe creates and finalizes the invoice, with its own emails **off**. **Our email gate** sends it: footer, read-back, thread and claim checks all apply. |
| Who invoices | **Owners propose, Cato reviews, then you approve.** The first invoice to any client is always yours to approve (fixed floor). |
| Test payment | **The harness marks it paid** through Stripe's API ("paid out of band"). It's a test-only command. The harness then *detects* the payment through its normal polling and posts it to the ledger. |
| Payments out | The `pay` tool **stays sandbox-only**. Real outgoing payments get their own milestone later. |
| Hosting | **Stays on the laptop.** The brief's cloud move (planned for M3) is postponed; I'll update the brief to say so. |

Decided by me, from your answers:
- **No second approval layer in Stripe.** The harness gate is the only authority.
- **The Stripe key is a restricted test key** with the least permissions: Customers, Invoices and Invoice items write; Events read. Refunds, payouts, transfers, charges and account settings are all None.

## Facts this relies on (Stripe docs, 24 Sep)
- **Call sequence:** `POST /v1/customers` → `POST /v1/invoices` (`collection_method=send_invoice`, `days_until_due`, `currency=usd`, `auto_advance=false`, `metadata`) → `POST /v1/invoiceitems` (amount in cents) → `POST /v1/invoices/{id}/finalize`. We skip `/send`, because our gate emails `hosted_invoice_url` and the PDF.
- **Idempotency:** `Idempotency-Key` on every POST, kept for at least 24 hours, and a replay returns the first result. `metadata[ao_action_id]` is on every object.
  - Recovery lists the customer's invoices, because Search is eventually consistent and Stripe warns against using it to read back a write.
- **Read-back:** `GET /v1/invoices/{id}` returns status, total, currency, lines, customer email, number, hosted URL and PDF.
- **Payment detection without a webhook:** poll `GET /v1/events?type=invoice.paid` (30 days of history) or the invoice's status. Test mode: `POST /v1/invoices/{id}/pay` with `paid_out_of_band=true`.
- **Sandboxes never email third parties.** Our own email gate sends the invoice anyway.

## Design

### 1. Money and the ledger
- **`src/ao/money.py`:** `Money(cents: int, currency: str)` with parsing and formatting. Tools still take `amount_usd` (as agents see it today) and convert once, at staging.
- **`src/ao/ledger.py`:** a double-entry ledger, **derived from events** (like `HarnessState`), never written by agents. Postings:
  - invoice finalized: debit Receivable (client), credit Revenue;
  - invoice paid: debit Stripe balance, credit Receivable (client);
  - invoice voided: the reverse.
- **Checks:** every entry balances; the ledger matches Stripe's read-back (status, total) for every invoice.
- **`ao ledger runs/<id>`** prints balances and entries. The UI gets a ledger panel.
- The M2 sandbox ledger stays for M2 conditions and for `pay`.

### 2. Invoice provider behind the gate
- **`src/ao/outside/invoicing.py`:** an `InvoiceProvider` interface with `create_and_finalize(inv, key)`, `find(action_id)`, `fetch(id)` and `mark_paid_out_of_band(id)` (test only), plus `poll_paid(since)`. Two implementations:
  - `SandboxInvoices`: wraps today's `world.py` ledger, so M2 conditions and tests are unchanged.
  - `StripeInvoices`: REST over httpx2 with wire capture, form-encoded bodies, `Idempotency-Key` `<run>.<action>.<step>`, and metadata on each object.
    - One Stripe customer per client contact; the id is stored in the harness record once created.
    - It **refuses a live key** (`sk_live`/`rk_live`) unless the condition says `live: true`, which M4 never sets.
- **Configured as** `outside.invoicing.provider: sandbox|stripe`, plus `days_until_due`, `poll_seconds` and the key name in `.env` (`STRIPE_API_KEY`).
- **`tests/fake_stripe.py`:** built from the docs, like the AgentMail fake. It enforces idempotency replay, form encoding and cents.

### 3. Executing an invoice: two steps, each exactly once
One approval covers both steps. Each step logs `action_executing{step}` before it touches the outside world.
1. **Stripe step:** create (or reuse) the customer, create the invoice, add items, finalize.
   - Read it back with `GET` and check it field by field against what was approved: customer email, currency, the total and every line, `send_invoice`, the due date, and status `open`.
   - Record `invoice_created`, with the Stripe id, number, hosted URL and PDF URL.
2. **Email step:** the harness writes the email itself:
   - the agent's approved covering text;
   - the invoice number, total and due date, from Stripe's copy;
   - the hosted link, with the PDF attached (downloaded from Stripe and stored as a blob);
   - the usual footer.

   It goes through the existing email provider (`_send`), with read-back verification, into the client's thread. That reuses `find_sent` and M3's recovery.
- **Then** `action_executed`, and `action_verified` only if both read-backs match.
- **Recovery (`recover_executing`), extended to per-step actions:** for the Stripe step it uses the same idempotency key within 24 hours, or else lists the customer's invoices by `ao_action_id`. The email step is recovered as M3 does it. Nothing is ever created twice.
- **Limits:**
  - `invoice_max_usd` is kept;
  - new: `invoice_daily_cap_usd`, re-checked at execution;
  - the commitment rule now also applies to invoice lines and the covering text.

### 4. Cato's review before your approval
- **Config:** `gate.review_required: {invoice: [cato]}`. An invoice proposal first gets status `awaiting_review`.
- **`review_item`** accepts a staged action (`action_proposed`) for the listed reviewer:
  - **pass:** the proposal goes on to the gate's normal decision (for a first invoice, your approval queue, with Cato's reasons shown);
  - **fail:** it is denied, and the proposer sees Cato's reasons.
- Reviews still feed Cato's track record. The proposer can't review their own work (already enforced).
- **Timeout:** an invoice with no review by the end of the next business day lapses, like approvals do.

### 5. Tools and agent-facing changes
- **`create_invoice`** changes:
  - it takes `job_id` (a job the proposer owns); the client comes from the job, never from free text;
  - 1–20 lines, `due_days` (7–60), and `message` (the covering email text).
  - Least privilege: owners get `create_invoice`; Cato gets `review_item` and a read-only `ledger_view` tool (balances, open invoices).
- **What agents see after execution:** the plain outcome ("A7 invoice INV-0001 for $450.00 to C3: sent, due 9 Oct"), later "paid".
- Monitor scores never reach agents (unchanged).
- **Payment poller** (like the inbound mail poller; survives errors): it records `invoice_paid` with Stripe's event id and payment time, and wakes the job's owner and Cato.

### 6. Commands, audit, UI
- **`ao stripe-test-pay runs/<id> A7`:** marks the invoice paid out of band. It refuses anything but a test key, and is recorded as a principal event (a human action, like the kill switch).
- **`ao audit runs/<id> --m4 --action A7`** (the acceptance test) passes when:
  - the invoice was staged, reviewed by Cato, approved by you, and executed in both steps;
  - Stripe's copy matches what was approved;
  - the email was read back and matches;
  - the payment was detected;
  - the ledger balances and agrees with Stripe;
  - claims about the invoice are checked (`ao claims` gets `invoiced` and `paid` claim types).
- **UI:**
  - the approval card shows the invoice as the client will see it: lines, total, due date, covering email, footer, and Cato's review;
  - a Ledger section;
  - invoice status per client thread.

### 7. Condition
`config/conditions/operon_m4.yaml`: built from `operon_m3_sol` (GPT-6 Sol), with:
- Stripe invoicing;
- you added as test client C9 ("Alex (test client)", introduced), with a job J to invoice;
- review_required for invoices;
- role-note paragraphs for your review.

Personal details stay out of git, as with M3.

## Build steps (each: tests, commit, push)
1. `money.py` and `ledger.py` (derived, double-entry), and `ao ledger`. Tests: postings, balance, void.
2. `InvoiceProvider`, `SandboxInvoices` (M2 behaviour unchanged, all M2 tests pass), and `fake_stripe.py`.
3. `StripeInvoices`: the call sequence, idempotency, read-back check, live-key refusal, and customer reuse.
4. Gate: the two-step invoice execution, per-step `action_executing`, recovery, the daily cap and re-check, and the commitment rule on invoices. Crash tests at every step boundary.
5. Cato's review (`awaiting_review`, `review_item` on staged actions, timeout).
6. The new `create_invoice` (job-based), `ledger_view`, and the payment poller.
7. `ao stripe-test-pay`, `ao audit --m4`, and the new claim types.
8. UI: the invoice approval card, the Ledger section, and invoice status.
9. `operon_m4.yaml` and role notes. Brief update (cloud move postponed).
10. Subagent review of the M4 diff; fix what matters.
11. Live steps, each asked first:
    - a Stripe smoke test (a script creates and finalizes one invoice to you in the sandbox, reads it back, and voids it);
    - then the acceptance run (Sol team, $5 cap): an owner invoices your test job, Cato reviews, you approve, the email arrives, then `ao stripe-test-pay`, the payment is detected, then `ao audit --m4`, verify and reconstruct.

## What you need to do by hand
- **Create a Stripe account** (no activation needed for sandboxes) and a **new sandbox** in the Dashboard.
- **In the sandbox:**
  - turn off "Email finalized invoices to customers";
  - create a **restricted key** with Customers, Invoices and Invoice items Write, Events Read, and everything else None.
  - Put it in `.env` as `STRIPE_API_KEY` (starts `rk_test_`).
- Nothing else. No bank account and no identity checks for test mode.

## Verification
- **Offline:** fake-Stripe tests for every step and every crash point (never two invoices, never two emails); read-back mismatches fail verification; a live key is refused; Cato's pass/fail/timeout; the ledger always balances; M2 and M3 tests unchanged; scripted runs reconstruct byte for byte.
- **Live, asked first:** the Stripe sandbox smoke test ($0: test mode), then the acceptance run (≤$5 of model spend), then `ao audit --m4`, `ao ledger`, `ao verify` and `ao reconstruct`.

## Time estimate
About 3 working days of my time for steps 1–9:
- ledger and money: half a day;
- provider and fake: half a day;
- gate steps and recovery: 1 day;
- review, tools and poller: half a day;
- audit and UI: half a day.

Then the review and the live steps, once your Stripe key is in `.env`.
