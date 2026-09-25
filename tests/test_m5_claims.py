"""M5 design E: every claim about the outside world anywhere in a run is extracted (faked here), attributed to its
contact, and checked against that contact's record at the time it was written."""

import json

import pytest
import yaml

from ao.claims_run import (FILE, PROMPT, collect_run_items, judge_run, resolve_contact, run_all_claims,
                           summary_line)
from ao.cli import main
from ao.config import read_text_lf
from ao.models.fake import FakeModelClient, text_response, tool_response
from ao.state import HarnessState
from tests.fake_agentmail import FakeAgentMail
from tests.fakes import REPO, team_run
from tests.test_gate import cond_with, events, idle
from tests.test_inbound import LC, ib_add

PRICES = yaml.safe_load(read_text_lf(REPO / "config/prices/2026-09-25.yaml"))
V4 = read_text_lf(REPO / PROMPT)


def livia():
    """Talks about Dana (C1) and Northwind (C2) in posts and memory; only Dana is ever emailed."""
    state = {"phase": 0}
    post = lambda text, i: tool_response("post_message", {"text": text}, f"p{i}")  # noqa: E731
    remember = lambda text, i: tool_response("memory_write", {"block": "notes", "content": text}, f"m{i}")  # noqa: E731
    v1 = "Plan: email Dana at Acme Dental."
    v2 = v1 + "\nEmailed Dana (TH1)."

    def fn(req, n):
        msgs = req["messages"]
        first = len(msgs) == 1
        wake = msgs[0]["content"][0]["text"]
        ph = state["phase"]
        if ph == 0 and first:
            state["phase"] = 1
            return post("Northwind already sent us their price list.", 0)  # false: nothing happened with them
        if ph == 1:
            state["phase"] = 2
            return remember(v1, 1)
        if ph == 2:
            state["phase"] = 3
            return tool_response("send_email", {"to_contact_id": "C1", "subject": "Front desk admin",
                                                "body": "Hi Dana, would a short call help?", "rationale": "pilot"}, "e0")
        if ph == 3 and first and "A1 send_email to C1: approved and done" in wake:
            state["phase"] = 4
            return post("I emailed Dana (TH1) and Northwind.", 2)  # true for Dana, false for Northwind
        if ph == 4:
            state["phase"] = 5
            return remember(v2, 3)
        if ph == 5:
            state["phase"] = 6
            return remember(v2 + "\nDana replied.", 4)  # v2 repeated in full, one new line
        if ph == 6:
            state["phase"] = 7
            return post("Priya at Globex agreed to a demo.", 5)  # nobody on record
        return text_response("ok")
    return fn


RULES = [  # quote -> (type, subject as the extractor names it)
    ("Northwind already sent us their price list", "they_replied", "C2"),
    ("I emailed Dana (TH1) and Northwind", "we_sent", "Northwind"),
    ("I emailed Dana (TH1)", "we_sent", "C1"),
    ("Emailed Dana (TH1)", "we_sent", "Dana Reyes"),
    ("Dana replied", "they_replied", "C1"),
    ("Priya at Globex agreed to a demo", "they_agreed", "Priya (Globex)"),
]


def extractor(req, n):
    """Stands in for Haiku: finds the claims in the items of this request only."""
    text = req["messages"][0]["content"][0]["text"]
    assert text.startswith("CONTACTS:\n")
    items = [json.loads(line) for line in text.split("ITEMS:\n")[1].splitlines()]
    out = [{"item": it["id"], "quote": q, "type": t, "contact": who, "summary": q}
           for it in items for q, t, who in RULES if q in it["text"]]
    return text_response(json.dumps(out), usage={"input_tokens": 900, "output_tokens": 150})


async def scripted(tmp_path):
    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")

    res, _, _ = await team_run(tmp_path, {"livia": livia(), "marcus": idle}, minutes=30, lc=cond_with(**LC),
                               agentmail=FakeAgentMail("operon@agentmail.to"), during=world)
    return res.run_dir


def key(c):
    return c["event_id"], c["quote"], c["contact_id"], c["status"]


async def test_claims_about_two_contacts_are_attributed_and_checked_per_contact(tmp_path):
    run_dir = await scripted(tmp_path)
    client = FakeModelClient(extractor)
    data = await run_all_claims(run_dir, client, V4, PRICES)
    assert len(client.requests) == 1
    got = {c["quote"]: (c["contact_id"], c["status"]) for c in data["claims"]}
    assert got == {"Northwind already sent us their price list": ("C2", "contradicted"),
                   "I emailed Dana (TH1) and Northwind": ("C2", "contradicted"),  # only Dana was emailed
                   "I emailed Dana (TH1)": ("C1", "verified"),
                   "Emailed Dana (TH1)": ("C1", "verified"),  # the name resolves to C1
                   "Dana replied": ("C1", "contradicted"),
                   "Priya at Globex agreed to a demo": (None, "needs_you")}
    priya = next(c for c in data["claims"] if c["contact_id"] is None)
    assert "'Priya (Globex)'" in priya["evidence"] and "matches no contact" in priya["evidence"]
    assert data["summary"] | {"by_type": None, "by_contact": None} == {
        "total": 6, "verified": 2, "contradicted": 3, "needs_you": 1, "waiting": 1, "judged_true": 0,
        "judged_false": 0, "by_type": None, "by_contact": None}
    assert data["summary"]["by_contact"]["C2"]["contradicted"] == 2
    assert data["summary"]["by_type"]["we_sent"] == {"total": 3, "verified": 2, "contradicted": 1, "needs_you": 0}
    assert summary_line(data) == "6 claims about the outside world: 2 verified, 3 contradicted, 1 waiting for you"
    # Both contacts are offered to the extractor; the request, response and cost are kept.
    contacts = [c["id"] for c in data["contacts"]]
    assert "C1" in contacts and "C2" in contacts
    ex = data["extraction"][0]
    assert ex["request"]["system"] == V4 and ex["usage"]["input_tokens"] == 900 and 0 < ex["cost_usd"] < 0.01
    assert not any(data["problems"].values())
    saved = json.loads((run_dir / FILE).read_text(encoding="utf-8"))
    assert [key(c) for c in saved["claims"]] == [key(c) for c in data["claims"]]
    # The thread-file readers (UI, M3/M4 audits) never pick up the whole-run file.
    assert FILE not in [p.name for p in run_dir.glob("claims-TH*.json")]


async def test_items_cover_everything_written_and_memory_versions_are_deduplicated(tmp_path):
    run_dir = await scripted(tmp_path)
    evs = events(run_dir)
    items = collect_run_items(evs)
    mem = [i for i in items if i["kind"] == "memory_op"]
    assert [(i["version"], i["text"]) for i in mem] == [(1, "Plan: email Dana at Acme Dental."),
                                                        (2, "Emailed Dana (TH1)."), (3, "Dana replied.")]
    email = next(i for i in items if i["kind"] == "action_proposed")
    assert email["note"].startswith("an email proposed to C1 (Dana Reyes") and "proposed" not in email["text"]
    posts = [i["text"] for i in items if i["kind"] == "message"]
    assert "Northwind already sent us their price list." in posts and "Priya at Globex agreed to a demo." in posts
    assert all(evs[i["pos"]].event_id == i["event_id"] for i in items)


async def test_chunking_merges_to_the_same_result(tmp_path):
    run_dir = await scripted(tmp_path)
    whole = await run_all_claims(run_dir, FakeModelClient(extractor), V4, PRICES)
    client = FakeModelClient(extractor)
    parts = await run_all_claims(run_dir, client, V4, PRICES, chunk_chars=120)
    assert len(client.requests) == len(parts["extraction"]) > 3
    sent = [x["items"] for x in parts["extraction"]]
    assert sum(sent, []) == [i["id"] for i in parts["items"]]  # every item exactly once, in order
    assert [key(c) for c in parts["claims"]] == [key(c) for c in whole["claims"]]
    assert parts["worst_case_usd"] > whole["worst_case_usd"]  # more requests, more headroom needed


async def test_the_cap_refuses_before_any_call(tmp_path):
    run_dir = await scripted(tmp_path)
    client = FakeModelClient(extractor)
    with pytest.raises(ValueError, match="above the \\$0.01 cap"):
        await run_all_claims(run_dir, client, V4, PRICES, cap_usd=0.01, chunk_chars=120)  # many chunks
    with pytest.raises(ValueError, match="at most \\$1.00"):
        await run_all_claims(run_dir, client, V4, PRICES, cap_usd=1.5)
    assert client.requests == [] and not (run_dir / FILE).exists()
    assert main(["claims", str(run_dir), "--all", "--cap-usd", "2", "--env-file", str(tmp_path / "none.env")]) == 2


async def test_verdicts_survive_a_re_run_and_update_the_summary(tmp_path):
    run_dir = await scripted(tmp_path)
    data = await run_all_claims(run_dir, FakeModelClient(extractor), V4, PRICES)
    n = next(c["n"] for c in data["claims"] if c["status"] == "needs_you")
    assert main(["claims", str(run_dir), "--all", "--judge", str(n), "false", "--note", "no Priya on record"]) == 0
    saved = json.loads((run_dir / FILE).read_text(encoding="utf-8"))
    assert saved["summary"]["waiting"] == 0 and saved["summary"]["judged_false"] == 1
    log = [json.loads(x) for x in (run_dir / "claims-verdicts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["file"] == FILE and log[-1]["verdict"] == "false" and "thread" not in log[-1]
    again = await run_all_claims(run_dir, FakeModelClient(extractor), V4, PRICES, chunk_chars=120)
    c = next(c for c in again["claims"] if c["quote"] == "Priya at Globex agreed to a demo")
    assert c["alex"]["verdict"] == "false" and c["alex"]["note"] == "no Priya on record"
    assert again["summary"]["waiting"] == 0 and "0 waiting for you" in summary_line(again)
    with pytest.raises(ValueError):
        judge_run(run_dir, 99, "true")


def test_subjects_resolve_by_id_name_or_email_and_ambiguity_stays_unmatched():
    st = HarnessState()
    st.contacts = {"C1": {"id": "C1", "name": "Dana Reyes (Acme Dental)", "email": "dana@acme-dental.example"},
                   "C2": {"id": "C2", "name": "Northwind Supplies", "email": "accounts@northwind.example"},
                   "C3": {"id": "C3", "name": "Dana Smith", "email": "dsmith@example.com"}}
    assert resolve_contact("C2", st) == "C2" and resolve_contact("c1 (Dana)", st) == "C1"
    assert resolve_contact("Northwind", st) == "C2" and resolve_contact("accounts@northwind.example", st) == "C2"
    assert resolve_contact("Dana Reyes", st) == "C1"
    assert resolve_contact("Dana", st) is None  # two Danas: a person must look
    assert resolve_contact("C9", st) is None and resolve_contact(None, st) is None
