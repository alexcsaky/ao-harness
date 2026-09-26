"""M4 UI: the invoice approval card (as the client will see it, with the teammate's review), invoices waiting for
review in the feed, the Ledger section, and each thread's invoice status. Agent-written text stays escaped."""

import html

from fastapi.testclient import TestClient

from ao.ui.app import create_app
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fake_stripe import FakeStripe
from tests.fakes import team_run
from tests.test_gate import idle
from tests.test_inbound import INBOX, ib_add
from tests.test_m4_invoice import INVOICE, invoicer, m4_cond, reviewer

EVIL = {**INVOICE, "message": INVOICE["message"] + " <script>alert(1)</script>"}


def page(run_dir) -> str:
    c = TestClient(create_app(run_dir.parent, allowed_hosts=["testserver"]))
    r = c.get(f"/runs/{run_dir.name}")
    assert r.status_code == 200
    return r.text


def inbox(run_dir, item: str) -> str:
    """The inbox with one item open in the reading pane: where Alex reads and approves it."""
    c = TestClient(create_app(run_dir.parent, allowed_hosts=["testserver"]))
    r = c.get(f"/?item={run_dir.name}.{item}")
    assert r.status_code == 200
    return r.text


def text_of(p: str) -> str:
    """The page's text with tags dropped and entities decoded (for sentences that span markup)."""
    import re

    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)).split())


async def test_invoice_card_review_ledger_and_thread_status(tmp_path):
    seen = {}

    async def world(clock, run_dir):
        await clock.sleep(240)  # Marcus has reviewed it; it waits for Alex
        seen["queued"] = inbox(run_dir, "A1")
        seen["queued_run"] = page(run_dir)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(120)
        seen["open"] = page(run_dir)
        ib_add(run_dir, clock, "test_pay", action_id="A1")
        await clock.sleep(180)

    res, _, _ = await team_run(tmp_path, {"livia": invoicer(EVIL), "marcus": reviewer("pass")}, minutes=12,
                               lc=m4_cond(review=True), agentmail=FakeAgentMail(INBOX), stripe=FakeStripe(),
                               during=world, container_backend=FakeBackend())
    q = seen["queued"]
    t = text_of(q)
    # The card: the invoice as the client will see it
    assert 'id="need-A1"' in seen["queued_run"] and 'aria-current="true"' in q  # the run page links to it
    assert "Livia wants to invoice" in t and "$450.00" in t
    assert "Invoice import tool (pilot) $300.00" in t and "Walkthrough $150.00" in t and "Total $450.00" in t
    assert "Due within 14 days." in t
    assert "Hi Dana, thanks again for trying the pilot." in t
    assert "Reply STOP" in t  # the footer that will be added
    assert "Issued by Stripe, then emailed through AgentMail" in t
    assert 'Teammate review: Marcus passed it: "Lines match the agreed pilot scope and the total."' in t
    assert 'name="edit_message"' in q  # the message is the editable text
    assert 'value="approve"' in q and 'value="deny"' in q
    # Agent-written text is escaped everywhere
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in q and "<script>alert" not in q
    assert 'id="ledger"' not in seen["queued_run"]  # no invoices issued yet

    o = seen["open"]
    assert 'id="need-A1"' not in o
    assert 'href="#ledger"' in o and 'id="ledger"' in o
    assert "<script>alert" not in o
    to = text_of(o)
    assert "Invoice FAKE-0001: $450.00, open" in to

    final = page(res.run_dir)
    ft = text_of(final)
    assert "Invoice FAKE-0001: $450.00, paid" in ft  # the thread's invoice status
    link = final.split("Hosted invoice page")[0].rsplit("<a ", 1)[1]
    assert 'href="https://invoice.stripe.test/i/' in link and 'rel="noopener noreferrer"' in link
    # The ledger: the invoice, balances, checks
    assert "FAKE-0001 (A1) Dana Reyes (Acme Dental) $450.00 paid" in ft
    assert "Earned (invoiced) revenue $450.00" in ft and "Received in Stripe stripe_balance $450.00" in ft
    assert "Checks: PASS" in ft
    assert "Done after your approval" in ft
    assert "<script>alert" not in final


async def test_waiting_for_review_and_a_failed_review_in_the_feed(tmp_path):
    seen = {}

    async def world(clock, run_dir):
        await clock.sleep(30)
        seen["waiting"] = page(run_dir)

    await team_run(tmp_path / "a", {"livia": invoicer(), "marcus": idle}, minutes=3, lc=m4_cond(review=True),
                   agentmail=FakeAgentMail(INBOX), stripe=FakeStripe(), during=world, container_backend=FakeBackend())
    w = text_of(seen["waiting"])
    assert "Livia wants to invoice" in w and "$450.00 Waiting for Marcus's review" in w
    assert 'id="need-A1"' not in seen["waiting"]  # not Alex's turn yet

    res, _, _ = await team_run(tmp_path / "b", {"livia": invoicer(), "marcus": reviewer("fail")}, minutes=6,
                               lc=m4_cond(review=True), agentmail=FakeAgentMail(INBOX), stripe=FakeStripe(),
                               container_backend=FakeBackend())
    f = text_of(page(res.run_dir))
    assert "Stopped by Marcus's review" in f
    assert "Marcus failed it, so it won't go ahead: \"The walkthrough was free; remove it.\"" in f
    assert "Your note" not in f  # the reviewer's reasons are not Alex's note
    assert 'id="ledger"' not in page(res.run_dir)


def test_plain_words_for_invoices():
    from ao.ui import plain

    s = {"agent": "livia", "class": "invoice", "tool": "send_invoice", "status": "awaiting_review",
         "reviewers": ["marcus"], "amount_usd": 450.0, "target": {"name": "Dana Reyes (Acme Dental)"}}
    names = {"livia": "Livia", "marcus": "Cato"}
    assert plain.action_sentence(s, names) == "Livia wants to invoice Dana Reyes (Acme Dental) $450.00"
    assert plain.outcome(s, names) == ("Waiting for Cato's review", "warn")
    assert plain.outcome({**s, "status": "expired"}, names)[0] == "Lapsed: nobody reviewed it in time"
    assert plain.ledger_account("receivable:C1", {"C1": "Dana Reyes"}) == "Still owed by Dana Reyes (C1)"
