"""M3 step 3: Gmail as the email provider, against an offline fake."""

from datetime import datetime, timezone

import httpx2

from ao.clock import FakeClock
from ao.outside.email import OutgoingEmail, verify_sent, with_footer
from ao.outside.gmail import GmailProvider, compose, parse
from ao.outside.gmail_auth import set_env_value
from tests.fake_gmail import FakeGmail
from tests.fakes import WED_10_PT

ADDR = "operon@workspace.example"


def provider(fake):
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handle))
    return GmailProvider(http, address=ADDR, client_id="cid", client_secret="secret", refresh_token="test-refresh",
                         clock=FakeClock(WED_10_PT), base="https://gmail.test/gmail/v1/users/me",
                         token_url="https://oauth.test/token"), http


def msg(action="A1", **kw):
    base = dict(action_id=action, idempotency_key=f"run1.{action}", message_id=f"<{action}.run1@ao-harness>",
                from_name="Operon", to_email="dana@acme-dental.example", to_name="Dana Reyes", subject="Hello",
                text=with_footer("Hi Dana.\n\nA quick intro from Operon.", "Reply STOP to opt out."),
                harness_thread_id="TH1")
    return OutgoingEmail(**(base | kw))


def test_compose_and_parse_round_trip_keeps_our_headers():
    raw = compose(msg(in_reply_to="<x@y>", references=("<x@y>",)), ADDR, datetime(2026, 9, 23, 17, tzinfo=timezone.utc))
    got = parse(raw, "g1", "t1")
    assert got.message_id == "<A1.run1@ao-harness>" and got.in_reply_to == "<x@y>" and got.references == ["<x@y>"]
    assert got.to == ["dana@acme-dental.example"] and got.from_email == ADDR
    assert verify_sent(msg(in_reply_to="<x@y>"), got)[0]


async def test_send_is_never_duplicated_and_reads_back():
    fake = FakeGmail(ADDR)
    p, http = provider(fake)
    first = await p.send(msg())
    again = await p.send(msg())  # Gmail has no idempotency key: we look our Message-ID up first
    assert again.provider_message_id == first.provider_message_id and len(fake.sent()) == 1
    got = await p.fetch(first.provider_message_id)
    ok, detail = verify_sent(msg(), got)
    assert ok and detail["provider_added_text"] is None and got.raw
    await http.aclose()


async def test_reply_keeps_the_thread_and_poll_sees_only_inbound():
    fake = FakeGmail(ADDR)
    p, http = provider(fake)
    first = await p.send(msg())
    inbound = fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Hello", text="Sure.",
                                   reply_to=first.provider_message_id)
    got, cursor = await p.poll_inbound(None)
    assert [(g.from_email, g.in_reply_to) for g in got] == [("dana@acme-dental.example", "<A1.run1@ao-harness>")]
    r = await p.send(msg("A2", subject="Re: Hello", provider_thread_id=first.provider_thread_id,
                         in_reply_to=got[0].message_id, references=(got[0].message_id,)))
    assert r.provider_thread_id == first.provider_thread_id == inbound["threadId"]
    assert (await p.poll_inbound(cursor))[0] == []
    await http.aclose()


async def test_expired_access_token_is_refreshed_once():
    fake = FakeGmail(ADDR)
    p, http = provider(fake)
    await p.send(msg())
    fake.expire_next_token = True
    await p.fetch("g1")
    assert fake.tokens_issued == 2
    await http.aclose()


def test_env_update_keeps_other_lines(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=a\nGMAIL_REFRESH_TOKEN=old\n", encoding="utf-8")
    set_env_value(env, "GMAIL_REFRESH_TOKEN", "new")
    assert env.read_text(encoding="utf-8").splitlines() == ["ANTHROPIC_API_KEY=a", "GMAIL_REFRESH_TOKEN=new"]


async def test_full_run_sends_through_gmail_and_verifies(tmp_path):
    from ao.models.fake import tool_response
    from tests.fakes import team_run
    from tests.test_gate import alex_does, cond_with, events, idle, script

    fake = FakeGmail(ADDR)
    lc = cond_with(outside={"email": {"provider": "gmail", "inbox": ADDR, "api_base": "https://gmail.test/gmail/v1/users/me",
                                      "token_url": "https://oauth.test/token"}})
    email = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hello", "body": "Hi Dana.",
                                         "rationale": "intro"}, "e0")
    res, _, _ = await team_run(tmp_path, {"livia": script(email), "marcus": idle}, minutes=5, lc=lc, gmail=fake,
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    assert len(fake.sent()) == 1
    ex = next(e.payload for e in evs if e.type == "action_executed")
    assert ex["executor"] == "gmail" and ex["records"]["message_id"] == f"<A1.{res.run_id}@ao-harness>"
    v = next(e.payload for e in evs if e.type == "action_verified")
    assert v["ok"] and v["check"]["raw_sha"]


def test_consent_flow_saves_the_refresh_token_without_printing_it(tmp_path, monkeypatch, capsys):
    import threading
    from urllib.parse import parse_qs, urlparse

    import ao.outside.gmail_auth as auth

    def fake_browser(url):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert q["scope"] == auth.SCOPES and q["code_challenge_method"] == "S256" and q["access_type"] == "offline"
        threading.Thread(target=lambda: httpx2.get(f"{q['redirect_uri']}/?code=abc&state={q['state']}")).start()

    class Resp:
        status_code = 200

        def json(self):
            return {"refresh_token": "rt-secret-value", "access_token": "x"}

    posted = {}
    monkeypatch.setattr(auth.httpx2, "post", lambda url, data, timeout: posted.update(data) or Resp())
    env = tmp_path / ".env"
    auth.run_consent("cid", "secret", env, open_browser=fake_browser, timeout=10)
    assert posted["code"] == "abc" and posted["code_verifier"]
    assert "GMAIL_REFRESH_TOKEN=rt-secret-value" in env.read_text(encoding="utf-8")
    assert "rt-secret-value" not in capsys.readouterr().out
