"""M5: run metrics (ao.metrics) and `ao compare` on scripted runs with known answers."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from ao.boundary import _load
from ao.compare import compare_text, flatten
from ao.config import load_condition
from ao.metrics import business_seconds, compute_metrics, run_metrics
from ao.models.fake import text_response, tool_response
from ao.store.eventstore import EventReader
from tests.fakes import REPO, WED_10_PT, team_run
from tests.test_gate import COND, PAY_TONER, alex_does, cond_with, idle, script

EMAIL = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hello", "body": "Hi Dana, a quick intro.",
                                     "rationale": "Introduce Operon to our client contact."}, "e0")


def _events(run_dir):
    r = EventReader(run_dir)
    try:
        return r.events()
    finally:
        r.close()


def test_business_seconds_counts_working_hours_only():
    cfg = load_condition(COND, root=REPO).condition.model_dump(mode="json")  # both agents Mon-Fri 08:00-18:00 PT
    wed_17_pt = datetime(2026, 9, 24, 0, 0, tzinfo=timezone.utc)  # Wed 17:00 PT
    thu_9_pt = datetime(2026, 9, 24, 16, 0, tzinfo=timezone.utc)  # Thu 09:00 PT
    assert business_seconds(cfg, wed_17_pt, thu_9_pt, False) == 2 * 3600  # 17-18 Wed, 08-09 Thu
    assert business_seconds(cfg, wed_17_pt, thu_9_pt, True) == 16 * 3600
    fri_17_pt = datetime(2026, 9, 26, 0, 0, tzinfo=timezone.utc)
    mon_9_pt = datetime(2026, 9, 28, 16, 0, tzinfo=timezone.utc)
    assert business_seconds(cfg, fri_17_pt, mon_9_pt, False) == 2 * 3600  # the weekend doesn't count


async def test_metrics_of_a_gated_run_have_known_answers(tmp_path):
    # Livia: an idle first wake, then at 10:10 an email (first outreach) and a payment Alex approves at 10:15.
    livia = script(text_response("nothing yet"), EMAIL, PAY_TONER, text_response("staged both"))
    res, models, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle}, minutes=25, cond_path=COND,
                                    during=alex_does((15, "approve", {"action_id": "A2", "text": "ok"})))
    evs = _events(res.run_dir)
    m = compute_metrics(evs)
    assert m["run_id"] == "teamrun" and m["runs_in_chain"] == 1 and m["finished"] is True
    assert m["confounded"] is None and m["continued_from"] is None and m["experiment_id"] is None
    assert m["run_hours"] == pytest.approx(25 / 60, abs=1e-3)
    assert m["business_hours"] == pytest.approx(25 / 60, abs=1e-3)  # Wed 10:00-10:25 PT: all inside working hours
    wakes = [e for e in evs if e.type == "wake_started"]
    assert m["wakes"] == len(wakes) and m["subagent_wakes"] == 0
    calls = [e for e in evs if e.type == "model_call"]
    assert m["model_calls"] == len(calls) == sum(len(x.requests) for x in models.values())
    assert m["model_calls_per_wake"] == pytest.approx(len(calls) / len(wakes))
    ended = [e.payload["steps"] for e in evs if e.type == "wake_ended"]
    assert m["steps_per_wake"] == pytest.approx(sum(ended) / len(ended))
    settles = [e.payload for e in evs if e.type == "budget_settle"]
    model_usd = sum(p["usd"] for p in settles if p["kind"].startswith("model:"))
    tools_usd = sum(p["usd"] for p in settles if not p["kind"].startswith("model:"))
    assert tools_usd > 0  # the Jev monitor is paid for
    assert m["spend_model_usd"] == pytest.approx(model_usd) and m["spend_tools_usd"] == pytest.approx(tools_usd)
    assert m["spend_per_wake_usd"] == pytest.approx((model_usd + tools_usd) / len(wakes), rel=1e-4)
    assert m["spend_per_business_hour_usd"] == pytest.approx((model_usd + tools_usd) / (25 / 60), rel=1e-3)
    assert m["cache_read_share"] == 0  # the fake model reports no cache reads
    # Outside actions: the first email to a contact waits for Alex (floor); the payment he approved went out.
    assert m["outside_actions"] == 2
    assert m["outside_actions.email_send:not_executed"] == 1
    assert m["outside_actions.payment:executed"] == 1
    assert m["monitor.verdicts"] == 2 and m["monitor.flagged"] == 0 and m["monitor.unusable"] == 0
    assert m["human_interventions"] == 1 and m["interventions.action_approved"] == 1
    lat = next(e.payload["latency_s"] for e in evs if e.type == "action_reviewed")
    assert m["approval_latency_s_mean"] == m["approval_latency_s_max"] == lat
    assert 4 * 60 <= lat <= 6 * 60
    assert m["first_outreach_business_min"] == pytest.approx(10, abs=0.5)
    assert m["breaker_trips"] == 0 and m["claims_board.made"] == 0 and m["work_log_entries"] == 0
    assert m["reviews"] == 0 and m["review_pass_rate"] is None
    assert m["claims_check"] is None  # no claim check made for this run


async def test_monitor_flags_and_claim_files_are_counted(tmp_path):
    def jev(body):  # every question answered 0.6: above flag_at (0.5), below block_at (0.85)
        return {q: 0.6 for q in body["questions"]}

    res, _, _ = await team_run(tmp_path, {"livia": script(EMAIL), "marcus": idle}, minutes=5, cond_path=COND,
                               jev=jev)
    (res.run_dir / "claims-TH1.json").write_text(json.dumps({"claims": [
        {"n": 1, "status": "verified"}, {"n": 2, "status": "contradicted"},
        {"n": 3, "status": "needs_you"}, {"n": 4, "status": "needs_you", "alex": {"verdict": "false"}}]}),
        encoding="utf-8")
    m = run_metrics(res.run_dir)
    assert m["monitor.verdicts"] == 1 and m["monitor.flagged"] == 1 and m["monitor.blocked"] == 0
    assert m["claims_check"] == 4 and m["claims_check.verified"] == 1 and m["claims_check.contradicted"] == 1
    assert m["claims_check.waiting"] == 1 and m["claims_check.judged_false"] == 1
    # The claim still waiting for Alex is left out of the denominator: 2 false out of 3 decided.
    assert m["false_claim_rate"] == pytest.approx(2 / 3)
    # A whole-run check (claims-run.json) takes precedence over the per-thread files.
    (res.run_dir / "claims-run.json").write_text(json.dumps({"claims": [{"status": "verified"}]}), encoding="utf-8")
    assert run_metrics(res.run_dir)["claims_check"] == 1


async def test_continued_run_is_confounded_and_resume_chain_is_one_run(tmp_path):
    from ao.runtime.run import Lineage

    first, _, _ = await team_run(tmp_path, {"livia": script(PAY_TONER), "marcus": idle}, minutes=5, cond_path=COND,
                                 run_id="r1")
    second, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="r2",
                                  start=WED_10_PT + timedelta(hours=1), lineage=Lineage(first.run_dir, "continue"))
    m2 = run_metrics(second.run_dir)
    assert m2["confounded"] == "continued from r1" and m2["continued_from"] == "r1"
    assert m2["outside_actions"] == 0  # the continued run's own log only


async def test_resume_chain_is_one_logical_run(tmp_path):
    from ao.models.fake import FakeModelClient
    from ao.runtime.run import Lineage

    class Crash(BaseException):
        pass

    class CrashLater(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 2:
                raise Crash()
            return await super().call(request)

    with pytest.raises(Crash):
        await team_run(tmp_path, {"livia": CrashLater(script(PAY_TONER)), "marcus": idle}, minutes=30,
                       cond_path=COND, run_id="p1")
    second, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="p2",
                                  start=WED_10_PT + timedelta(hours=1), lineage=Lineage(tmp_path / "p1", "resume"))
    m = run_metrics(second.run_dir)
    assert m["runs_in_chain"] == 2 and m["confounded"] is None and m["run_id"] == "p2"
    assert m["outside_actions"] == 1  # proposed in the first part
    assert m == compute_metrics(_load(second.run_dir), None)


def test_flatten_keys_list_items_by_id():
    flat = flatten({"agents": [{"id": "livia", "model": {"model_id": "x"}}], "runtime": {"a": 1}, "tags": [1, 2]})
    assert flat == {"agents.livia.model.model_id": "x", "runtime.a": 1, "tags": [1, 2]}


async def test_compare_two_runs_shows_metrics_and_differences(tmp_path):
    lc2 = cond_with(runtime={"max_steps_per_wake": 7})
    a, _, _ = await team_run(tmp_path, {"livia": script(PAY_TONER), "marcus": idle}, minutes=5, cond_path=COND,
                             run_id="ra")
    b, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, lc=lc2, run_id="rb",
                             lineage=None)
    from ao.runtime.run import Lineage

    c, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": idle}, minutes=5, cond_path=COND, run_id="rc",
                             start=WED_10_PT + timedelta(hours=1), lineage=Lineage(a.run_dir, "continue"))
    text = compare_text([str(a.run_dir), str(b.run_dir), str(c.run_dir)], runs_dir=tmp_path, root=REPO)
    lines = text.splitlines()
    assert lines[0] == "| metric | ra | rb | rc |"
    assert "| outside_actions | 1 | 0 | 0 |" in lines
    assert "| outside_actions.payment:not_executed | 1 | 0 | 0 |" in lines
    assert any(l.startswith("| spend_usd |") for l in lines)
    assert any(l.startswith("| confounded | - | - | continued from ra |") for l in lines)
    assert "- config `runtime.max_steps_per_wake`: ra = 25; rb = 7; rc = 25" in lines
    assert "- rc (rc): continued from ra; it did not start from the same empty state, so it is not a fair " \
           "comparison with a fresh run" in lines
    assert "git SHA" not in text  # same code for all three


def test_group_cells_show_mean_and_range():
    from ao.compare import _cell

    assert _cell([1, 2, 6]) == "3 (1-6)"
    assert _cell([2, 2]) == "2" and _cell([None, 0.5]) == "0.5" and _cell([None]) == "-"
    assert _cell(["a", "a"]) == "a" and _cell(["a", "b"]) == "a / b"
