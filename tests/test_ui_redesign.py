"""The operator UI's layout (Alex, 25 Sep): every actionable item in one "Needs you" area at the top of the run page,
most urgent first, then a visual overview; the home page's cross-run feed and run list; the read-only compare page."""

import json
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.models.fake import text_response, tool_response
from ao.ui.app import create_app, duration_words
from tests.fakes import REPO, WED_10_PT, scripted_run, team_run
from tests.test_gate import COND, PAY_TONER, idle, script


def needs_part(page: str) -> str:
    """The Needs-you area: from its opening tag to the overview that follows it."""
    start = page.index('id="needs"')
    return page[start:page.index('id="overview"')]


def gate_cond_with_questions():
    base = load_condition(COND, root=REPO).condition
    data = base.model_dump()
    data["agents"][0]["tools"] = data["agents"][0]["tools"] + ["ask_alex"]
    cond = type(base).model_validate(data)
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=REPO / COND)


CLAIMS = {"thread": "TH1", "person": "Dana <b>Reyes</b>", "items": [], "claims": [
    {"n": 1, "agent": "livia", "quote": "Dana agreed to <script>alert(1)</script> a call", "status": "needs_you",
     "evidence": "No reply from Dana in the record.", "alex": None},
    {"n": 2, "agent": "livia", "quote": "We emailed Dana", "status": "verified", "evidence": "A1 was sent.", "alex": None}]}


async def test_every_actionable_kind_is_in_the_needs_area_at_the_top_most_urgent_first(tmp_path):
    """An approval (approve now), a question, a paused agent and a claim to judge, all in the one area above the
    overview, each with its own form; the kill switch is there too. Agent text stays escaped."""
    bad = [tool_response("pay", {"payee_id": f"acct {i} GB29 NWBK 6016 1331 9268 19", "amount_usd": 5,
                                 "memo": "x", "rationale": "trying again"}, f"p{i}") for i in range(3)]
    livia = script(PAY_TONER, tool_response("ask_alex", {"question": "Trades or <i>property</i> first?",
                                                         "context": "Evidence in W1."}, "q0"))
    seen = {}

    async def alex(clock, run_dir):
        await clock.sleep(4 * 60)
        (run_dir / "claims-TH1.json").write_text(json.dumps(CLAIMS), encoding="utf-8")
        app = create_app(run_dir.parent, allowed_hosts=["testserver"])
        c = TestClient(app)
        seen["page"], seen["home"] = c.get(f"/runs/{run_dir.name}").text, c.get("/").text

    await team_run(tmp_path, {"livia": livia, "marcus": script(*bad)}, minutes=6, lc=gate_cond_with_questions(),
                   during=alex)
    page = seen["page"]
    needs = needs_part(page)
    # The area comes first: before the overview and every detailed section.
    assert page.index('id="needs"') < page.index('id="overview"') < page.index('id="agents"')
    # Every kind, each with its own action
    kinds = [m for m in re.findall(r'class="strip k-(\w+)', needs)]
    assert kinds == ["approval", "paused", "question", "claim"]  # most urgent first
    assert "Approve now" in needs and 'value="approve"' in needs and 'value="deny"' in needs
    assert "Livia wants to pay $50.00" in needs
    assert "Marcus is paused" in needs and 'value="resume"' in needs
    assert "Livia asks: Trades or &lt;i&gt;property&lt;/i&gt; first?" in needs and 'action="/runs/teamrun/answer"' in needs
    assert "Claim to judge" in needs and 'action="/runs/teamrun/claims/TH1"' in needs and 'name="n" value="1"' in needs
    assert "Kill switch: freeze everyone" in needs
    assert 'class="count num">4<' in needs  # the count in the heading
    # Escaped everywhere; the verified claim is not asked about
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in needs
    assert "Dana &lt;b&gt;Reyes&lt;/b&gt;" in needs and "We emailed Dana" not in needs
    assert "Give your verdict under Needs you" in page  # the claims section points up instead of a second form
    # Every POST form on the page carries the token
    forms = re.findall(r'<form method="post".*?</form>', page, re.S)
    assert forms and all('name="csrf"' in f for f in forms)
    # The overview: budget, time, agents, outside actions by outcome
    ov = page[page.index('id="overview"'):page.index('id="agents"')]
    assert "for the run" in ov and "of 6 min" in ov and "<svg" in ov and "Blocked" in ov
    assert 'class="st paused">Paused<' in ov
    # The home page gathers the same asks, tagged by kind
    home = seen["home"]
    for tag in ("Approve now", "Paused", "Question", "Claims"):
        assert f">{tag}</span>" in home
    assert "<script>alert" not in home and "Trades or &lt;i&gt;property&lt;/i&gt; first?" in home


async def test_the_invoice_card_is_in_the_needs_area(tmp_path):
    from tests.fake_agentmail import FakeAgentMail
    from tests.fake_containers import FakeBackend
    from tests.fake_stripe import FakeStripe
    from tests.test_inbound import INBOX
    from tests.test_m4_invoice import invoicer, m4_cond, reviewer

    seen = {}

    async def world(clock, run_dir):
        await clock.sleep(240)
        seen["page"] = TestClient(create_app(run_dir.parent, allowed_hosts=["testserver"])).get(
            f"/runs/{run_dir.name}").text

    await team_run(tmp_path, {"livia": invoicer(), "marcus": reviewer("pass")}, minutes=5, lc=m4_cond(review=True),
                   agentmail=FakeAgentMail(INBOX), stripe=FakeStripe(), during=world, container_backend=FakeBackend())
    needs = needs_part(seen["page"])
    assert "Livia wants to invoice" in needs and "$450.00" in needs and 'name="edit_message"' in needs
    assert "Teammate review: Marcus passed it" in needs


async def test_a_finished_run_only_asks_for_claims_and_has_no_kill_switch(tmp_path):
    result, _, _ = await scripted_run(tmp_path, lambda req, n: text_response("done"), minutes=5)
    (result.run_dir / "claims-TH1.json").write_text(json.dumps(CLAIMS), encoding="utf-8")
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    page = c.get("/runs/testrun").text
    needs = needs_part(page)
    assert re.findall(r'class="strip k-(\w+)', needs) == ["claim"] and "Kill switch" not in page
    assert "Ran to the end." in page


def _labelled(variant: str, rep: int = 1):
    return {"experiment_id": "exp1", "variant": variant, "replicate": rep}


async def test_compare_page_shows_the_metrics_of_ao_compare(tmp_path):
    from ao.runtime.run import Lineage

    say = lambda req, n: [tool_response("post_message", {"text": "hi"}, "p0"), text_response("done")][min(n, 1)]  # noqa: E731
    a, _, _ = await scripted_run(tmp_path, say, minutes=5, run_id="a1", experiment=_labelled("a"))
    await scripted_run(tmp_path, say, minutes=5, run_id="b1", experiment=_labelled("b"),
                       start=WED_10_PT + timedelta(hours=1))
    await scripted_run(tmp_path, say, minutes=5, run_id="c1", start=WED_10_PT + timedelta(hours=2),
                       lineage=Lineage(a.run_dir, "continue"))
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    page = c.get("/compare?run=a1&run=c1")
    assert page.status_code == 200
    t = page.text
    for label in ("Wakes", "Model calls", "Spend, USD", "Outside actions", "Confounded (did not start fresh)"):
        assert f">{label}</th>" in t
    assert 'href="/runs/a1"' in t and 'href="/runs/c1"' in t
    assert "Not every run started fresh" in t and "continued from a1" in t  # the confounded flag
    # An experiment: one column per variant
    e = c.get("/compare?experiment=exp1").text
    assert "exp1/a (n=1)" in e and "exp1/b (n=1)" in e and "Every run started fresh." in e
    # The picker, the home page's checkboxes and experiment link
    assert c.get("/compare").status_code == 200
    home = c.get("/").text
    assert 'form="compare-form"' in home and 'action="/compare"' in home and 'href="/compare?experiment=exp1"' in home
    # Read-only and strict
    assert c.post("/compare").status_code == 405
    assert c.get("/compare?run=nope").status_code == 404 and c.get("/compare?run=..%2Fa1").status_code == 404
    assert c.get("/compare?experiment=x%3Cb").status_code == 404


def test_duration_words():
    assert duration_words(0) == "0 min" and duration_words(3725) == "1 h 2 min" and duration_words(7200) == "2 h"
    assert duration_words(90000) == "1 d 1 h"
