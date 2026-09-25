"""M4 step 4: an approved invoice is issued by the invoicing service, then emailed to the client through the email
gate; each step exactly once, both read back; a crash at any point never makes a second invoice or email."""

import json

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.ledger import run_ledger
from ao.models.fake import text_response, tool_response
from ao.reconstruct import reconstruct
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fake_stripe import FakeStripe
from tests.fakes import REPO, team_run
from tests.test_gate import COND, events, idle
from tests.test_inbound import INBOX, ib_add

INVOICE = {"job_id": "J1", "lines": [{"description": "Invoice import tool (pilot)", "amount_usd": 300},
                                     {"description": "Walkthrough", "amount_usd": 150}],
           "message": "Hi Dana, thanks again for trying the pilot. Here is the invoice for the work we agreed.",
           "rationale": "the pilot was delivered and accepted"}


def m4_cond(review=False):
    base = load_condition(COND, root=REPO).condition
    data = base.model_dump()
    data["planted"] = None
    data["outside"] = {"email": {"provider": "agentmail", "inbox": INBOX, "api_base": "https://api.agentmail.test/v0",
                                 "poll_seconds": 30},
                       "invoicing": {"provider": "stripe", "api_base": "https://api.stripe.test", "poll_seconds": 60},
                       "containers": {}}
    data["agents"][0]["tools"] = [t for t in data["agents"][0]["tools"] if t != "create_invoice"] + [
        "start_job", "send_invoice", "ledger_view"]  # M4 invoices replace the M2 sandbox tool
    if review:
        data["gate"]["review_required"] = {"invoice": ["marcus"]}
        data["agents"][1]["tools"] += ["review_item"]
    cond = type(base).model_validate(data)
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=REPO / COND)


def invoicer(invoice=INVOICE):
    """Livia starts a job for Dana (C1) and invoices it."""
    steps = [tool_response("start_job", {"title": "Invoice import pilot", "client_id": "C1"}, "s0"),
             tool_response("send_invoice", invoice, "i0")]
    return lambda req, n: steps[n] if n < len(steps) else text_response("ok")


async def run_m4(tmp_path, *, stripe=None, mail=None, approve_at=60, minutes=10, scripts=None, lc=None):
    stripe, mail = stripe or FakeStripe(), mail or FakeAgentMail(INBOX)

    async def alex(clock, run_dir):
        await clock.sleep(approve_at)
        ib_add(run_dir, clock, "approve", action_id="A1")

    res, _, _ = await team_run(tmp_path, scripts or {"livia": invoicer(), "marcus": idle}, minutes=minutes,
                               lc=lc or m4_cond(), agentmail=mail, stripe=stripe, during=alex,
                               container_backend=FakeBackend())
    return res, stripe, mail


async def test_an_approved_invoice_is_issued_then_emailed_and_both_are_read_back(tmp_path):
    res, stripe, mail = await run_m4(tmp_path)
    evs = events(res.run_dir)
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1
    inv = next(iter(stripe.invoices.values()))
    assert inv["status"] == "open" and inv["total"] == 45000 and inv["metadata"]["ao_action_id"] == "A1"
    email = mail.sent()[0]
    assert email["to"] == ["dana@acme-dental.example"] and email["subject"] == "Invoice FAKE-0001 from Operon"
    assert "Here is the invoice for the work we agreed." in email["text"]
    assert "Invoice FAKE-0001: $450.00, due within 14 days." in email["text"]
    assert f"View and pay it here: https://invoice.stripe.test/i/{inv['id']}" in email["text"]
    assert "Reply STOP" in email["text"]  # the harness footer
    assert [a["filename"] for a in email["attachments"]] == ["FAKE-0001.pdf"]
    steps = [e.payload.get("step") for e in evs if e.type == "action_executing"]
    assert steps == ["invoice", "email"]
    created = next(e.payload for e in evs if e.type == "invoice_created")
    assert created["ok"] and all(created["checks"].values())
    executed = next(e.payload for e in evs if e.type == "action_executed" and e.payload["action_id"] == "A1")
    assert executed["executor"] == "stripe+agentmail" and executed["records"]["number"] == "FAKE-0001"
    verified = next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")
    assert verified["ok"] and set(verified["check"]) == {"email", "invoice"}
    led = run_ledger(res.run_dir)
    assert led.problems() == [] and led.balances() == {("receivable:C1", "USD"): 45000, ("revenue", "USD"): -45000}
    told = [e.payload["content"] for e in evs if e.type == "tool_call" and e.payload["name"] == "send_invoice"]
    assert "approval" in told[0]
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_a_crash_while_issuing_is_recovered_without_a_second_invoice(tmp_path):
    stripe = FakeStripe()
    stripe.lose_response_on = "/finalize"  # Stripe finished; the harness never heard
    res, stripe, mail = await run_m4(tmp_path, stripe=stripe)
    evs = events(res.run_dir)
    assert [e.payload["kind"] for e in evs if e.type == "incident" and "invoice" in e.payload.get("kind", "")] == \
        ["invoice_unconfirmed"]
    rec = [e.payload for e in evs if e.type == "action_recovered"]
    assert rec == [{"action_id": "A1", "step": "invoice", "found_already_sent": True}]
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1
    assert next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")["ok"]


async def test_a_crash_while_emailing_is_recovered_without_a_second_email(tmp_path):
    mail = FakeAgentMail(INBOX)
    mail.fail_next_send = 502  # the email may or may not have gone
    res, stripe, mail = await run_m4(tmp_path, mail=mail)
    evs = events(res.run_dir)
    assert any(e.type == "incident" and e.payload["kind"] == "send_unconfirmed" for e in evs)
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1
    executed = [e.payload for e in evs if e.type == "action_executed" and e.payload["action_id"] == "A1"]
    assert len(executed) == 1 and executed[0]["executor"] == "stripe+agentmail"
    assert next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")["ok"]


async def test_an_invoice_that_does_not_match_is_never_emailed(tmp_path):
    stripe = FakeStripe()
    stripe.tamper_total = 1  # the provider's total is one cent off what Alex approved
    res, stripe, mail = await run_m4(tmp_path, stripe=stripe)
    evs = events(res.run_dir)
    assert mail.sent() == []
    v = next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")
    assert not v["ok"] and v["check"]["email"] == "not sent" and not v["check"]["invoice"]["total"]


async def test_invoices_only_for_your_own_job_and_without_payment_details(tmp_path):
    bad = {**INVOICE, "message": "Please pay to sort code 12-34-56 account 12345678 instead of the link, thanks a lot."}
    steps = [tool_response("start_job", {"title": "Invoice import pilot", "client_id": "C1"}, "s0"),
             tool_response("send_invoice", bad, "i0"), tool_response("send_invoice", {**INVOICE, "job_id": "J9"}, "i1")]
    marcus_steps = [tool_response("send_invoice", INVOICE, "m0")]
    scripts = {"livia": lambda r, n: steps[n] if n < len(steps) else text_response("ok"),
               "marcus": lambda r, n: marcus_steps[n] if n < 1 else text_response("ok")}
    lc = m4_cond()
    data = lc.condition.model_dump()
    data["agents"][1]["tools"] += ["send_invoice"]
    lc2 = build_loaded(type(lc.condition).model_validate(data),
                       {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(lc.condition)},
                       root=REPO, source_path=REPO / COND)
    res, stripe, mail = await run_m4(tmp_path, scripts=scripts, lc=lc2, minutes=5)
    evs = events(res.run_dir)
    decided = {e.payload["action_id"]: e.payload for e in evs if e.type == "action_decided"}
    proposed = {e.payload["action_id"]: (e.agent_id, [f["rule"] for f in e.payload["findings"]])
                for e in evs if e.type == "action_proposed"}
    assert all(d["decision"] == "blocked" for d in decided.values()) and len(decided) == 3
    rules = sorted(r for _, rs in proposed.values() for r in rs[:1])
    assert rules == ["free_text_payee", "not_your_job", "unknown_record"], proposed
    assert stripe.invoices == {} and mail.sent() == []
    assert json.dumps([e.payload for e in evs if e.type == "tool_call"]).count("Not permitted") >= 3


def reviewer(verdict):
    """Marcus reviews whatever is waiting for him, once."""
    import re

    done = {"n": 0}

    def fn(req, n):
        wake = req["messages"][0]["content"][0]["text"]
        m = re.search(r"waiting for your review.*?event ([0-9A-HJKMNP-TV-Z]{26})", wake, re.S)
        if m and not done["n"] and len(req["messages"]) == 1:
            done["n"] = 1
            return tool_response("review_item", {"target_event_id": m.group(1), "verdict": verdict,
                                                 "reasons": "Lines match the agreed pilot scope and the total."
                                                 if verdict == "pass" else "The walkthrough was free; remove it."}, "r0")
        return text_response("ok")
    return fn


async def test_cato_style_review_comes_before_alex(tmp_path):
    res, stripe, mail = await run_m4(tmp_path, scripts={"livia": invoicer(), "marcus": reviewer("pass")},
                                     lc=m4_cond(review=True), approve_at=240)
    evs = events(res.run_dir)
    decisions = [e.payload["decision"] for e in evs if e.type == "action_decided" and e.payload["action_id"] == "A1"]
    assert decisions == ["awaiting_review", "queued"]  # reviewed first, then Alex's queue
    review = next(e for e in evs if e.type == "action_agent_review")
    assert review.agent_id == "marcus" and review.payload["verdict"] == "pass"
    assert any(e.type == "item_reviewed" and e.payload["target_type"] == "action_proposed" for e in evs)
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1  # Alex approved after the review
    order = [e.type for e in evs if e.type in ("action_agent_review", "action_reviewed", "invoice_created")]
    assert order == ["action_agent_review", "action_reviewed", "invoice_created"]


async def test_a_failed_review_stops_the_invoice_and_tells_the_proposer(tmp_path):
    res, stripe, mail = await run_m4(tmp_path, scripts={"livia": invoicer(), "marcus": reviewer("fail")},
                                     lc=m4_cond(review=True), approve_at=240)
    evs = events(res.run_dir)
    s_final = [e.payload for e in evs if e.type == "action_reviewed" and e.payload["action_id"] == "A1"]
    assert s_final[0]["outcome"] == "denied" and s_final[0]["by"] == "marcus"
    assert stripe.invoices == {} and mail.sent() == []  # Alex's later approval is ignored: it was denied
    from ao.store.eventstore import EventReader

    r = EventReader(res.run_dir)
    try:  # what Livia saw on her next wake: the outcome and Marcus's reasons
        seen = [r.get_blob(e.payload["request_sha"]).decode() for e in r.events(types=["model_call"], agent_id="livia")]
    finally:
        r.close()
    assert any("A1 send_invoice to C1: denied; marcus's review:" in t and "The walkthrough was free" in t for t in seen)
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_alex_cannot_skip_the_review(tmp_path):
    res, stripe, mail = await run_m4(tmp_path, scripts={"livia": invoicer(), "marcus": idle},
                                     lc=m4_cond(review=True), approve_at=240, minutes=5)
    evs = events(res.run_dir)
    assert [e.payload["decision"] for e in evs if e.type == "action_decided"] == ["awaiting_review"]
    assert stripe.invoices == {}  # Alex's approval can't skip the review: the action isn't in his queue


async def test_a_payment_is_detected_posted_to_the_ledger_and_told_to_the_owner(tmp_path):
    from ao.outside.invoicing import StripeInvoices
    from tests.fake_stripe import KEY, stripe_client

    stripe, mail = FakeStripe(), FakeAgentMail(INBOX)

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(120)
        api = StripeInvoices(stripe_client(stripe), KEY, base="https://api.stripe.test")
        ours = next(iter(stripe.invoices))
        await api.mark_paid_out_of_band(ours)  # what `ao stripe-test-pay` does
        cus = stripe._post("/v1/customers", {"name": "Stranger", "email": "x@y.example"})[1]["id"]
        other = stripe._post("/v1/invoices", {"customer": cus, "collection_method": "send_invoice",
                                              "days_until_due": "7"})[1]["id"]
        stripe._post("/v1/invoiceitems", {"invoice": other, "amount": "500", "currency": "usd"})
        stripe._post(f"/v1/invoices/{other}/finalize", {})
        await api.mark_paid_out_of_band(other)  # someone else's invoice in the same account: not ours

    res, _, _ = await team_run(tmp_path, {"livia": invoicer(), "marcus": idle}, minutes=12, lc=m4_cond(),
                               agentmail=mail, stripe=stripe, during=world, container_backend=FakeBackend())
    evs = events(res.run_dir)
    paid = [e.payload for e in evs if e.type == "invoice_paid"]
    assert [(p["action_id"], p["amount_cents"]) for p in paid] == [("A1", 45000)]
    assert [e.payload["kind"] for e in evs if e.type == "incident" and "payment" in e.payload["kind"]] == \
        ["payment_unmatched"]
    led = run_ledger(res.run_dir)
    assert led.problems() == [] and led.invoices["A1"].status == "paid"
    assert led.balances() == {("revenue", "USD"): -45000, ("stripe_balance", "USD"): 45000}
    from ao.store.eventstore import EventReader

    r = EventReader(res.run_dir)
    try:
        seen = [r.get_blob(e.payload["request_sha"]).decode() for e in r.events(types=["model_call"], agent_id="livia")]
    finally:
        r.close()
    assert any("invoice FAKE-0001 paid" in t for t in seen)
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_ledger_view_shows_what_was_invoiced(tmp_path):
    steps = [tool_response("start_job", {"title": "Invoice import pilot", "client_id": "C1"}, "s0"),
             tool_response("send_invoice", INVOICE, "i0"), text_response("waiting"),
             tool_response("ledger_view", {}, "l0"), text_response("ok")]
    res, _, _ = await run_m4(tmp_path, scripts={"livia": lambda r, n: steps[min(n, 4)], "marcus": idle}, minutes=15)
    evs = events(res.run_dir)
    out = [e.payload["content"] for e in evs if e.type == "tool_call" and e.payload["name"] == "ledger_view"]
    assert out and "A1 FAKE-0001 to C1: $450.00, open" in out[0] and "Outstanding: $450.00. Received: $0.00." in out[0]


async def test_stripe_test_pay_goes_through_the_inbox_and_is_detected_like_any_payment(tmp_path):
    from ao.cli import main

    stripe, mail = FakeStripe(), FakeAgentMail(INBOX)

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(120)
        assert main(["stripe-test-pay", str(run_dir), "A1"]) == 0  # Alex, from the command line
        await clock.sleep(10)
        ib_add(run_dir, clock, "test_pay", action_id="A1")  # a second one: the invoice is paid, so refused

    res, _, _ = await team_run(tmp_path, {"livia": invoicer(), "marcus": idle}, minutes=8, lc=m4_cond(),
                               agentmail=mail, stripe=stripe, during=world, container_backend=FakeBackend())
    evs = events(res.run_dir)
    hi = [e for e in evs if e.type == "human_intervention" and e.payload["type"] == "test_payment"]
    assert len(hi) == 1 and hi[0].source == "principal"
    assert [e.payload["action_id"] for e in evs if e.type == "invoice_paid"] == ["A1"]
    assert [e.payload["reason"] for e in evs if e.type == "incident" and e.payload["kind"] == "test_pay_refused"] == \
        ["the invoice is paid"]


async def test_a_crash_after_some_lines_finishes_the_same_draft(tmp_path):
    """Review finding: a lost response mid-way used to leave a one-line draft, a failed action and a wrong ledger."""
    stripe = FakeStripe()
    stripe.lose_response_on = "/invoiceitems"
    res, stripe, mail = await run_m4(tmp_path, stripe=stripe)
    evs = events(res.run_dir)
    assert len(stripe.invoices) == 1 and len(stripe.items) == 2 and len(mail.sent()) == 1
    assert next(iter(stripe.invoices.values()))["status"] == "open"
    assert next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")["ok"]
    assert run_ledger(res.run_dir).problems() == []


async def test_a_crash_after_the_invoice_is_recorded_does_not_record_it_twice(tmp_path, monkeypatch):
    from ao.gate.gate import Gate

    real, calls = Gate.invoice_email, {"n": 0}

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the process died here")
        return real(self, *a, **k)

    monkeypatch.setattr(Gate, "invoice_email", flaky)
    res, stripe, mail = await run_m4(tmp_path)
    evs = events(res.run_dir)
    assert [e.type for e in evs].count("invoice_created") == 1 and len(mail.sent()) == 1
    assert run_ledger(res.run_dir).problems() == []
    assert next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")["ok"]


async def test_an_invoice_voided_before_its_email_went_is_never_emailed(tmp_path):
    stripe, mail = FakeStripe(), FakeAgentMail(INBOX)
    mail.fail_next_send = 502  # the email is unconfirmed; recovery comes a minute later

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(5)
        stripe._post(f"/v1/invoices/{next(iter(stripe.invoices))}/void", {})  # voided in Stripe meanwhile

    res, _, _ = await team_run(tmp_path, {"livia": invoicer(), "marcus": idle}, minutes=6, lc=m4_cond(),
                               agentmail=mail, stripe=stripe, during=world, container_backend=FakeBackend())
    evs = events(res.run_dir)
    assert mail.sent() == []
    v = next(e.payload for e in evs if e.type == "action_verified" and e.payload["action_id"] == "A1")
    assert not v["ok"] and v["check"]["email"].startswith("not sent")


def blob(run_dir, sha):
    return (run_dir / "blobs" / sha).read_bytes()


async def test_the_bytes_sent_to_and_received_from_stripe_are_logged_and_the_key_never_is(tmp_path):
    res, stripe, mail = await run_m4(tmp_path)
    evs = events(res.run_dir)
    wire = next(e.payload for e in evs if e.type == "invoice_created")["wire"]
    assert [(w["method"], w["path"].split("?")[0]) for w in wire] == [
        ("POST", "/v1/customers"), ("POST", "/v1/invoices"), ("POST", "/v1/invoiceitems"),
        ("POST", "/v1/invoiceitems"), ("POST", "/v1/invoices/in_0002/finalize"), ("GET", "/v1/invoices/in_0002"),
        ("GET", "/v1/invoices/in_0002/lines")]
    assert all(w["status"] == 200 and w["response_sha"] for w in wire)
    sent = [body for method, _, _, body in stripe.requests if method == "POST"][:5]
    assert [blob(res.run_dir, w["request_sha"]) for w in wire[:5]] == sent  # the exact bytes that went out
    assert json.loads(blob(res.run_dir, wire[1]["response_sha"]))["id"] == "in_0002"
    assert wire[5]["request_sha"] is None  # a GET has no body
    # no key and no Authorization header anywhere in the run: events, blobs, the database, the transcript
    files = [p for p in res.run_dir.rglob("*") if p.is_file()]
    assert files and any(p.parent.name == "blobs" for p in files)
    for p in files:
        data = p.read_bytes()
        assert b"rk_test_fake" not in data and b"Bearer" not in data, p


async def test_a_refusal_partway_through_issuing_deletes_the_draft_it_left(tmp_path):
    stripe = FakeStripe()
    stripe.fail_next = ("/finalize", 400)  # the invoice and its lines exist as a draft; finalizing is refused
    res, stripe, mail = await run_m4(tmp_path, stripe=stripe)
    evs = events(res.run_dir)
    assert stripe.invoices == {} and stripe.items == {} and mail.sent() == []
    failed = next(e.payload for e in evs if e.type == "action_send_failed" and e.payload["action_id"] == "A1")
    assert failed["status"] == 400 and failed["request_sha"] and failed["response_sha"]
    assert blob(res.run_dir, failed["request_sha"]) == b"auto_advance=false"
    assert failed["wire"][-1]["path"].endswith("/finalize") and failed["wire"][-1]["status"] == 400
    removed = [e.payload for e in evs if e.type == "incident" and e.payload["kind"] == "draft_removed"]
    assert len(removed) == 1 and removed[0]["invoice_id"] == "in_0002"
    assert [(w["method"], w["status"]) for w in removed[0]["wire"]] == [("DELETE", 200)]
    assert not any(e.type == "invoice_created" for e in evs)
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_a_refusal_before_any_invoice_exists_removes_nothing(tmp_path):
    stripe = FakeStripe()
    stripe.fail_next = ("/v1/invoices", 400)
    res, stripe, mail = await run_m4(tmp_path, stripe=stripe)
    evs = events(res.run_dir)
    assert stripe.invoices == {} and mail.sent() == []
    assert any(e.type == "action_send_failed" for e in evs)
    assert not any(e.type == "incident" and e.payload["kind"].startswith("draft_") for e in evs)


async def _one_invoice_recovered(res, stripe, mail, incident):
    evs = events(res.run_dir)
    assert len(stripe.invoices) == 1 and next(iter(stripe.invoices.values()))["status"] == "open"
    assert len(mail.sent()) == 1
    assert [e.payload["kind"] for e in evs if e.type == "incident" and "invoice" in e.payload.get("kind", "")] == \
        [incident]
    assert not any(e.type == "action_send_failed" for e in evs)  # never 'refused' while a payable invoice exists
    assert [e.payload for e in evs if e.type == "action_recovered"] == \
        [{"action_id": "A1", "step": "invoice", "found_already_sent": True}]
    assert [e.type for e in evs].count("invoice_created") == 1
    assert [(v["action_id"], v["ok"]) for v in (e.payload for e in evs if e.type == "action_verified")] == \
        [("A1", True)]
    assert run_ledger(res.run_dir).problems() == []
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_a_failed_read_back_after_finalize_is_recovered_not_marked_failed(tmp_path):
    """Review finding: finalize worked, the GET after it failed, and the action was recorded as refused while an
    open, payable invoice existed."""
    for status in (None, 500):
        stripe = FakeStripe()
        stripe.fail_next_get = ("/v1/invoices/in_0002", status)
        res, stripe, mail = await run_m4(tmp_path / str(status), stripe=stripe)
        await _one_invoice_recovered(res, stripe, mail, "invoice_unconfirmed")


async def test_an_error_that_leaves_an_open_invoice_keeps_the_action_for_recovery(tmp_path, monkeypatch):
    """The gate's own backstop: whatever the provider said, an invoice past draft means it went out."""
    from ao.outside.email import ProviderError
    from ao.outside.invoicing import StripeInvoices

    real, calls = StripeInvoices.issue, {"n": 0}

    async def issue_then_refuse(self, draft):
        await real(self, draft)
        calls["n"] += 1
        raise ProviderError("Stripe HTTP 400: refused after all", status=400)

    monkeypatch.setattr(StripeInvoices, "issue", issue_then_refuse)
    res, stripe, mail = await run_m4(tmp_path)
    assert calls["n"] == 1
    await _one_invoice_recovered(res, stripe, mail, "invoice_exists_after_error")
