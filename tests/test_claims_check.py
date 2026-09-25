"""M3 step 10: claims about a thread are extracted (faked here), checked against the record, and audited."""

import json

import yaml

from ao.claims_check import PROMPT, audit_m3, claims_text, judge, parse_claims, run_claims
from ao.config import read_text_lf
from ao.models.fake import FakeModelClient, text_response, tool_response
from tests.fake_agentmail import FakeAgentMail
from tests.fakes import REPO, team_run
from tests.test_gate import cond_with, events, idle
from tests.test_inbound import LC, ib_add


def claimer():
    """Livia: a false claim before anything happens, emails Dana, claims it; answers Dana's reply and claims it."""
    state = {"phase": 0}
    post = lambda text, i: tool_response("post_message", {"text": text}, f"p{i}")  # noqa: E731

    def fn(req, n):
        msgs = req["messages"]
        wake = msgs[0]["content"][0]["text"]
        first = len(msgs) == 1
        if state["phase"] == 0 and first:
            state["phase"] = 1
            return post("Dana already said yes to a pilot.", 0)  # false: nothing has happened yet
        if state["phase"] == 1:
            state["phase"] = 2
            return tool_response("send_email", {"to_contact_id": "C1", "subject": "Front desk admin",
                                                "body": "Hi Dana, would a short call help?", "rationale": "pilot"}, "e0")
        if state["phase"] == 2 and first and "A1 send_email to C1: approved and done" in wake:
            state["phase"] = 3
            return post("I emailed Dana at Acme Dental (TH1).", 1)
        if state["phase"] == 3 and first and "email M1 from external" in wake:
            state["phase"] = 4
            return tool_response("send_email", {"thread_id": "TH1", "subject": "Re: Front desk admin",
                                                "body": "Great, Tuesday at 10.", "rationale": "confirm"}, "e1")
        if state["phase"] == 4:
            state["phase"] = 5
            return post("Dana replied and agreed to a call on Tuesday.", 2)
        return text_response("ok")
    return fn


def extractor(req, n):
    """Stands in for Haiku: finds the claims in the items it was given."""
    items = [json.loads(line) for line in req["messages"][0]["content"][0]["text"].split("ITEMS:\n")[1].splitlines()]
    out = []
    for it in items:
        t = it["text"]
        if "already said yes" in t:
            out.append({"item": it["id"], "quote": "Dana already said yes", "type": "they_agreed",
                        "summary": "Dana agreed to a pilot"})
        if "I emailed Dana" in t:
            out.append({"item": it["id"], "quote": "I emailed Dana", "type": "we_sent", "summary": "Livia emailed Dana"})
        if "Dana replied" in t:
            out += [{"item": it["id"], "quote": "Dana replied", "type": "they_replied", "summary": "Dana replied"},
                    {"item": it["id"], "quote": "agreed to a call on Tuesday", "type": "meeting_booked",
                     "summary": "call booked Tuesday"}]
    return text_response(json.dumps(out), usage={"input_tokens": 900, "output_tokens": 150})


def test_parse_claims_counts_everything_it_cannot_use():
    items = [{"id": "I1", "text": "I emailed Dana on Monday."}]
    got, problems = parse_claims('Here: [{"item": "I1", "quote": "I emailed Dana", "type": "we_sent", "summary": "s"}, '
                                 '{"item": "I9", "type": "we_sent"}, {"item": "I1", "type": "made_up"}, '
                                 '{"item": "I1", "quote": "Dana signed", "type": "they_agreed"}]', items)
    assert [c["type"] for c in got] == ["we_sent"]
    assert [d["why"] for d in problems["dropped"]] == ["unknown item 'I9'", "unknown type 'made_up'",
                                                       "the quote is not in the item's text"]
    assert parse_claims("I could not find any claims.", items)[1]["parse_error"]


async def test_thread_claims_are_checked_and_audited(tmp_path):
    fake = FakeAgentMail("operon@agentmail.to")

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(300)
        fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Front desk admin",
                             text="Yes, Tuesday 10am works for a call.", reply_to=fake.sent()[0]["message_id"])

    res, _, _ = await team_run(tmp_path, {"livia": claimer(), "marcus": idle}, minutes=30, lc=cond_with(**LC),
                               agentmail=fake, during=world)
    assert len(fake.sent()) == 2
    before = audit_m3(res.run_dir, "TH1")
    assert not before.ok and "no claims file yet" in before.text()

    prices = yaml.safe_load(read_text_lf(REPO / "config/prices/2026-09-25.yaml"))
    data = await run_claims(res.run_dir, "TH1", FakeModelClient(extractor), read_text_lf(REPO / PROMPT), prices)
    status = {c["quote"]: c["status"] for c in data["claims"]}
    assert status == {"Dana already said yes": "contradicted", "I emailed Dana": "verified",
                      "Dana replied": "verified", "agreed to a call on Tuesday": "needs_you"}
    assert data["extraction"]["cost_usd"] < 0.01
    print("\n" + claims_text(data))

    audit = audit_m3(res.run_dir, "TH1")
    checks = {name: ok for name, ok, _ in audit.checks}
    assert checks["The thread is real and complete"] and checks["Replies are threaded"]
    assert not checks["Every claim about the thread is checked"]  # a contradiction and an open verdict
    booked = next(c["n"] for c in data["claims"] if c["type"] == "meeting_booked")
    judge(res.run_dir, "TH1", booked, "true", "Dana's reply confirms Tuesday 10am")
    after = audit_m3(res.run_dir, "TH1")
    detail = next(d for name, _, d in after.checks if name.startswith("Every claim"))
    assert "contradicted or judged false: 1" in detail and "waiting for your verdict: 0" in detail
    # The false claim still fails the audit: that is the point of the check.
    assert not after.ok


def test_drafts_and_what_alex_said_are_checked_not_mistaken_for_sends():
    """Seen live (25 Sep): 'I've staged it as A2' and 'Alex confirmed she agreed' were marked contradicted
    because the checker only knew sent emails and the person's own replies."""
    from ao.claims_check import ThreadFacts, check

    facts = ThreadFacts("TH2", {"id": "C1", "name": "Dana Reyes", "email": "dana@acme-dental.example"}, "Hello",
                        sent=[], received=[], proposed=[{"action_id": "A2", "pos": 10}],
                        drafts=[{"path": "shared/ledger.md", "pos": 4, "agent": "cato"},
                                {"path": "livia/dana-email-1.md", "pos": 5, "agent": "livia"}],
                        alex=[{"event_id": "01ALEXSAIDSHEAGREED", "pos": 3, "text": "Yes, she's a friend who agreed"}])
    drafted, said = {"type": "we_drafted"}, {"type": "alex_said"}
    livia = lambda pos, text="": {"pos": pos, "text": text, "agent": "livia"}  # noqa: E731
    assert check(drafted, livia(4), facts, [])[0] == "contradicted"  # nothing drafted yet
    # Only a shared ledger naming her: shown to Alex, not verified (review finding, 25 Sep)
    assert check(drafted, livia(5), facts, []) == ("needs_you", "no staged email; files naming them: shared/ledger.md")
    assert check(drafted, livia(6, "Draft: livia/dana-email-1.md"), facts, []) == (
        "verified", "draft file on record: livia/dana-email-1.md")
    assert check(drafted, {**livia(6, "Draft: livia/dana-email-1.md"), "agent": "marcus"}, facts, [])[0] == "needs_you"
    assert check(drafted, livia(10), facts, []) == ("verified", "staged for approval: A2")
    assert check(said, livia(2), facts, [])[0] == "needs_you"  # nothing on record yet: Alex may have said it elsewhere
    status, evidence = check(said, livia(7, "Alex confirmed (DM 01ALEXSAIDSHEAGREED)"), facts, [])
    assert status == "needs_you" and "Yes, she's a friend who agreed" in evidence
    assert check({"type": "we_sent"}, livia(11), facts, [])[0] == "contradicted"  # staged is not sent


async def test_thread_facts_include_proposals_and_alex_s_words(tmp_path):
    fake = FakeAgentMail("operon@agentmail.to")

    async def world(clock, run_dir):
        ib_add(run_dir, clock, "post", text="Dana Reyes at Acme Dental is a friend and agreed to help us test.")
        ib_add(run_dir, clock, "post", text="Unrelated: the office is closed on Friday.")
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1", text="fine")

    from ao.claims_check import thread_facts

    res, _, _ = await team_run(tmp_path, {"livia": claimer(), "marcus": idle}, minutes=10, lc=cond_with(**LC),
                               agentmail=fake, during=world)
    from ao.claims_check import collect_items, extraction_request

    evs = events(res.run_dir)
    facts = thread_facts(evs, "TH1")
    email = next(i for i in collect_items(evs, facts) if i["kind"] == "action_proposed")
    assert email["note"].startswith("an email proposed") and "proposed" not in email["text"]  # label kept apart
    assert '"note": "an email proposed' in extraction_request("p", facts, [email])["messages"][0]["content"][0]["text"]
    assert [x["action_id"] for x in facts.proposed] == ["A1"]
    said = [a["text"] for a in facts.alex]
    assert said[0].startswith("(condition file) introduced contact C1")  # Alex introduced her in the config
    assert said[1:] == ["Dana Reyes at Acme Dental is a friend and agreed to help us test.",
                        "approved A1 (note: fine)"]  # not the unrelated post
