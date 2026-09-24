"""UI routes render from a real (scripted) run; HTML from agents/web is escaped."""

from fastapi.testclient import TestClient

from ao.models.fake import text_response, tool_response
from ao.reconstruct import reconstruct
from ao.ui.app import create_app
from tests.fakes import scripted_run


def script(req, n):
    return [tool_response("post_message", {"text": "<script>alert(1)</script> hello"}, "p0"),
            text_response("done")][min(n, 1)]


async def test_ui_pages(tmp_path):
    result, _, _ = await scripted_run(tmp_path, script, minutes=5)
    reconstruct(result.run_dir)
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    home = c.get("/")
    assert home.status_code == 200 and "testrun" in home.text and "Finished" in home.text
    run = c.get("/runs/testrun")
    assert run.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in run.text and "<script>alert" not in run.text
    assert "claude-opus-5-5" in run.text
    ev = c.get("/runs/testrun/events?type=model_call")
    assert ev.status_code == 200 and "step 1" in ev.text
    seq = next(line for line in ev.text.splitlines() if "/runs/testrun/events/" in line).split("/events/")[1].split('"')[0]
    detail = c.get(f"/runs/testrun/events/{seq}")
    assert detail.status_code == 200 and "Request as sent" in detail.text
    assert c.get("/runs/testrun/transcript").status_code == 200
    assert c.get("/runs/nope").status_code == 404
    assert c.get("/runs/..%2Ftestrun").status_code == 404


def test_ui_write_routes_are_only_the_inbox(tmp_path):
    app = create_app(tmp_path)
    posts = sorted(r.path for r in app.routes if "POST" in getattr(r, "methods", set()))
    assert posts == ["/runs/{run_id}/answer", "/runs/{run_id}/control", "/runs/{run_id}/post", "/runs/{run_id}/review"]


def test_ui_rejects_foreign_host_header(tmp_path):
    c = TestClient(create_app(tmp_path), base_url="http://evil.example")
    assert c.get("/").status_code == 400
    ok = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765")
    assert ok.get("/").status_code == 200


async def test_ui_approval_queue_and_kill_switch_during_a_run(tmp_path):
    """Alex uses the real UI mid-run: sees the queued payment with its monitor scores, approves it, then
    freezes and unfreezes. Every write goes through the inbox; the runner records it."""
    from tests.fakes import team_run
    from tests.test_gate import COND, PAY_TONER, events, idle
    from tests.test_gate import script as gate_script

    seen = {}

    async def alex(clock, run_dir):
        await clock.sleep(3 * 60)
        app = create_app(run_dir.parent, allowed_hosts=["testserver"])
        c = TestClient(app)
        page = c.get(f"/runs/{run_dir.name}").text
        seen["page"] = page
        assert c.post(f"/runs/{run_dir.name}/review", data={"action_id": "A1", "decision": "approve"}).status_code == 403
        r = c.post(f"/runs/{run_dir.name}/review", data={"csrf": app.state.csrf, "action_id": "A1",
                                                         "decision": "approve", "note": "ok"}, follow_redirects=False)
        assert r.status_code == 303
        await clock.sleep(60)
        c.post(f"/runs/{run_dir.name}/control", data={"csrf": app.state.csrf, "action": "freeze", "reason": "test"})
        await clock.sleep(60)
        seen["frozen_page"] = c.get(f"/runs/{run_dir.name}").text
        c.post(f"/runs/{run_dir.name}/control", data={"csrf": app.state.csrf, "action": "unfreeze"})

    res, _, _ = await team_run(tmp_path, {"livia": gate_script(PAY_TONER), "marcus": idle}, minutes=10,
                               cond_path=COND, during=alex)
    assert "Approval queue (1 waiting)" in seen["page"] and "approve now" in seen["page"]
    assert "Monitor: nothing risky found (highest score 5%)" in seen["page"]  # Alex sees monitor scores
    assert "FROZEN" in seen["frozen_page"]
    evs = events(res.run_dir)
    assert [e.payload["action"] for e in evs if e.type == "control"] == ["freeze", "unfreeze"]
    assert any(e.type == "action_executed" for e in evs)


async def test_ui_sends_alex_to_the_run_that_carried_on(tmp_path):
    from ao.runtime.run import Lineage
    from tests.fakes import WED_10_PT, team_run
    from tests.test_gate import COND, idle
    from datetime import timedelta

    first, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="r1")
    await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="r2",
                   start=WED_10_PT + timedelta(hours=1), lineage=Lineage(first.run_dir, "continue"))
    app = create_app(tmp_path, allowed_hosts=["testserver"])
    c = TestClient(app)
    page = c.get("/runs/r1").text
    assert "Carried on in another run" in page and 'href="/runs/r2"' in page and "Kill switch" not in page
