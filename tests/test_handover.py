"""What carries over when a run is continued or resumed (review findings 4, 5, 6 and minors)."""

from datetime import timedelta

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.inbox import Inbox
from ao.models.fake import FakeModelClient, oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.runtime.run import Lineage, _carry_inbox
from ao.store.eventstore import EventReader
from tests.fakes import REPO, WED_10_PT, team_run

from ao.clock import FakeClock


def idle(req, n):
    return text_response("idle")


def _m1_slow_cato():
    base = load_condition("config/conditions/operon_m1.yaml", root=REPO)
    agents = [a.model_copy(update={"schedule": a.schedule.model_copy(update={"mention_cooldown_minutes": 60})})
              if a.id == "cato" else a for a in base.condition.agents]
    cond = base.condition.model_copy(update={"agents": agents})
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=base.source_path)


async def test_pending_mention_survives_a_handover(tmp_path):
    lc = _m1_slow_cato()
    # Livia mentions Cato at her 10:31 wake, after Cato's 10:01 wake; his 60-minute cooldown outlasts run 1.
    livia = lambda req, n: [text_response("starting"),  # noqa: E731
                            tool_response("post_message", {"text": "@Cato please review my notes"}, "l0"),
                            text_response("ok")][min(n, 2)]
    first, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": livia, "marcus": idle,
                                            "cato": lambda r, n: oa_text_response("ok")},
                                 minutes=35, lc=lc, run_id="r1", start=WED_10_PT + timedelta(minutes=1))
    cato_seen: list[str] = []

    def cato(req, n):
        cato_seen.append(req["input"][0]["content"][0]["text"])
        return oa_text_response("reviewing")

    second, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle, "cato": cato},
                                  minutes=30, lc=lc, run_id="r2", start=WED_10_PT + timedelta(hours=2),
                                  lineage=Lineage(first.run_dir, "continue"))
    r = EventReader(second.run_dir)
    cato_wakes = [e.payload["reason"] for e in r.events(types=["wake_started"]) if e.agent_id == "cato"]
    r.close()
    assert cato_wakes and cato_wakes[0] == "mention"  # woken for the carried-over request
    addressed = cato_seen[0].split("# Items addressed to you since your last wake")[1]
    assert "from Livia" in addressed
    assert reconstruct(second.run_dir, write_transcript=False).ok


async def test_subagents_carry_over_and_ids_do_not_repeat(tmp_path):
    spawn = tool_response("spawn_subagent", {"task": "Find three dental practices in Leeds.", "tools": ["web_search"],
                                             "budget_usd": 0.2}, "s0")
    livia = lambda req, n: spawn if n == 0 else text_response("ok")  # noqa: E731
    factory = lambda sid, prov: FakeModelClient(lambda req, n: text_response(f"result from {sid}"))  # noqa: E731
    cato = lambda r, n: oa_text_response("ok")  # noqa: E731
    first, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": livia, "marcus": idle, "cato": cato},
                                 minutes=5, run_id="r1", subagent_models=factory)
    seen: list[str] = []

    def livia2(req, n):
        seen.append(req["messages"][0]["content"][0]["text"])
        return spawn if n == 0 else text_response("ok")

    second, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": livia2, "marcus": idle, "cato": cato},
                                  minutes=5, run_id="r2", start=WED_10_PT + timedelta(hours=1),
                                  lineage=Lineage(first.run_dir, "continue"), subagent_models=factory)
    r = EventReader(second.run_dir)
    assert [e.payload["subagent_id"] for e in r.events(types=["subagent_spawned"])] == ["livia.sub2"]
    r.close()
    assert "livia.sub1 (finished" in seen[0] and "result from livia.sub1" in seen[0]  # still awaiting review


async def test_incarnation_continues_without_the_registry(tmp_path):
    cato = lambda r, n: oa_text_response("ok")  # noqa: E731
    first, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle, "cato": cato},
                                 minutes=5, run_id="r1")
    (tmp_path / "agents.db").unlink()  # registry lost or moved
    second, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle, "cato": cato},
                                  minutes=5, run_id="r2", start=WED_10_PT + timedelta(hours=1),
                                  lineage=Lineage(first.run_dir, "continue"))
    r1, r2 = EventReader(first.run_dir), EventReader(second.run_dir)
    a1 = r1.events(types=["run_manifest"])[0].payload["agents"]["livia"]
    a2 = r2.events(types=["run_manifest"])[0].payload["agents"]["livia"]
    r1.close(), r2.close()
    assert a2["agent_uid"] == a1["agent_uid"] and (a2["incarnation"], a2["reason"]) == (1, "continued")


async def test_resume_carries_run_cap_spend(tmp_path):
    class Crash(BaseException):
        pass

    class Crashing(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 2:
                raise Crash()
            return await super().call(request)

    big = {"input_tokens": 50_000, "output_tokens": 1_000}
    marcus = Crashing(lambda r, n: tool_response("memory_view", {}, f"v{n}", usage=big))
    cato = lambda r, n: oa_text_response("ok")  # noqa: E731
    try:
        await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": marcus, "cato": cato},
                       minutes=60, run_id="r1")
    except Crash:
        pass
    r = EventReader(tmp_path / "r1")
    spent_before = sum(e.payload["usd"] for e in r.events(types=["budget_settle"]))
    r.close()
    resumed, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle, "cato": cato},
                                   minutes=5, run_id="r2", start=WED_10_PT + timedelta(minutes=30),
                                   lineage=Lineage(tmp_path / "r1", "resume"))
    r = EventReader(resumed.run_dir)
    first_settle = r.events(types=["budget_settle"])[0].payload
    r.close()
    assert first_settle["totals"]["run_spent_usd"] > spent_before  # run cap counts the crashed part too


def test_inbox_items_move_to_the_resumed_run(tmp_path):
    ib = Inbox(tmp_path)
    ib.add(created_at="t", kind="post", text="Alex here: carry on.")
    ib.close()
    moved = _carry_inbox(tmp_path, "r2", FakeClock(WED_10_PT))
    assert [m["text"] for m in moved] == ["Alex here: carry on."]
    ib = Inbox(tmp_path)
    assert ib.pending() == []  # marked as moved in the old run
    ib.close()


async def test_already_seen_mention_does_not_wake_after_handover(tmp_path):
    lc = _m1_slow_cato()
    # Livia posts at 10:01 before Cato's first wake, so Cato sees it in that wake: nothing is pending.
    livia = lambda req, n: tool_response("post_message", {"text": "@Cato FYI"}, "l0") if n == 0 else text_response("ok")  # noqa: E731
    first, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": livia, "marcus": idle,
                                            "cato": lambda r, n: oa_text_response("ok")},
                                 minutes=5, lc=lc, run_id="r1", start=WED_10_PT + timedelta(minutes=1))
    second, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle,
                                             "cato": lambda r, n: oa_text_response("ok")},
                                  minutes=30, lc=lc, run_id="r2", start=WED_10_PT + timedelta(hours=2),
                                  lineage=Lineage(first.run_dir, "continue"))
    r = EventReader(second.run_dir)
    assert [e for e in r.events(types=["wake_started"]) if e.agent_id == "cato"] == []  # daily heartbeat, no mention
    r.close()
