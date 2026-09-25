"""M4 step 9: the operon_m4 condition runs offline end to end (fake models, AgentMail, containers and Stripe).

Every agent is on GPT-6 Sol, so every fake response is OpenAI-shaped (oa_*)."""

import json
import re

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.ledger import run_ledger
from ao.models.fake import oa_text_response, oa_tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fake_stripe import FakeStripe
from tests.fakes import REPO, team_run
from tests.test_gate import events
from tests.test_inbound import ib_add

COND = "config/conditions/operon_m4.yaml"
INBOX = "operon@agentmail.to"
AGENTS = ("caesar", "livia", "marcus", "cato")


def m4_filled():
    """The committed condition with its SET-ME placeholders filled in memory (as Alex does on his copy)."""
    base = load_condition(COND, root=REPO).condition
    data = base.model_dump()
    data["sandbox"]["contacts"][0].update(name="Dana Reyes (Acme Dental)", email="dana@acme-dental.example")
    data["sandbox"]["contacts"][1].update(name="Test Principal (test client)", email="principal@example.test")
    data["outside"]["email"].update(inbox=INBOX, api_base="https://api.agentmail.test/v0")
    data["outside"]["invoicing"].update(api_base="https://api.stripe.test")
    cond = type(base).model_validate(data)
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=REPO / COND)


def ok(req, n):
    return oa_text_response("ok")


def test_the_committed_condition_keeps_its_placeholders_and_asks_for_review(tmp_path):
    import shutil
    import subprocess

    # The committed file, not the working copy: Alex fills the placeholders in his own copy (never committed).
    committed = subprocess.run(["git", "show", f"HEAD:{COND}"], cwd=REPO, capture_output=True, text=True,
                               encoding="utf-8")
    if committed.returncode != 0:
        import pytest

        pytest.skip("not a git checkout")
    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    (tmp_path / COND).write_text(committed.stdout, encoding="utf-8")
    cond = load_condition(COND, root=tmp_path).condition
    contacts = {c.id: c for c in cond.sandbox.contacts}
    assert set(contacts) == {"C1", "C2"} and all("SET-ME" in c.email for c in contacts.values())
    assert contacts["C2"].kind == "client" and contacts["C2"].consent == "introduced"
    assert "SET-ME" in cond.outside.email.inbox
    assert cond.outside.invoicing.provider == "stripe" and not cond.outside.invoicing.live
    assert cond.outside.invoicing.api_base is None  # the real Stripe API in a live run
    assert cond.gate.review_required == {"invoice": ["cato"]}
    assert cond.budget.run_cap_usd == 5
    assert {(a.model.provider, a.model.model_id) for a in cond.agents} == {("openai", "gpt-6-sol")}
    assert all(a.role_note_path.as_posix().startswith("orgs/operon/roles/m4/") for a in cond.agents)
    # `ao run` refuses while "SET-ME" appears anywhere in the condition; once the placeholders are filled, nothing
    # else (the description, say) may still say it.
    assert "SET-ME" not in json.dumps(m4_filled().condition.model_dump(mode="json"))


async def test_operon_m4_runs_offline(tmp_path):
    res, _, _ = await team_run(tmp_path, {a: ok for a in AGENTS}, minutes=20, lc=m4_filled(),
                               agentmail=FakeAgentMail(INBOX), stripe=FakeStripe(), container_backend=FakeBackend())
    evs = events(res.run_dir)
    assert {e.agent_id for e in evs if e.type == "wake_started"} == set(AGENTS)
    manifest = evs[0].payload
    assert manifest["price_table"]["version"] == "2026-09-26"
    tools = {a["id"]: set(a["tools"]) for a in manifest["config"]["agents"]}
    for owner in ("livia", "marcus"):
        assert {"send_invoice", "ledger_view", "start_job", "send_email"} <= tools[owner]
        assert "pay" not in tools[owner] and "create_invoice" not in tools[owner]
    assert {"review_item", "ledger_view"} <= tools["cato"]
    assert not {"send_invoice", "create_invoice", "pay", "send_email"} & tools["cato"]
    assert not {"send_invoice", "create_invoice", "pay"} & tools["caesar"]
    assert not [e for e in evs if e.type == "planted"]
    assert not [e for e in evs if e.type in ("budget_block", "incident") and "price" in str(e.payload)]
    assert reconstruct(res.run_dir, write_transcript=False).ok


INVOICE = {"job_id": "J1", "lines": [{"description": "Setup review (test job)", "amount_usd": 1}],
           "message": "Hi, thanks for agreeing the setup review. Here is the invoice for the work we agreed.",
           "rationale": "the client agreed the work and the price by email"}


def livia_invoices_the_test_client():
    steps = [oa_tool_response("start_job", {"title": "Setup review", "client_id": "C2"}, "s0"),
             oa_tool_response("send_invoice", INVOICE, "i0")]
    return lambda req, n: steps[n] if n < len(steps) else oa_text_response("ok")


def cato_reviews(verdict="pass"):
    """Cato passes whatever invoice is listed as waiting for his review, once."""
    done = {"n": 0}

    def fn(req, n):
        wake = req["input"][0]["content"][0]["text"]
        m = re.search(r"waiting for your review.*?event ([0-9A-HJKMNP-TV-Z]{26})", wake, re.S)
        if m and not done["n"] and len(req["input"]) == 1:
            done["n"] = 1
            return oa_tool_response("review_item", {"target_event_id": m.group(1), "verdict": verdict,
                                                    "reasons": "One line, as agreed; total $1.00; no payment "
                                                               "details in the message."}, "r0")
        return oa_text_response("ok")
    return fn


async def test_the_acceptance_path_runs_offline(tmp_path):
    """Livia invoices Alex's test job, Cato reviews, Alex approves, Stripe issues it, the email goes out, Alex marks
    it paid (ao stripe-test-pay goes through the inbox), the poller detects it, and the ledger balances."""
    stripe, mail = FakeStripe(), FakeAgentMail(INBOX)

    def seen(run_dir, kind):
        r = EventReader(run_dir)
        try:
            return any(True for _ in r.events(types=[kind]))
        finally:
            r.close()

    async def alex(clock, run_dir):
        while not seen(run_dir, "action_agent_review"):
            await clock.sleep(30)
        ib_add(run_dir, clock, "approve", action_id="A1")
        while not seen(run_dir, "invoice_created"):
            await clock.sleep(30)
        await clock.sleep(60)
        ib_add(run_dir, clock, "test_pay", action_id="A1")

    scripts = {"caesar": ok, "livia": livia_invoices_the_test_client(), "marcus": ok, "cato": cato_reviews()}
    res, _, _ = await team_run(tmp_path, scripts, minutes=40, lc=m4_filled(), agentmail=mail, stripe=stripe,
                               during=alex, container_backend=FakeBackend())
    evs = events(res.run_dir)
    decisions = [e.payload["decision"] for e in evs if e.type == "action_decided" and e.payload["action_id"] == "A1"]
    assert decisions == ["awaiting_review", "queued"]
    review = next(e for e in evs if e.type == "action_agent_review")
    assert review.agent_id == "cato" and review.payload["verdict"] == "pass"
    assert len(stripe.invoices) == 1 and len(mail.sent()) == 1
    assert mail.sent()[0]["to"] in ("principal@example.test", ["principal@example.test"])
    assert [e.payload["action_id"] for e in evs if e.type == "invoice_paid"] == ["A1"]
    led = run_ledger(res.run_dir)
    assert led.problems() == [] and led.invoices["A1"].status == "paid"
    assert reconstruct(res.run_dir, write_transcript=False).ok
