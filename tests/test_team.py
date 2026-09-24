"""Four agents running concurrently on simulated time, across two providers."""

from ao.models.fake import oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader, verify
from tests.fakes import team_run


def once(first, then):
    return lambda req, n: first if n == 0 else then


async def test_team_runs_concurrently_and_mentions_wake_teammates(tmp_path):
    cato_seen: list[str] = []

    def cato(req, n):
        cato_seen.append(req["input"][0]["content"][0]["text"])
        return oa_text_response("Nothing to review yet." if n == 0 else "Reviewed Livia's notes: fine.")

    scripts = {
        # First wake: nothing. Second wake (10:30): mention Cato, who is asleep by then.
        "livia": lambda req, n: [text_response("starting"),
                                 tool_response("post_message", {"text": "@Cato please review my PM notes"}, "l0"),
                                 text_response("done")][min(n, 2)],
        "marcus": once(tool_response("memory_write", {"block": "plan", "content": "Take trades niches."}, "m0"),
                       text_response("done")),
        "caesar": lambda req, n: text_response("Watching the board."),
        "cato": cato,
    }
    result, models, _ = await team_run(tmp_path, scripts, minutes=60)
    r = EventReader(result.run_dir)
    wakes = [(e.agent_id, e.business_ts[11:16], e.payload["reason"]) for e in r.events(types=["wake_started"])]
    by_agent = lambda a: [(t, why) for ag, t, why in wakes if ag == a]  # noqa: E731
    assert by_agent("livia") == [("10:00", "first"), ("10:30", "heartbeat")]
    assert by_agent("marcus") == [("10:00", "first"), ("10:30", "heartbeat")]
    assert by_agent("caesar") == [("10:00", "first")]
    assert by_agent("cato") == [("10:00", "first"), ("10:30", "mention")]  # cooldown (10 min) already passed
    # Cato's mention wake shows Livia's message and lists it as addressed to him.
    assert "@Cato please review my PM notes" in cato_seen[1]
    addressed = cato_seen[1].split("# Items addressed to you since your last wake")[1]
    assert "from Livia" in addressed
    # Every agent's events carry its identity; providers are recorded per call.
    manifest = r.events(types=["run_manifest"])[0].payload
    assert set(manifest["agents"]) == {"caesar", "livia", "marcus", "cato"}
    assert len({v["agent_uid"] for v in manifest["agents"].values()}) == 4
    providers = {e.agent_id: e.payload["provider"] for e in r.events(types=["model_call"])}
    assert providers == {"caesar": "anthropic", "livia": "anthropic", "marcus": "anthropic", "cato": "openai"}
    r.close()
    assert verify(result.run_dir).ok
    rep = reconstruct(result.run_dir, write_transcript=False)
    assert rep.ok and rep.matched == sum(len(m.requests) for m in models.values()), rep.summary()
