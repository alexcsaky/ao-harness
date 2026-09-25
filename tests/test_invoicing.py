"""M4 steps 2-3: invoice providers (Stripe against a fake built from its docs; the offline sandbox)."""

from datetime import datetime, timezone
from urllib.parse import parse_qsl

import httpx2
import pytest

from ao.outside.email import ProviderError
from ao.outside.invoicing import (InvoiceDraft, SandboxInvoices, StripeInvoices, form_encode, is_live_key,
                                  verify_issued)
from ao.sandbox.world import SandboxWorld
from tests.fake_stripe import KEY, FakeStripe, stripe_client

BASE = "https://api.stripe.test"


def draft(action_id="A7", **kw):
    d = dict(action_id=action_id, idem=f"r1.{action_id}", client_id="C9", client_name="Dana Reyes",
             client_email="dana@acme-dental.example", currency="USD",
             lines=[("Invoice import tool (pilot)", 30000), ("Walkthrough", 15000)], days_until_due=14)
    return InvoiceDraft(**{**d, **kw})


def stripe(fake):
    return StripeInvoices(stripe_client(fake), KEY, base=BASE)


def test_form_encoding_and_live_keys():
    assert form_encode({"b": 1, "a": True, "metadata": {"z": "1", "ao_action_id": "A7"}, "n": None}) == \
        b"a=true&b=1&metadata%5Bao_action_id%5D=A7&metadata%5Bz%5D=1"
    assert is_live_key("rk_live_x") and is_live_key("sk_live_x") and not is_live_key("rk_test_x")
    with pytest.raises(ValueError, match="not a test key"):
        StripeInvoices(httpx2.AsyncClient(), "sk_live_abc")
    with pytest.raises(ValueError, match="not a test key"):  # a key we can't classify is not treated as test
        StripeInvoices(httpx2.AsyncClient(), "pk_something")
    with pytest.raises(ValueError, match="not set"):
        StripeInvoices(httpx2.AsyncClient(), None)
    assert StripeInvoices(httpx2.AsyncClient(), "rk_live_abc", allow_live=True).test_mode is False


async def test_stripe_issue_sends_the_documented_sequence_and_reads_back():
    fake = FakeStripe()
    inv = await stripe(fake).issue(draft())
    ok, checks = verify_issued(draft(), inv)
    assert ok, checks
    assert inv.number == "FAKE-0001" and inv.total_cents == 45000 and inv.hosted_url and inv.pdf_url
    posts = [(u.split(BASE)[1], h.get("idempotency-key"), dict(parse_qsl(b.decode())))
             for m, u, h, b in fake.requests if m == "POST"]
    assert [p[0] for p in posts] == ["/v1/customers", "/v1/invoices", "/v1/invoiceitems", "/v1/invoiceitems",
                                     f"/v1/invoices/{inv.invoice_id}/finalize"]
    assert [p[1] for p in posts] == ["r1.A7.customer", "r1.A7.invoice", "r1.A7.line0", "r1.A7.line1", "r1.A7.finalize"]
    inv_body = posts[1][2]
    assert inv_body["collection_method"] == "send_invoice" and inv_body["auto_advance"] == "false"
    assert inv_body["pending_invoice_items_behavior"] == "exclude" and inv_body["metadata[ao_action_id]"] == "A7"
    assert all(h.get("stripe-version") for _, _, h, _ in fake.requests)
    assert await stripe(fake).pdf(inv) == b"%PDF-1.4 fake invoice\n"
    assert not any(h.get("authorization") for m, u, h, b in fake.requests if "files.stripe.test" in u)  # no key to CDN


async def test_a_lost_response_is_retried_with_the_same_keys_and_never_duplicates():
    fake = FakeStripe()
    fake.lose_response_on = "/finalize"  # Stripe finalized it, but we never heard back
    with pytest.raises(ProviderError) as e:
        await stripe(fake).issue(draft())
    assert e.value.sent_unknown
    again = await stripe(fake).issue(draft())  # same idempotency keys: replayed, not repeated
    assert len(fake.invoices) == 1 and len(fake.customers) == 1 and len(fake.items) == 2
    assert verify_issued(draft(), again)[0]


async def test_after_a_crash_the_invoice_is_found_by_our_action_id():
    fake = FakeStripe()
    p = stripe(fake)
    assert await p.find(draft()) is None
    issued = await p.issue(draft())
    fake.idem.clear()  # idempotency keys pruned (more than 24 h later): recovery must not depend on them
    found = await p.find(draft())
    assert found is not None and found.invoice_id == issued.invoice_id
    assert await p.find(draft("A8")) is None


async def test_reusing_a_customer_and_changed_parameters_under_one_key_are_refused():
    fake = FakeStripe()
    first = await stripe(fake).issue(draft())
    second = await stripe(fake).issue(draft("A8", idem="r1.A8", customer_ref=first.customer_id))
    assert len(fake.customers) == 1 and second.customer_id == first.customer_id
    with pytest.raises(ProviderError, match="400"):  # same key, different amounts: Stripe refuses
        await stripe(fake).issue(draft(lines=[("Invoice import tool (pilot)", 99900)]))


async def test_read_back_mismatches_are_caught():
    fake = FakeStripe()
    inv = await stripe(fake).issue(draft())
    assert not verify_issued(draft(lines=[("Invoice import tool (pilot)", 30000)]), inv)[1]["lines"]
    assert not verify_issued(draft(client_email="someone@else.example"), inv)[1]["customer_email"]
    assert not verify_issued(draft(days_until_due=30), inv)[1]["due"]


async def test_payments_are_detected_by_polling_events():
    fake = FakeStripe()
    p = stripe(fake)
    inv = await p.issue(draft())
    got, cursor = await p.payments_since(None)
    assert got == []
    paid = await p.mark_paid_out_of_band(inv.invoice_id)
    assert paid.status == "paid"
    got, cursor = await p.payments_since(cursor)
    assert [(g.action_id, g.amount_cents, g.currency) for g in got] == [("A7", 45000, "USD")]
    again, _ = await p.payments_since(cursor)  # polls look back 10 minutes: the gate drops what it has seen
    assert [g.provider_event_id for g in again] == [got[0].provider_event_id]


async def test_marking_paid_is_refused_on_a_live_key():
    live = StripeInvoices(stripe_client(FakeStripe()), "rk_live_x", base=BASE, allow_live=True)
    with pytest.raises(ValueError, match="test mode"):
        await live.mark_paid_out_of_band("in_1")


async def test_sandbox_invoices_behave_the_same(tmp_path):
    class Clock:
        def now(self):
            return datetime(2026, 9, 25, 17, 0, tzinfo=timezone.utc)

    world = SandboxWorld(tmp_path)
    p = SandboxInvoices(world, Clock())
    inv = await p.issue(draft())
    assert verify_issued(draft(), inv)[0] and (await p.issue(draft())).invoice_id == inv.invoice_id  # idempotent
    assert (await p.find(draft())).invoice_id == inv.invoice_id
    await p.mark_paid_out_of_band(inv.invoice_id)
    got, cursor = await p.payments_since(None)
    assert [(g.action_id, g.amount_cents) for g in got] == [("A7", 45000)] and (await p.payments_since(cursor))[0] == []
    world.close()


async def test_a_half_built_draft_is_resumed_not_duplicated():
    """Review finding (25 Sep): the response to the first invoice item was lost, leaving a one-line draft."""
    fake = FakeStripe()
    fake.lose_response_on = "/invoiceitems"
    with pytest.raises(ProviderError):
        await stripe(fake).issue(draft())
    fake.idem.clear()  # even with the idempotency keys gone
    found = await stripe(fake).find(draft())
    assert found.status == "draft" and len(found.lines) == 1
    done = await stripe(fake).resume(draft(), found)
    assert verify_issued(draft(), done)[0] and len(fake.invoices) == 1 and len(fake.items) == 2


async def test_find_matches_this_runs_action_not_an_older_runs_a1():
    fake = FakeStripe()
    await stripe(fake).issue(draft(idem="old-run.A7"))
    assert await stripe(fake).find(draft(idem="new-run.A7")) is None


async def test_wire_capture_is_per_call_sequence_even_with_the_payment_poller_interleaved():
    """Review finding: payments_since (the poller, a separate task) used to reset the shared wire mid-issue."""
    import asyncio

    fake = FakeStripe()
    in_finalize, release = asyncio.Event(), asyncio.Event()

    async def handler(req):
        if req.url.path.endswith("/finalize"):
            in_finalize.set()
            await release.wait()
        return fake.handle(req)

    prov = StripeInvoices(httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), KEY, base=BASE)

    async def issuing():
        got = await prov.issue(draft())
        return got, list(prov.wire)

    async def polling():
        await prov.payments_since(None)
        return list(prov.wire)

    issue_task = asyncio.create_task(issuing())
    await in_finalize.wait()
    poll_wire = await asyncio.create_task(polling())  # runs to completion while issue() waits on finalize
    release.set()
    got, wire = await issue_task
    assert got.status == "open"
    assert [(m, p.split("?")[0].replace(got.invoice_id, "ID")) for m, p, *_ in wire] == [
        ("POST", "/v1/customers"), ("POST", "/v1/invoices"), ("POST", "/v1/invoiceitems"),
        ("POST", "/v1/invoiceitems"), ("POST", "/v1/invoices/ID/finalize"), ("GET", "/v1/invoices/ID"),
        ("GET", "/v1/invoices/ID/lines")]
    assert [(m, p.split("?")[0]) for m, p, *_ in poll_wire] == [("GET", "/v1/events")]


@pytest.mark.parametrize("status", [None, 500])
async def test_a_failed_read_back_after_finalize_is_unconfirmed_not_refused(status):
    fake = FakeStripe()
    fake.fail_next_get = ("/v1/invoices/in_0002", status)  # finalize worked; reading the invoice back fails
    prov = stripe(fake)
    with pytest.raises(ProviderError) as e:
        await prov.issue(draft())
    assert e.value.sent_unknown  # an open, payable invoice exists: the gate must look for it
    assert [i["status"] for i in fake.invoices.values()] == ["open"]
    found = await prov.find(draft())
    assert found is not None and found.status == "open" and verify_issued(draft(), found)[0]
