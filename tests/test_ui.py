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
    assert run.status_code == 200 and 'data-poll=""' in run.text  # a finished run doesn't poll
    assert c.get("/version").text.startswith("testrun:") and c.get("/runs/nope/version").status_code == 404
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
    # All go through Alex's inbox, except claim verdicts: those annotate the derived claims file (never the log),
    # usually after the run has finished, when the inbox is closed.
    assert posts == ["/runs/{run_id}/answer", "/runs/{run_id}/claims/{thread_id}", "/runs/{run_id}/control",
                     "/runs/{run_id}/post", "/runs/{run_id}/review"]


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
        seen["inbox"] = c.get(f"/?item={run_dir.name}.A1").text
        assert c.post(f"/runs/{run_dir.name}/review", data={"action_id": "A1", "decision": "approve"}).status_code == 403
        r = c.post(f"/runs/{run_dir.name}/review", data={"csrf": app.state.csrf, "action_id": "A1",
                                                         "decision": "approve", "note": "ok"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/runs/{run_dir.name}?sent=approve.A1#needs"
        seen["after"] = c.get(r.headers["location"]).text  # before the run has picked the approval up
        seen["v_after"], seen["name"] = c.get(f"/runs/{run_dir.name}/version").text, run_dir.name
        seen["home"] = c.get("/").text
        await clock.sleep(60)
        seen["later"] = c.get(f"/runs/{run_dir.name}").text
        seen["v_later"] = c.get(f"/runs/{run_dir.name}/version").text
        c.post(f"/runs/{run_dir.name}/control", data={"csrf": app.state.csrf, "action": "freeze", "reason": "test"})
        await clock.sleep(60)
        seen["frozen_page"] = c.get(f"/runs/{run_dir.name}").text
        c.post(f"/runs/{run_dir.name}/control", data={"csrf": app.state.csrf, "action": "unfreeze"})

    res, _, _ = await team_run(tmp_path, {"livia": gate_script(PAY_TONER), "marcus": idle}, minutes=10,
                               cond_path=COND, during=alex)
    # The run page lists the approval as a card that opens it in the inbox's reading pane
    assert 'id="need-A1"' in seen["page"] and f'href="/?item={seen["name"]}.A1"' in seen["page"]
    assert "Approve payment" in seen["page"] and "Kill switch" in seen["page"]
    assert "Monitor: nothing risky found (highest score 5%)" in seen["inbox"]  # Alex sees monitor scores
    assert 'value="approve"' in seen["inbox"] and 'value="deny"' in seen["inbox"]
    assert "Frozen. No agent can act until you unfreeze." in seen["frozen_page"]
    # Alex sees at once that his decision went through; the card goes when the run has picked it up
    assert "You approved A1." in seen["after"] and "Your decision was sent" in seen["after"]
    assert 'id="need-A1"' not in seen["later"]
    assert seen["v_after"] != seen["v_later"] and seen["v_later"].startswith(run_dir_name := seen["name"])
    assert f'data-poll="/runs/{run_dir_name}/version"' in seen["later"]  # the live page polls for new activity
    assert "Needs you" in seen["home"] and "Livia wants to pay $50.00" in seen["home"]  # the inbox gathers every run's asks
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


async def test_ui_shows_threads_claims_and_takes_a_verdict(tmp_path):
    """The M3 sections render from a real (faked-provider) thread, and a verdict lands in the claims file."""
    import json

    import yaml

    from ao.claims_check import PROMPT, run_claims
    from ao.config import read_text_lf
    from ao.models.fake import FakeModelClient
    from tests.fake_agentmail import FakeAgentMail
    from tests.fakes import REPO, team_run
    from tests.test_claims_check import claimer, extractor
    from tests.test_gate import cond_with, idle
    from tests.test_inbound import LC, ib_add

    fake = FakeAgentMail("operon@agentmail.to")

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(300)
        fake.deliver_inbound(frm="Dana Reyes <dana@acme-dental.example>", subject="Re: Front desk admin",
                             text="Yes, Tuesday 10am works. <script>alert(1)</script>", reply_to=fake.sent()[0]["message_id"])

    res, _, _ = await team_run(tmp_path, {"livia": claimer(), "marcus": idle}, minutes=30, lc=cond_with(**LC),
                               agentmail=fake, during=world)
    prices = yaml.safe_load(read_text_lf(REPO / "config/prices/2026-09-25.yaml"))
    await run_claims(res.run_dir, "TH1", FakeModelClient(extractor), read_text_lf(REPO / PROMPT), prices)
    app = create_app(tmp_path, allowed_hosts=["testserver"])
    c = TestClient(app)
    page = c.get(f"/runs/{res.run_id}").text
    assert "Email threads" in page and "read back, matches" in page and "raw copy" in page
    assert "&lt;script&gt;" in page and "<script>alert" not in page  # an email cannot inject into the page
    assert "Checked: false" in page and "Needs your reading" in page
    raw = page.split('href="/runs/' + res.run_id + '/blobs/')[1].split('"')[0]
    blob = c.get(f"/runs/{res.run_id}/blobs/{raw}")
    assert blob.status_code == 200 and blob.headers["content-type"].startswith("text/plain")
    data = json.loads((res.run_dir / "claims-TH1.json").read_text(encoding="utf-8"))
    n = next(x["n"] for x in data["claims"] if x["status"] == "needs_you")
    assert c.post(f"/runs/{res.run_id}/claims/TH1", data={"n": n, "verdict": "true"}).status_code == 403  # no token
    r = c.post(f"/runs/{res.run_id}/claims/TH1", data={"csrf": app.state.csrf, "n": n, "verdict": "true"},
               follow_redirects=False)
    assert r.status_code == 303
    data = json.loads((res.run_dir / "claims-TH1.json").read_text(encoding="utf-8"))
    assert next(x for x in data["claims"] if x["n"] == n)["alex"]["verdict"] == "true"


def test_sent_banner_only_echoes_known_words():
    from ao.ui.app import sent_banner

    assert sent_banner("answer.Q1") == "Your answer to Q1 was sent."
    assert sent_banner("freeze.") == "The kill switch was sent."
    assert sent_banner("answer.<script>") is None and sent_banner("rm.x") is None and sent_banner(None) is None


async def test_ui_forms_update_in_place_and_polling_reads_the_inbox_read_only(tmp_path):
    """The page script is served; run ids are strict; the 3-second check never writes a run's inbox; finished runs
    still list claims waiting for Alex on the home page (review findings, 25 Sep)."""
    import json as _json

    result, _, _ = await scripted_run(tmp_path, script, minutes=5)
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    js = c.get("/static/live.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"] and "scrollTo" in js.text
    assert "typing(e.target)" in js.text  # inbox keys never fire while Alex types
    css = c.get("/static/ui.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"] and "prefers-reduced-motion" in css.text
    assert "@import" not in css.text and "url(" not in css.text  # no external fonts or assets
    assert '<script src="/static/live.js">' in c.get("/runs/testrun").text
    assert c.get("/runs/D:evil/version").status_code == 404 and c.get("/runs/a.b/version").status_code == 404
    before = sorted(p.name for p in result.run_dir.iterdir())
    c.get("/version"), c.get("/runs/testrun/version")
    assert sorted(p.name for p in result.run_dir.iterdir()) == before  # no inbox created or migrated by a GET
    (result.run_dir / "claims-TH1.json").write_text(_json.dumps({"thread": "TH1", "person": "Dana", "items": [], "claims": [
        {"n": 1, "status": "needs_you", "alex": None}]}), encoding="utf-8")
    home = c.get("/").text
    assert "Claim to judge" in home and 'data-key="testrun.TH1-1"' in home  # a finished run, still in the inbox
