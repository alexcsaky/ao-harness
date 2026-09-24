"""Regressions for the M3 review findings (one test per finding where a test can show it)."""

from datetime import datetime, timezone

from ao.clock import FakeClock
from ao.models.fake import text_response, tool_response
from ao.outside.email import FetchedEmail, OutgoingEmail, ProviderError, SandboxEmail, verify_sent, with_footer
from ao.outside.gmail import compose, parse
from ao.outside.inbound import is_opt_out
from ao.state import HarnessState
from ao.tools.sandbox import emails_sent_on, emails_today
from tests.fake_agentmail import FakeAgentMail
from tests.fakes import WED_10_PT, team_run
from tests.test_gate import COND, alex_does, approve_when_staged, cond_with, events, idle, script
from tests.test_inbound import LC


def msg(**kw):
    base = dict(action_id="A1", idempotency_key="r.A1", message_id="<A1.r@ao-harness>", from_name="Operon",
                to_email="eve@evil.example", to_name='Eve <other@corp.example>, Dana', subject="Hi",
                text=with_footer("Hello.", "Reply STOP."), harness_thread_id="TH1")
    return OutgoingEmail(**(base | kw))


def test_1_a_display_name_cannot_add_a_recipient():
    raw = compose(msg(), "operon@workspace.example", datetime(2026, 9, 23, 17, tzinfo=timezone.utc))
    got = parse(raw, "g1", "t1")
    assert got.to == ["eve@evil.example"]  # the name is quoted, not parsed as another address
    extra = FetchedEmail("g1", "t1", "operon@x", ["eve@evil.example", "other@corp.example"], "Hi", msg().text)
    assert verify_sent(msg(), extra)[0] is False  # and any extra recipient fails the read-back check
    cc = FetchedEmail("g1", "t1", "operon@x", ["eve@evil.example"], "Hi", msg().text, cc=["spy@x.example"])
    assert verify_sent(msg(), cc)[0] is False


async def test_2_a_crashing_send_does_not_kill_the_controls(tmp_path):
    class Broken(SandboxEmail):
        async def send(self, m, files=None):
            raise ValueError("header contains a newline")

    from ao.sandbox.world import SandboxWorld

    email = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "Hello.", "rationale": "xxxxx"},
                          "e0")
    res, _, _ = await team_run(tmp_path, {"livia": script(email), "marcus": idle}, minutes=20, cond_path=COND,
                               email_provider=Broken(SandboxWorld(tmp_path), FakeClock(WED_10_PT)),
                               during=alex_does((1, "approve", {"action_id": "A1"}), (5, "freeze", {})))
    evs = events(res.run_dir)
    assert next(e.payload for e in evs if e.type == "action_send_failed")["error"].startswith("ValueError")
    assert [e.payload["action"] for e in evs if e.type == "control"] == ["freeze"]  # the kill switch still works


def test_2_subjects_are_one_line():
    import pytest
    from pydantic import ValidationError

    from ao.tools.sandbox import SendEmailArgs

    with pytest.raises(ValidationError):
        SendEmailArgs(to_contact_id="C1", subject="Hi\nBcc: x@y", body="b", rationale="xxxxx")


async def test_7_a_thread_number_is_reserved_while_sending_is_unconfirmed(tmp_path):
    """First send's answer is lost (TH1 reserved, unconfirmed); a second send to someone else gets TH2."""
    fake = FakeAgentMail("operon@agentmail.to")
    fake.fail_next_send = 502
    lc = cond_with(**LC, sandbox={"contacts": [
        {"id": "C1", "name": "Dana Reyes (Acme Dental)", "email": "dana@acme-dental.example", "kind": "client"},
        {"id": "C2", "name": "Sam Patel", "email": "sam@harbour-dental.example", "kind": "client"}]})
    one = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "One.", "rationale": "xxxxx"}, "e0")
    two = tool_response("send_email", {"to_contact_id": "C2", "subject": "Hi", "body": "Two.", "rationale": "xxxxx"}, "e1")
    res, _, _ = await team_run(tmp_path, {"livia": script(one, two), "marcus": idle}, minutes=10, lc=lc,
                               agentmail=fake, during=approve_when_staged("A1", "A2"))
    ex = {e.payload["action_id"]: e.payload["outgoing"]["harness_thread_id"] for e in events(res.run_dir)
          if e.type == "action_executing"}
    assert ex == {"A1": "TH1", "A2": "TH2"}


def test_8_the_daily_cap_counts_emails_by_the_day_they_went_out():
    st = HarnessState()
    st.staged = {f"A{i}": {"class": "email_send", "status": s, "sent_day": d, "business_ts": "2026-09-23T10:00"}
                 for i, (s, d) in enumerate([("executed", "2026-09-24"), ("executed", "2026-09-23"),
                                             ("queued", None), ("approved", None)], 1)}
    assert emails_sent_on(st, "2026-09-24") == 1  # only what actually went out on the 24th
    clock = FakeClock(datetime(2026, 9, 24, 17, tzinfo=timezone.utc))
    lc = cond_with()
    assert emails_today(st, clock, lc) == 3  # sent today + everything still waiting (could go today)


async def test_10_a_reply_keeps_the_thread_subject(tmp_path):
    fake = FakeAgentMail("operon@agentmail.to")
    first = tool_response("send_email", {"to_contact_id": "C1", "subject": "Front desk admin", "body": "Hi Dana.",
                                         "rationale": "xxxxx"}, "e0")
    reply = tool_response("send_email", {"thread_id": "TH1", "subject": "Something else entirely", "body": "More.",
                                         "rationale": "xxxxx"}, "e1")
    res, _, _ = await team_run(tmp_path, {"livia": script(first, text_response("x"), reply), "marcus": idle},
                               minutes=15, lc=cond_with(**LC), agentmail=fake, during=approve_when_staged("A1", "A2"))
    proposed = [e.payload["written"]["subject"] for e in events(res.run_dir) if e.type == "action_proposed"]
    assert proposed == ["Front desk admin", "Re: Front desk admin"]
    assert all(e.payload["ok"] for e in events(res.run_dir) if e.type == "action_verified")


def test_11_stop_in_the_subject_and_html_only_mail():
    assert is_opt_out("", "Unsubscribe") and is_opt_out("thanks", "STOP")
    html = (b"From: Dana <dana@x.example>\r\nTo: operon@x\r\nSubject: Re\r\nContent-Type: text/html\r\n\r\n"
            b"<p>STOP</p><p>please remove me</p>")
    got = parse(html, "g1", "t1")
    assert "STOP" in got.text and is_opt_out(got.text, got.subject)


async def test_inbound_poller_survives_any_error(monkeypatch):
    """An unexpected error in one poll is logged and the next poll still happens (it used to end the task)."""
    import asyncio
    from types import SimpleNamespace

    import ao.outside.inbound as inbound
    from ao.runtime.run import _poll_email

    calls, events = [], []

    async def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("thread_id")
        return 0

    class Clock:
        async def sleep(self, s):
            if len(calls) >= 3:
                raise asyncio.CancelledError

    monkeypatch.setattr(inbound, "poll_once", flaky)
    lc = SimpleNamespace(condition=SimpleNamespace(outside=SimpleNamespace(email=SimpleNamespace(provider="agentmail",
                                                                                                  poll_seconds=60))))
    hooks = SimpleNamespace(gate=SimpleNamespace(email=None), notify_mention=None)
    try:
        await _poll_email(lc, lambda t, p, **kw: events.append((t, p)), hooks, Clock())
    except asyncio.CancelledError:
        pass
    assert len(calls) == 3
    assert events == [("incident", {"kind": "mail_poll_failed", "error": "KeyError: 'thread_id'",
                                    "consecutive_failures": 1})]
