"""The operator UI's layout (Alex, 25 Sep: "inbox first, with the cleaner style of the briefing"): the home page is an
inbox of everything that needs Alex across runs, most urgent first, with a reading pane and one action bar; each run
page opens with a one-sentence summary generated from counts, the team, compact cards into the inbox, the story of
what happened, and folded reference sections. Also the runs list and the read-only compare page."""

import html
import json
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.models.fake import text_response, tool_response
from ao.ui.app import create_app, duration_words
from tests.fakes import REPO, WED_10_PT, scripted_run, team_run
from tests.test_gate import COND, PAY_TONER, script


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


def text_of(p: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)).split())


def item_keys(page: str) -> list[str]:
    """The inbox list, in order."""
    return re.findall(r'<a class="item[^"]*" href="[^"]*" data-key="([^"]+)"', page)


def pane(page: str, key: str) -> str:
    start = page.index(f'<article class="pane-item" id="p-{key}"')
    return page[start:page.index("</article>", start)]


def shown(page: str, key: str) -> bool:
    return "hidden" not in pane(page, key).split(">", 1)[0]


async def _busy_run(tmp_path):
    """A live run with an approval (approve now), a paused agent, a question and a claim to judge; the inbox, a
    selected item, the run page and an answer sent from the inbox, as Alex sees them 4 minutes in."""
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
        seen["home"], seen["run"] = c.get("/").text, c.get(f"/runs/{run_dir.name}").text
        seen["q1"] = c.get(f"/?item={run_dir.name}.Q1").text
        seen["bad_item"] = c.get("/?item=../x").status_code
        r = c.post(f"/runs/{run_dir.name}/answer", data={"csrf": app.state.csrf, "question_id": "Q1",
                                                         "text": "Trades.", "back": "inbox"}, follow_redirects=False)
        seen["answer_to"] = r.headers["location"]
        seen["after"] = c.get(r.headers["location"]).text

    await team_run(tmp_path, {"livia": livia, "marcus": script(*bad)}, minutes=6, lc=gate_cond_with_questions(),
                   during=alex)
    return seen


async def test_the_inbox_gathers_every_actionable_kind_most_urgent_first(tmp_path):
    seen = await _busy_run(tmp_path)
    home = seen["home"]
    # Every kind, most urgent first: needs-you-now (approval, paused agent, question), then when-you-can (claim)
    assert item_keys(home) == ["teamrun.A1", "teamrun.paused-marcus", "teamrun.Q1", "teamrun.TH1-1"]
    assert home.index("Needs you now") < home.index('data-key="teamrun.Q1"') < home.index("When you can") \
        < home.index('data-key="teamrun.TH1-1"')
    assert "Livia wants to pay $50.00 to Northwind Supplies" in home and "Approve payment" in home
    assert "Marcus is paused" in home and "Claim to judge" in home
    # With no ?item the first is shown in the reading pane; every other pane is in the page but hidden
    assert re.search(r'data-key="teamrun.A1" aria-current="true"', home)
    assert shown(home, "teamrun.A1") and not shown(home, "teamrun.Q1")
    a1 = pane(home, "teamrun.A1")
    # The approval pane: the payment, the reason, why it came here and the monitor; one primary action, and Deny
    # behind a confirm step at the far end of the bar
    t = text_of(a1)
    assert "Northwind Supplies" in t and "$50.00" in t and "Northwind invoiced us for toner last week." in t
    assert "Monitor: nothing risky found" in t
    assert a1.index('value="approve"') < a1.index('<details class="deny"') < a1.index('value="deny"')
    assert a1.count("data-primary") == 1 and 'name="back" value="inbox"' in a1
    # Each kind has its own form, and every POST form on the page carries the token
    assert 'value="resume"' in pane(home, "teamrun.paused-marcus")
    assert 'action="/runs/teamrun/answer"' in pane(home, "teamrun.Q1")
    claim = pane(home, "teamrun.TH1-1")
    assert 'action="/runs/teamrun/claims/TH1"' in claim and 'name="n" value="1"' in claim
    forms = re.findall(r'<form method="post".*?</form>', home, re.S)
    assert len(forms) >= 6 and all('name="csrf"' in f for f in forms)
    # The kill switch of the live run is in the sidebar, behind a confirm step
    assert '<details class="kill"' in home and 'value="freeze"' in home
    # Agent, web and claims text is escaped; the verified claim is not asked about
    assert "<script>alert" not in home and "&lt;script&gt;alert(1)&lt;/script&gt;" in home
    assert "Trades or &lt;i&gt;property&lt;/i&gt; first?" in home and "We emailed Dana" not in home
    # Keyboard help is on the page (it works without JavaScript too: a fold)
    assert 'id="keys"' in home and "Keyboard shortcuts" in home and "<kbd>j</kbd>" in home and "<kbd>d</kbd>" in home
    assert 'data-poll="/version"' in home  # the inbox updates by itself


async def test_selecting_an_item_and_acting_from_the_inbox(tmp_path):
    seen = await _busy_run(tmp_path)
    q1 = seen["q1"]
    # ?item= selects it, server-rendered (works without JavaScript), and opens the reading screen on a phone
    assert re.search(r'<main id="main" class="app[^"]*\breading\b', q1)
    assert shown(q1, "teamrun.Q1") and not shown(q1, "teamrun.A1") and 'data-selected="teamrun.Q1"' in q1
    assert seen["bad_item"] == 200  # an unknown or malformed item falls back to the first
    # A form sent from the inbox comes back to the inbox, which selects the next item and confirms
    assert seen["answer_to"] == "/?sent=answer.Q1&after=teamrun.Q1"
    after = seen["after"]
    assert "Your answer to Q1 was sent." in after
    assert 'data-selected="teamrun.TH1-1"' in after  # the next one Alex hasn't acted on
    assert "Your answer was sent; waiting for the run to pick it up." in pane(after, "teamrun.Q1")


async def test_the_run_page_briefing_counts_and_cards(tmp_path):
    seen = await _busy_run(tmp_path)
    page = seen["run"]
    top = page[page.index('<p class="topline">'):]
    t = html.unescape(re.sub(r"<[^>]+>", "", top[:top.index("</p>")]))
    # The sentence, from counts: time used of the duration, spend of the cap, what needs Alex, what was caught
    assert re.search(r"gate_test's team is \d+ min into a 6 min run and has spent \$\d+\.\d\d of \$8\.", t)
    assert "Four things need you; the harness blocked three outside actions and paused an agent once." in t
    assert 'class="fact f-need" href="#needs"' in page
    # Order: briefing, needs, story, then the folded reference sections
    order = [page.index(f'id="{s}"') for s in ("briefing", "needs", "story", "actions", "team", "money", "claims", "tech")]
    assert order == sorted(order)
    assert all(f'<details class="ref" id="{s}"' in page for s in ("actions", "team", "money", "claims", "tech"))
    # The team at a glance: state as shape and word
    assert '<i class="glyph g-paused" aria-hidden="true"></i>Paused' in page and "Resume Marcus" in page
    # The run's needs are compact cards that open the inbox's reading pane
    for key in ("A1", "paused-marcus", "Q1", "TH1-1"):
        assert f'href="/?item=teamrun.{key}"' in page
    # The story tells what happened: the blocked payments and the breaker
    story = page[page.index('id="story"'):page.index('id="actions"')]
    assert "Blocked" in story and "Marcus was paused automatically" in story
    assert "Give your verdict in the inbox" in page
    forms = re.findall(r'<form method="post".*?</form>', page, re.S)
    assert forms and all('name="csrf"' in f for f in forms)
    assert "<script>alert" not in page


async def test_a_finished_run_only_asks_for_claims_has_no_kill_switch_and_the_inbox_can_be_empty(tmp_path):
    result, _, _ = await scripted_run(tmp_path, lambda req, n: text_response("done"), minutes=5)
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    home = c.get("/").text
    assert "You're all caught up." in home and item_keys(home) == [] and "is-empty" in home
    (result.run_dir / "claims-TH1.json").write_text(json.dumps(CLAIMS), encoding="utf-8")
    page = c.get("/runs/testrun").text
    assert "Kill switch" not in page and "Ran to the end." in page and 'data-poll=""' in page
    assert "One claim needs your reading" in re.sub(r"<[^>]+>", "", page)
    assert 'href="/?item=testrun.TH1-1"' in page
    home = c.get("/").text
    assert item_keys(home) == ["testrun.TH1-1"] and "You're all caught up." not in home
    assert "Kill switch" not in home  # no live run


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
    # The picker; the runs list's checkboxes; the sidebar's experiment and compare links
    assert c.get("/compare").status_code == 200
    runs = c.get("/runs").text
    assert 'form="compare-form"' in runs and 'action="/compare"' in runs and 'href="/compare?experiment=exp1"' in runs
    home = c.get("/").text
    assert 'href="/compare?experiment=exp1"' in home and 'href="/compare"' in home and 'href="/runs"' in home
    # Read-only and strict
    assert c.post("/compare").status_code == 405 and c.post("/runs").status_code == 405
    assert c.get("/compare?run=nope").status_code == 404 and c.get("/compare?run=..%2Fa1").status_code == 404
    assert c.get("/compare?experiment=x%3Cb").status_code == 404


def test_duration_words():
    assert duration_words(0) == "0 min" and duration_words(3725) == "1 h 2 min" and duration_words(7200) == "2 h"
    assert duration_words(90000) == "1 d 1 h"


def test_money_words_ordering_and_picking_the_next_item():
    from ao.ui import views

    assert views.money(5.0) == "$5" and views.money(4.456) == "$4.46" and views.money(0.02) == "$0.02"
    items = [{"group": "later", "order": (5, "TH1:000001"), "run": "r", "key": "r.TH1-1", "on_way": False},
             {"group": "now", "order": (1, "2026-09-25T10:00:00+00:00"), "run": "r", "key": "r.A2", "on_way": True},
             {"group": "now", "order": (0, ""), "run": "r", "key": "r.frozen", "on_way": False},
             {"group": "now", "order": (1, "2026-09-24T10:00:00+00:00"), "run": "s", "key": "s.A1", "on_way": False}]
    ordered = views.order_items(items)
    assert [x["key"] for x in ordered] == ["r.frozen", "s.A1", "r.A2", "r.TH1-1"]  # soonest-lapsing first
    assert views.pick(ordered, None, "s.A1")["key"] == "r.TH1-1"  # skips the one already acted on
    assert views.pick(ordered, "r.A2", None)["key"] == "r.A2" and views.pick(ordered, None, None)["key"] == "r.frozen"
    assert views.pick([], None, None) is None
