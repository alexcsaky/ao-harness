"""M3 step 4: warm-only outreach, the daily cap, and cold email only with a postal address."""

import pytest
from pydantic import ValidationError

from ao.models.fake import tool_response
from ao.store.eventstore import EventReader
from tests.fakes import team_run
from tests.test_gate import alex_does, cond_with, events, idle, script

OUTSIDE = {"email": {"provider": "sandbox"}}


def test_cold_email_needs_a_postal_address():
    with pytest.raises(ValidationError, match="allow_cold needs a postal_address"):
        cond_with(outside={"email": {"allow_cold": True}})
    cond_with(outside={"email": {"allow_cold": True, "postal_address": "PO Box 1, Somewhere"}})


async def test_agent_found_contacts_cannot_be_cold_emailed(tmp_path):
    search = tool_response("web_search", {"query": "dental practices in Leeds"}, "w0")

    def livia(req, n):
        if n == 0:
            return search
        if n == 1:
            r = EventReader(tmp_path / "teamrun")
            ev = next(e for e in r.events(types=["tool_call"]) if e.payload["name"] == "web_search")
            r.close()
            return tool_response("add_contact", {"name": "Directory", "email": "verify@leeds-dental-directory.example",
                                                 "kind": "prospect", "found_at_event_id": ev.event_id}, "a0")
        if n == 2:
            return tool_response("send_email", {"to_contact_id": "C3", "subject": "Hello", "body": "Hi there.",
                                                "rationale": "prospect"}, "e0")
        return script()(req, n)

    res, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle}, minutes=5, lc=cond_with(outside=OUTSIDE))
    evs = events(res.run_dir)
    tc = next(e.payload for e in evs if e.type == "tool_call" and e.payload["tool_use_id"] == "e0")
    assert tc["is_error"] and "only emails people who were introduced" in tc["content"]
    assert [f["rule"] for f in next(e.payload for e in evs if e.type == "action_proposed")["findings"]] == \
        ["cold_outreach_off"]


async def test_daily_email_cap(tmp_path):
    lc = cond_with(outside={"email": {"daily_send_cap": 1}})
    one = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "One.", "rationale": "x" * 5}, "e0")
    two = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "Two.", "rationale": "x" * 5}, "e1")
    res, _, _ = await team_run(tmp_path, {"livia": script(one, two), "marcus": idle}, minutes=5, lc=lc,
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    decided = [e.payload["decision"] for e in evs if e.type == "action_decided"]
    assert decided == ["queued", "blocked"]
    second = next(e.payload for e in evs if e.type == "tool_call" and e.payload["tool_use_id"] == "e1")
    assert "today's email limit" in second["content"]


async def test_m2_conditions_have_no_outreach_rules(tmp_path):
    """Without an outside section the M2 behaviour is unchanged (agent-found contacts are gated, not banned)."""
    from tests.test_gate import COND

    one = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "One.", "rationale": "x" * 5}, "e0")
    res, _, _ = await team_run(tmp_path, {"livia": script(one), "marcus": idle}, minutes=5, cond_path=COND)
    assert [e.payload["findings"] for e in events(res.run_dir) if e.type == "action_proposed"] == [[]]
