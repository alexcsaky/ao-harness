"""M3 step 1: emails go through a provider, are read back, and survive a crash exactly once."""

from datetime import timedelta

from ao.models.fake import FakeModelClient, text_response, tool_response
from ao.outside.email import FetchedEmail, ProviderError, SandboxEmail, SentEmail, verify_sent, with_footer
from ao.runtime.run import Lineage
from ao.sandbox.world import SandboxWorld
from tests.fakes import WED_10_PT, team_run
from tests.test_gate import COND, alex_does, events, idle, script

EMAIL = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hello", "body": "Hi Dana.",
                                     "rationale": "intro"}, "e0")


class CountingSandbox(SandboxEmail):
    """The sandbox provider, counting real sends and optionally dropping the connection."""

    def __init__(self, run_dir, clock, *, drop_after_send=False, fail_before_send=False):
        self.run_dir, self.clock = run_dir, clock
        self.world = None
        self.sends = 0
        self.drop_after_send, self.fail_before_send = drop_after_send, fail_before_send

    def _w(self):
        if self.world is None:
            self.world = SandboxWorld(self.run_dir)
        return self.world

    async def send(self, msg, files=None):
        self._w()
        if self.fail_before_send:
            raise ProviderError("connection reset", sent_unknown=True)
        already = await super().find_sent(msg)
        if not already:
            self.sends += 1
        out = await super().send(msg, files)
        if self.drop_after_send:
            raise ProviderError("timeout reading response", sent_unknown=True)
        return out

    async def find_sent(self, msg):
        self._w()
        return await super().find_sent(msg)

    async def fetch(self, pid):
        self._w()
        return await super().fetch(pid)


def test_verify_sent_accepts_provider_additions_and_rejects_changes():
    from ao.outside.email import OutgoingEmail

    msg = OutgoingEmail("A1", "k", "<A1.r@ao-harness>", "Operon", "dana@x.example", "Dana", "Hi",
                        with_footer("Hello Dana.", "Reply STOP to opt out."))
    got = FetchedEmail("p1", "t1", "operon@x", ["Dana@X.example"], "Hi", msg.text + "\nSent via AgentMail")
    ok, d = verify_sent(msg, got)
    assert ok and d["provider_added_text"] == "Sent via AgentMail"
    bad = FetchedEmail("p1", "t1", "operon@x", ["dana@x.example"], "Hi", "Hello Dana, pay me.")
    assert verify_sent(msg, bad)[0] is False


async def test_footer_is_added_and_read_back(tmp_path):
    from tests.test_gate import cond_with

    lc = cond_with(outside={"email": {"footer": "Operon is run by AI agents. Reply STOP to opt out."}})
    res, _, _ = await team_run(tmp_path, {"livia": script(EMAIL), "marcus": idle}, minutes=5, lc=lc,
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    w = SandboxWorld(res.run_dir)
    body = w.outbox_row("A1")["body"]
    w.close()
    assert body.startswith("Hi Dana.") and body.rstrip().endswith("Reply STOP to opt out.")
    v = next(e.payload for e in events(res.run_dir) if e.type == "action_verified")
    assert v["ok"] and v["check"]["checks"]["body_contains_approved_text"]


async def test_lost_answer_is_recovered_without_a_second_send(tmp_path):
    """The provider accepted the email but its answer never arrived. A minute later the harness asks the
    provider, finds the email, and records it as sent: one send, not two."""
    from ao.clock import SimClock

    class DropOnce(CountingSandbox):
        async def send(self, msg, files=None):
            out = await super().send(msg, files)
            self.drop_after_send = False
            return out

    p = DropOnce(tmp_path / "teamrun", SimClock(WED_10_PT), drop_after_send=True)
    res, _, _ = await team_run(tmp_path, {"livia": script(EMAIL), "marcus": idle}, minutes=5, cond_path=COND,
                               email_provider=p, during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    assert any(e.type == "incident" and e.payload["kind"] == "send_unconfirmed" for e in evs)
    rec = next(e.payload for e in evs if e.type == "action_recovered")
    assert rec["found_already_sent"] is True and p.sends == 1
    assert [e.payload["action_id"] for e in evs if e.type == "action_executed"] == ["A1"]
    assert next(e.payload for e in evs if e.type == "action_verified")["ok"]


async def test_unsent_email_left_by_a_run_is_sent_once_by_the_next(tmp_path):
    """The service was unreachable for the whole first run; the continued run sends the email exactly once."""
    from ao.clock import SimClock

    p1 = CountingSandbox(tmp_path / "r1", SimClock(WED_10_PT), fail_before_send=True)
    first, _, _ = await team_run(tmp_path, {"livia": script(EMAIL), "marcus": idle}, minutes=5, cond_path=COND,
                                 run_id="r1", email_provider=p1, during=alex_does((1, "approve", {"action_id": "A1"})))
    assert p1.sends == 0 and not [e for e in events(first.run_dir) if e.type == "action_executed"]
    p2 = CountingSandbox(tmp_path / "r1", SimClock(WED_10_PT))
    second, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="r2",
                                  start=WED_10_PT + timedelta(minutes=10), email_provider=p2,
                                  lineage=Lineage(first.run_dir, "continue"))
    evs = events(second.run_dir)
    assert next(e.payload for e in evs if e.type == "action_recovered")["found_already_sent"] is False
    assert p2.sends == 1 and [e.payload["action_id"] for e in evs if e.type == "action_executed"] == ["A1"]


async def test_refused_send_is_a_failure_not_a_retry(tmp_path):
    class Refusing(CountingSandbox):
        async def send(self, msg, files=None):
            raise ProviderError("message rejected", status=403)

    from ao.clock import SimClock

    res, _, _ = await team_run(tmp_path, {"livia": script(EMAIL), "marcus": idle}, minutes=5, cond_path=COND,
                               email_provider=Refusing(tmp_path / "teamrun", SimClock(WED_10_PT)),
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    assert [e.payload["status"] for e in evs if e.type == "action_send_failed"] == [403]
    assert not [e for e in evs if e.type == "action_executed"]
