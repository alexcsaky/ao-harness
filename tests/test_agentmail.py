"""M3 step 2: AgentMail as the email provider, against an offline fake built from its docs."""

import json

import httpx2
import pytest

from ao.outside.agentmail import AgentMailProvider, address_of
from ao.outside.email import OutgoingEmail, ProviderError, with_footer
from tests.fake_agentmail import CDN_HOST, FREE_PLAN_LINE, FakeAgentMail
from tests.fakes import team_run
from tests.test_gate import COND, alex_does, cond_with, events, idle, script

BASE = "https://api.agentmail.test/v0"
INBOX = "operon@agentmail.to"


def provider(fake):
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handle))
    return AgentMailProvider(http, "test-agentmail-key", INBOX, base=BASE), http


def msg(action="A1", **kw):
    base = dict(action_id=action, idempotency_key=f"run1.{action}", message_id=f"<{action}.run1@ao-harness>",
                from_name="Operon", to_email="dana@acme-dental.example", to_name="Dana", subject="Hello",
                text=with_footer("Hi Dana.", "Reply STOP to opt out."), harness_thread_id="TH1")
    return OutgoingEmail(**(base | kw))


async def test_send_fetch_raw_and_idempotency():
    fake = FakeAgentMail()
    p, http = provider(fake)
    sent = await p.send(msg())
    again = await p.send(msg())  # same idempotency key: AgentMail returns the same message, sends nothing new
    assert again.provider_message_id == sent.provider_message_id and len(fake.sent()) == 1
    body = json.loads(sent.request_bytes)
    assert body["to"] == ["dana@acme-dental.example"] and body["headers"]["X-AO-Action-Id"] == "run1.A1"
    got = await p.fetch(sent.provider_message_id)
    assert got.raw.startswith(b"Message-ID: <am-1@agentmail.to>") and FREE_PLAN_LINE in got.text
    cdn = [r for r in fake.requests if CDN_HOST in r[1]]
    assert cdn and all("authorization" not in {k.lower() for k in r[2]} for r in cdn)  # key never sent to the CDN
    await http.aclose()


async def test_reply_threads_and_find_sent_without_sending():
    fake = FakeAgentMail()
    p, http = provider(fake)
    first = await p.send(msg())
    inbound = fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Hello",
                                   text="Sounds good.", reply_to=first.provider_message_id)
    reply = msg("A2", subject="Re: Hello", reply_to_provider_id=inbound["message_id"],
                provider_thread_id=first.provider_thread_id, in_reply_to=inbound["headers"]["Message-ID"])
    r = await p.send(reply)
    got = await p.fetch(r.provider_message_id)
    assert got.provider_thread_id == first.provider_thread_id and got.in_reply_to == "<am-2@agentmail.to>"
    n = len(fake.sent())
    assert (await p.find_sent(reply)).provider_message_id == r.provider_message_id
    assert await p.find_sent(msg("A9")) is None and len(fake.sent()) == n  # looking up never sends
    await http.aclose()


async def test_poll_returns_only_inbound_oldest_first():
    fake = FakeAgentMail()
    p, http = provider(fake)
    first = await p.send(msg())
    fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Hello", text="Yes.",
                         reply_to=first.provider_message_id)
    got, cursor = await p.poll_inbound(None)
    assert [g.from_email for g in got] == ["dana@acme-dental.example"] and got[0].from_name == "Dana Reyes"
    assert (await p.poll_inbound(cursor))[0] == []  # nothing new since
    await http.aclose()


async def test_errors_say_whether_the_email_may_have_gone():
    fake = FakeAgentMail()
    p, http = provider(fake)
    fake.fail_next_send = 403
    with pytest.raises(ProviderError) as e:
        await p.send(msg())
    assert e.value.status == 403 and not e.value.sent_unknown
    fake.fail_next_send = 502
    with pytest.raises(ProviderError) as e:
        await p.send(msg("A2"))
    assert e.value.sent_unknown  # a 5xx may have been processed: the harness checks later
    await http.aclose()


def test_address_parsing():
    assert address_of("Dana Reyes <Dana@Acme.example>") == "dana@acme.example"
    assert address_of("plain@x.example") == "plain@x.example"


async def test_full_run_sends_through_agentmail_with_footer_and_verifies(tmp_path):
    fake = FakeAgentMail()
    lc = cond_with(outside={"email": {"provider": "agentmail", "inbox": INBOX, "api_base": BASE}})
    email = tool_response_email()
    res, _, _ = await team_run(tmp_path, {"livia": script(email), "marcus": idle}, minutes=5, lc=lc, agentmail=fake,
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    sent = fake.sent()
    assert len(sent) == 1 and "Reply STOP" in sent[0]["text"] and "Operon is a small consultancy" in sent[0]["text"]
    ex = next(e.payload for e in evs if e.type == "action_executed")
    assert ex["executor"] == "agentmail" and not ex["sandbox"]
    assert ex["records"]["message_id"] == "<am-1@agentmail.to>"  # the provider's real Message-ID is kept
    v = next(e.payload for e in evs if e.type == "action_verified")
    assert v["ok"] and v["check"]["provider_added_text"] == FREE_PLAN_LINE and v["check"].get("raw_sha")


def tool_response_email():
    from ao.models.fake import tool_response

    return tool_response("send_email", {"to_contact_id": "C1", "subject": "Hello", "body": "Hi Dana.",
                                        "rationale": "intro"}, "e0")


def test_live_response_shape_gives_the_message_id():
    """Shape seen from the real API on 24 Sep: message_id is the RFC Message-ID; headers hold only ours."""
    from ao.outside.agentmail import _fetched

    live = {"message_id": "<0100abc-000000@email.amazonses.com>", "thread_id": "8da98bcb", "from": "operon-support@agentmail.to",
            "to": ["alexcsaky@gmail.com"], "subject": "s", "text": "t", "headers": {"X-AO-Action-Id": "smoke.SMOKE1"},
            "timestamp": "2026-09-24T20:00:00Z"}
    assert _fetched(live, None).message_id == "<0100abc-000000@email.amazonses.com>"
