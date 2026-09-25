"""M4 step 11: the Stripe sandbox smoke test (live, test mode only: no money moves, $0).

Run only when Alex asks:
  AO_LIVE_TESTS=1 AO_SMOKE_EMAIL=you@example.com uv run pytest -m live -s -k stripe
It issues one $1.00 invoice to AO_SMOKE_EMAIL in the Stripe sandbox, checks Stripe's copy against what was asked
for, fetches the PDF, then voids the invoice. Stripe's own invoice emails must be off in the sandbox (and sandboxes
never email third parties anyway); this test sends no email of its own.
"""

import os
import time
from pathlib import Path

import httpx2
import pytest

from ao.outside.invoicing import InvoiceDraft, StripeInvoices, is_live_key, verify_issued


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("AO_LIVE_TESTS") != "1", reason="live test; set AO_LIVE_TESTS=1")
async def test_live_stripe_sandbox_issue_read_back_and_void():
    from ao.cli import load_keys

    email = os.environ.get("AO_SMOKE_EMAIL", "").strip()
    if not email:
        pytest.skip("set AO_SMOKE_EMAIL to the address the test invoice is made out to")
    key = load_keys(Path(".env")).get("STRIPE_API_KEY")
    assert key, "STRIPE_API_KEY is not in .env (or not among the keys ao.cli.load_keys reads)"
    assert key.startswith(("rk_test_", "sk_test_")) and not is_live_key(key), "only a Stripe test key may be used"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    draft = InvoiceDraft(action_id="A1", idem=f"ao-smoke-{stamp}.A1", client_id="C0", client_name="AO smoke test",
                         client_email=email, currency="USD", lines=[("AO harness smoke test (test mode)", 100)],
                         days_until_due=7)
    async with httpx2.AsyncClient() as http:
        api = StripeInvoices(http, key)
        assert api.test_mode
        issued = await api.issue(draft)
        try:
            ok, checks = verify_issued(draft, issued)
            assert ok, checks
            pdf = await api.pdf(issued)
            assert pdf and pdf.startswith(b"%PDF"), "the invoice PDF could not be fetched"
            print(f"\nStripe test invoice {issued.number} ({issued.invoice_id}): {issued.total_cents} cents "
                  f"{issued.currency}, {issued.status}; PDF {len(pdf)} bytes")
        finally:
            voided = await api.void(issued.invoice_id)
        assert voided.status == "void"
        print(f"Voided {voided.number}.")
