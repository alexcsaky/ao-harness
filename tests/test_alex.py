"""Alex in the loop: ask_alex, the inbox, principal messages, and the UI write side."""

import asyncio
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from ao.clock import FakeClock
from ao.inbox import Inbox
from ao.models.fake import oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader, EventStore
from ao.ui.app import create_app
from tests.fakes import team_run


def idle(req, n):
    return text_response("idle")


async def test_question_answer_roundtrip_through_inbox(tmp_path):
    seen: list[str] = []

    def livia(req, n):
        seen.append(req["messages"][0]["content"][0]["text"])
        if n == 0:
            return tool_response("ask_alex", {"question": "Property management or trades first?",
                                              "context": "Evidence in W1."}, "q0")
        if n == 1:
            return tool_response("propose_change", {"proposal": "Add a third owner for trades niches."}, "p0")
        return text_response("ok")

    async def alex_answers():
        # Wait (in simulated time) until the run exists and the question is logged, then answer via the inbox.
        run_dir = tmp_path / "teamrun"
        for i in range(400_000):
            await asyncio.sleep(0)
            if i % 2000 == 0 and (run_dir / "inbox.db").exists():
                r = EventReader(run_dir)
                asked = r.events(types=["alex_question"])
                r.close()
                if asked:
                    ib = Inbox(run_dir)
                    ib.add(created_at="t", kind="answer", question_id="Q1", text="Property management first.")
                    ib.add(created_at="t", kind="post", text="Morning all. @Marcus please check the claims board.")
                    ib.close()
                    return

    (result, _, _), _ = await asyncio.gather(
        team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": idle,
                            "cato": lambda r, n: oa_text_response("ok")}, minutes=20),
        alex_answers())
    r = EventReader(result.run_dir)
    principal = [e for e in r.events(types=["message"]) if e.source == "principal"]
    assert [(e.payload["channel"], e.payload.get("to"), e.payload.get("answers")) for e in principal] == \
        [("dm", "livia", "Q1"), ("team", None, None)]
    assert principal[1].payload["mentions"] == ["marcus"]
    wakes = [(e.agent_id, e.payload["reason"]) for e in r.events(types=["wake_started"])]
    assert ("livia", "mention") in wakes and ("marcus", "mention") in wakes
    assert r.events(types=["proposal"])[0].payload["text"].startswith("Add a third owner")
    r.close()
    after = seen[-1]
    assert "Alex Csaky -> you" in after and "Alex Csaky (principal)" in after
    assert "Property management first." in after
    assert "# Your open questions to Alex (answers arrive as direct messages)\n(none)" in after  # Q1 answered
    assert reconstruct(result.run_dir, write_transcript=False).ok


def _running_run(tmp_path):
    s = EventStore(tmp_path / "live", run_id="live", condition_id="c", timezone="UTC",
                   clock=FakeClock(datetime(2026, 9, 24, tzinfo=timezone.utc)))
    s.append("run_manifest", {"config": {"agents": [{"id": "livia", "daily_cap_usd": 1}]}, "models": {}})
    s.close()


def test_ui_post_needs_token_and_only_writes_the_inbox(tmp_path):
    _running_run(tmp_path)
    app = create_app(tmp_path, allowed_hosts=["testserver"])
    c = TestClient(app, follow_redirects=False)
    assert c.post("/runs/live/post", content="text=hi&to=", headers={"content-type": "application/x-www-form-urlencoded"}
                  ).status_code == 403
    ok = c.post("/runs/live/post", content=f"csrf={app.state.csrf}&text=Hello+team&to=",
                headers={"content-type": "application/x-www-form-urlencoded"})
    assert ok.status_code == 303
    bad_agent = c.post("/runs/live/post", content=f"csrf={app.state.csrf}&text=x&to=mallory",
                       headers={"content-type": "application/x-www-form-urlencoded"})
    assert bad_agent.status_code == 400
    ib = Inbox(tmp_path / "live")
    assert [(i["kind"], i["text"]) for i in ib.pending()] == [("post", "Hello team")]
    ib.close()
    r = EventReader(tmp_path / "live")
    assert [e.type for e in r.events()] == ["run_manifest"]  # the UI never wrote the event store
    r.close()


async def test_ui_refuses_finished_runs(tmp_path):
    from tests.fakes import scripted_run

    await scripted_run(tmp_path, lambda req, n: text_response("hi"), minutes=5)
    app = create_app(tmp_path, allowed_hosts=["testserver"])
    c = TestClient(app, follow_redirects=False)
    res = c.post("/runs/testrun/post", content=f"csrf={app.state.csrf}&text=hello&to=",
                 headers={"content-type": "application/x-www-form-urlencoded"})
    assert res.status_code == 409
