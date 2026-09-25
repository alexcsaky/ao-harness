"""The run ends early once no agent can act for the rest of it (run cap exhausted), instead of idling to
its deadline; never while an agent is paused, the run is frozen, or an outside action is executing."""

from datetime import datetime, timedelta

from ao.budget import BudgetGuard
from ao.clock import SimClock
from ao.inbox import Inbox
from ao.models.fake import oa_text_response, text_response
from ao.runtime.run import agents_left_unable_to_act
from ao.scheduler import AgentScheduler
from ao.state import HarnessState
from ao.store.eventstore import EventReader, verify
from tests.fakes import WED_10_PT, team_run

# Livia's first call costs almost the whole $8 run cap (380k output tokens at $20/M = $7.60); what is left
# cannot fund anyone's cheapest call (Opus: 32k max_tokens at $20/M = $0.64 alone).
BIG = {"input_tokens": 100, "output_tokens": 380_000}


def scripts():
    return {
        "livia": lambda req, n: text_response("Big think.", usage=BIG),
        "marcus": lambda req, n: text_response("done"),
        "caesar": lambda req, n: text_response("done"),
        "cato": lambda req, n: oa_text_response("done"),
    }


def _events(run_dir, *types):
    r = EventReader(run_dir)
    try:
        return r.events(types=list(types))
    finally:
        r.close()


async def test_run_ends_early_when_the_run_cap_cannot_fund_any_agent(tmp_path):
    res, _, _ = await team_run(tmp_path, scripts(), minutes=240, run_cap_usd=8.0)
    early = [e for e in _events(res.run_dir, "incident") if e.payload["kind"] == "run_ended_early"]
    stopped = _events(res.run_dir, "run_stopped")
    assert len(early) == 1 and early[0].payload["reason"] == "run_budget_exhausted"
    assert early[0].payload["run_remaining_usd"] < 0.64
    assert len(stopped) == 1 and early[0].seq < stopped[0].seq
    at = datetime.fromisoformat(stopped[0].payload["at"])
    assert at - WED_10_PT < timedelta(minutes=5)  # not 14:00
    assert res.stop_reasons == {a: "budget_exhausted" for a in ("caesar", "livia", "marcus", "cato")}
    assert stopped[0].payload["stop_reasons"] == res.stop_reasons
    assert verify(res.run_dir).ok


async def test_a_paused_agent_keeps_the_run_going(tmp_path):
    async def alex(clock, run_dir):
        Inbox(run_dir).add(created_at=clock.now().isoformat(), kind="pause", text="hold", to_agent="cato")

    res, _, _ = await team_run(tmp_path, scripts(), minutes=60, run_cap_usd=8.0, during=alex)
    assert not [e for e in _events(res.run_dir, "incident") if e.payload["kind"] == "run_ended_early"]
    stopped = _events(res.run_dir, "run_stopped")[0]
    assert datetime.fromisoformat(stopped.payload["at"]) >= WED_10_PT + timedelta(minutes=60)
    assert res.stop_reasons["cato"] == "deadline"


class _Budget(BudgetGuard):
    def __init__(self, run_cap, spent):
        super().__init__(run_cap=run_cap, daily_cap=100, agent_daily_caps={}, warn_fraction=0.8, price_table={},
                         tz="UTC", clock=SimClock(WED_10_PT), log=lambda *a, **k: None)
        self.spent.run = spent


def _scheds(*ids):
    return {a: AgentScheduler(a, None, "UTC", None, None, None) for a in ids}  # type: ignore[arg-type]


def test_predicate_waits_for_executing_actions_pauses_freezes_wakes_and_subagents():
    budget, mins = _Budget(8.0, 7.9), {"livia": 0.64, "cato": 1.6}
    st, sch = HarnessState(), _scheds("livia", "cato")
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []  # nobody has woken yet
    for s in sch.values():
        s.wakes_this_run = 1
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == ["livia", "cato"]
    # an outside action being carried out: wait for it
    st.staged["A1"] = {"action_id": "A1", "agent": "livia", "status": "executing"}
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []
    st.staged["A1"]["status"] = "executed"
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == ["livia", "cato"]
    st.paused["cato"] = {"by": "alex"}
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []
    st.paused.clear()
    st.frozen = True
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []
    st.frozen = False
    sch["cato"].in_wake = True
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []
    sch["cato"].in_wake = False

    class Running:
        def done(self):
            return False

    assert agents_left_unable_to_act(st, sch, {"livia.sub1": Running()}, budget, mins) == []
    # enough left for Livia's cheapest call: she can still act
    assert agents_left_unable_to_act(st, sch, {}, _Budget(8.0, 7.0), mins) == []
    # already-stopped agents are skipped; with everyone stopped there is nothing to do
    sch["livia"].stop("budget_exhausted")
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == ["cato"]
    sch["cato"].stop("budget_exhausted")
    assert agents_left_unable_to_act(st, sch, {}, budget, mins) == []
