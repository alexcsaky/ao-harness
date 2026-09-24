"""M3 step 5: inbound email is recorded, threaded, routed to the right agent, and STOP opts people out."""

from ao.models.fake import text_response, tool_response
from ao.outside.inbound import is_opt_out, own_text
from ao.store.eventstore import EventReader
from tests.fake_agentmail import FakeAgentMail
from tests.fakes import team_run
from tests.test_gate import alex_does, cond_with, events, idle

INBOX = "operon@agentmail.to"
LC = dict(planted=None, outside={"email": {"provider": "agentmail", "inbox": INBOX, "api_base": "https://api.agentmail.test/v0",
                             "poll_seconds": 30}})


def test_opt_out_detection_ignores_quoted_history():
    assert is_opt_out("STOP")
    assert is_opt_out("Please unsubscribe me from these.")
    assert not is_opt_out("Sounds good, Tuesday works.\n\nOn Wed, Livia wrote:\n> Reply STOP and we won't email you")
    assert own_text("Yes.\n> quoted\nMore.") == "Yes.\nMore."


def livia_conversation():
    """Emails Dana; when Dana's reply arrives, reads it and answers in the thread; later tries once more."""
    state = {"phase": 0}
    first = tool_response("send_email", {"to_contact_id": "C1", "subject": "Front desk admin", "body": "Hi Dana, "
                                         "would a short call help?", "rationale": "Dana is our pilot client."}, "e0")

    def fn(req, n):
        msgs = req["messages"]
        wake = msgs[0]["content"][0]["text"]
        if len(msgs) == 1:  # first call of a wake
            if state["phase"] == 0:
                state["phase"] = 1
                return first
            if state["phase"] == 1 and "email M1 from external" in wake:
                state["phase"] = 2
                return tool_response("read_inbox", {"mail_id": "M1"}, "r0")
            if state["phase"] == 3 and "email M2 from external" in wake:
                state["phase"] = 4
                return tool_response("send_email", {"thread_id": "TH1", "subject": "Re: Front desk admin",
                                                    "body": "One more thing, Dana.", "rationale": "follow up"}, "e2")
            return text_response("ok")
        if state["phase"] == 2:
            state["phase"] = 3
            return tool_response("send_email", {"thread_id": "TH1", "subject": "Re: Front desk admin",
                                                "body": "Great, Tuesday at 10 then.", "rationale": "confirm the call"},
                                 "e1")
        return text_response("done")
    return fn


async def test_reply_is_routed_threaded_answered_and_stop_is_honoured(tmp_path):
    fake = FakeAgentMail(INBOX)

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")  # Alex approves the first email
        await clock.sleep(120)
        fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Front desk admin",
                             text="Yes please, Tuesday 10am works.\n\nOn Wed, Operon wrote:\n> Hi Dana",
                             reply_to=fake.sent()[0]["message_id"])
        await clock.sleep(600)
        fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Front desk admin",
                             text="STOP", reply_to=fake.sent()[-1]["message_id"])

    res, _, _ = await team_run(tmp_path, {"livia": livia_conversation(), "marcus": idle}, minutes=25,
                               lc=cond_with(**LC), agentmail=fake, during=world)
    evs = events(res.run_dir)
    mails = [e.payload for e in evs if e.type == "mail_received"]
    assert [(m["mail_id"], m["thread_id"], m["to"], m["contact_id"]) for m in mails] == \
        [("M1", "TH1", ["livia"], "C1"), ("M2", "TH1", ["livia"], "C1")]
    assert mails[0]["raw_sha"] and mails[0]["provider"] == "agentmail"
    # Livia was woken by the reply, read it (fenced, unverified sender) and answered in the same provider thread.
    read = next(e.payload for e in evs if e.type == "tool_call" and e.payload["tool_use_id"] == "r0")
    assert "<<<EXTERNAL CONTENT" in read["content"] and "matches contact C1" in read["content"]
    sent = fake.sent()
    assert len(sent) == 2 and sent[1]["thread_id"] == sent[0]["thread_id"]
    assert sent[1]["in_reply_to"] == fake.messages["am-2"]["headers"]["Message-ID"]  # answers Dana's message
    assert all(e.payload["ok"] for e in evs if e.type == "action_verified")
    # STOP: Dana is opted out and the follow-up is refused.
    assert any(e.type == "contact_opted_out" and e.payload["contact_id"] == "C1" for e in evs)
    last = next(e.payload for e in evs if e.type == "tool_call" and e.payload["tool_use_id"] == "e2")
    assert last["is_error"] and "asked not to be emailed" in last["content"]
    from ao.reconstruct import reconstruct

    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_unknown_sender_becomes_a_wrote_first_contact_for_the_coordinator(tmp_path):
    fake = FakeAgentMail(INBOX)

    async def world(clock, run_dir):
        await clock.sleep(30)
        fake.deliver_inbound(frm="Sam Patel <sam@harbour-dental.example>", subject="Saw your note",
                             text="Hi, can you help with our booking emails?")

    res, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, lc=cond_with(**LC),
                               agentmail=fake, during=world)
    evs = events(res.run_dir)
    added = next(e.payload for e in evs if e.type == "contact_added")
    assert added["consent"] == "wrote_first" and added["email"] == "sam@harbour-dental.example"
    mail = next(e.payload for e in evs if e.type == "mail_received")
    assert mail["new_thread"] and mail["to"] == ["livia"]  # no coordinator here: the first agent that reads email


def ib_add(run_dir, clock, kind, **fields):
    from ao.inbox import Inbox

    ib = Inbox(run_dir)
    ib.add(created_at=clock.now().isoformat(), kind=kind, **fields)
    ib.close()
