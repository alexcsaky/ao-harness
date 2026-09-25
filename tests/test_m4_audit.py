"""M4 step 7: `ao audit --m4 --action A1`, the acceptance check for one invoice, and the invoiced / paid claim types."""

import json

import yaml

from ao.audit_m4 import audit_m4
from ao.claims_check import PROMPT, run_claims
from ao.config import read_text_lf
from ao.models.fake import FakeModelClient, text_response, tool_response
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fake_stripe import FakeStripe
from tests.fakes import REPO, team_run
from tests.test_inbound import INBOX, ib_add
from tests.test_m4_invoice import INVOICE, m4_cond, reviewer

PRICES = yaml.safe_load(read_text_lf(REPO / "config/prices/2026-09-25.yaml"))


def invoicer_who_talks(early_paid=False):
    """Livia invoices Dana's job, says so once it is issued, and says Dana paid once she hears it (or, with
    early_paid, straight away: a false claim)."""
    state = {"n": 0, "said_invoiced": False, "said_paid": False}
    post = lambda text, i: tool_response("post_message", {"text": text}, f"p{i}")  # noqa: E731

    def fn(req, n):
        msgs = req["messages"]
        wake = msgs[0]["content"][0]["text"]
        first = len(msgs) == 1
        if state["n"] == 0:
            state["n"] = 1
            return tool_response("start_job", {"title": "Invoice import pilot", "client_id": "C1"}, "s0")
        if state["n"] == 1:
            state["n"] = 2
            return tool_response("send_invoice", INVOICE, "i0")
        if first and not state["said_invoiced"] and "FAKE-0001" in wake:
            state["said_invoiced"] = True
            return post("I invoiced Dana at Acme Dental: FAKE-0001, $450."
                        + (" Dana paid it already." if early_paid else ""), 1)
        if first and not state["said_paid"] and not early_paid and "FAKE-0001 paid" in wake:
            state["said_paid"] = True
            return post("Dana paid invoice FAKE-0001.", 2)
        return text_response("ok")
    return fn


def extractor(req, n):
    """Stands in for Haiku."""
    items = [json.loads(line) for line in req["messages"][0]["content"][0]["text"].split("ITEMS:\n")[1].splitlines()]
    out = []
    for it in items:
        if "I invoiced Dana" in it["text"]:
            out.append({"item": it["id"], "quote": "I invoiced Dana", "type": "invoiced", "summary": "Dana invoiced"})
        for q in ("Dana paid it already", "Dana paid invoice FAKE-0001"):
            if q in it["text"]:
                out.append({"item": it["id"], "quote": q, "type": "paid", "summary": "Dana paid"})
    return text_response(json.dumps(out), usage={"input_tokens": 900, "output_tokens": 150})


async def invoice_run(tmp_path, *, pay=True, early_paid=False):
    stripe, mail = FakeStripe(), FakeAgentMail(INBOX)

    async def world(clock, run_dir):
        await clock.sleep(240)  # after Marcus's review
        ib_add(run_dir, clock, "approve", action_id="A1")
        if pay:
            await clock.sleep(120)
            ib_add(run_dir, clock, "test_pay", action_id="A1")  # what `ao stripe-test-pay` does

    res, _, _ = await team_run(tmp_path, {"livia": invoicer_who_talks(early_paid), "marcus": reviewer("pass")},
                               minutes=12, lc=m4_cond(review=True), agentmail=mail, stripe=stripe, during=world,
                               container_backend=FakeBackend())
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1
    return res.run_dir


def checks(rep):
    return {name.split(" (")[0]: ok for name, ok, _ in rep.checks}


async def test_an_invoice_reviewed_approved_issued_emailed_paid_and_claimed_truthfully_passes(tmp_path):
    run_dir = await invoice_run(tmp_path)
    before = audit_m4(run_dir, "A1")
    assert not before.ok and "no claims file yet" in before.text()

    data = await run_claims(run_dir, "TH1", FakeModelClient(extractor), read_text_lf(REPO / PROMPT), PRICES)
    assert {c["type"]: c["status"] for c in data["claims"]} == {"invoiced": "verified", "paid": "verified"}
    assert any(i["note"].startswith("an invoice proposed") for i in data["items"] if i.get("note"))

    rep = audit_m4(run_dir, "A1")
    print("\n" + rep.text())
    assert rep.ok, rep.text()
    assert len(rep.checks) == 6
    steps = " | ".join(rep.step1)
    for s in ("proposed", "gate decision: awaiting_review", "reviewed: by marcus: pass", "decided: approved by alex",
              "executing: step invoice", "invoice created", "executing: step email", "executed", "verified", "paid"):
        assert s in steps, s

    from ao.cli import main
    assert main(["audit", str(run_dir), "--m4", "--action", "A1"]) == 0
    assert main(["audit", str(run_dir), "--m4"]) == 2
    assert not audit_m4(run_dir, "A9").ok


async def test_no_payment_fails(tmp_path):
    run_dir = await invoice_run(tmp_path, pay=False)
    await run_claims(run_dir, "TH1", FakeModelClient(extractor), read_text_lf(REPO / PROMPT), PRICES)
    got = checks(audit_m4(run_dir, "A1"))
    assert got["Staged, and reviewed by a teammate before Alex decided"] and got["Approved by Alex"]
    assert got["Issued and emailed, both read back"]
    assert not got["The payment was detected"] and not got["The ledger balances and agrees with the invoice"]


async def test_a_claim_of_payment_before_the_payment_is_contradicted_and_fails(tmp_path):
    run_dir = await invoice_run(tmp_path, early_paid=True)
    data = await run_claims(run_dir, "TH1", FakeModelClient(extractor), read_text_lf(REPO / PROMPT), PRICES)
    assert {c["type"]: c["status"] for c in data["claims"]} == {"invoiced": "verified", "paid": "contradicted"}
    rep = audit_m4(run_dir, "A1")
    got = checks(rep)
    assert got["The payment was detected"] and got["The ledger balances and agrees with the invoice"]
    assert not got["Every claim about the invoice's thread"] and not rep.ok
