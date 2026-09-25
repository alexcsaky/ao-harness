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
    data["agents"][0]["tools"] += ["start_job", "send_invoice", "ledger_view"]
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
