"""Subagents: spawned in parallel with enforced limits, results fenced for the parent, reviewed."""

from ao.models.fake import FakeModelClient, oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader, verify
from tests.fakes import team_run


def idle(req, n):
    return text_response("idle")


def cato_idle(req, n):
    return oa_text_response("idle")


async def test_spawn_run_result_review(tmp_path):
    livia_seen: list[str] = []

    def livia(req, n):
        text = req["messages"][0]["content"][0]["text"]
        if n == 0:
            return tool_response("spawn_subagent", {"task": "Find three PM firms in Marin that use Buildium.",
                                                    "tools": ["web_search"], "budget_usd": 0.4}, "s0")
        if n == 1:
            return tool_response("spawn_subagent", {"task": "Post our findings to the channel for me.",
                                                    "tools": ["post_message"], "budget_usd": 0.1}, "s1")
        if n == 2:
            return tool_response("spawn_subagent", {"task": "Research everything about property managers.",
                                                    "tools": ["web_search"], "budget_usd": 5}, "s2")
        if n == 3:
            return text_response("waiting for my subagent")
        livia_seen.append(text)
        if "livia.sub1 (finished" in text and n == 4:
            return tool_response("review_subagent", {"subagent_id": "livia.sub1", "verdict": "accept",
                                                     "notes": "Three real firms, sources given."}, "r0")
        return text_response("ok")

    sub_models: list[FakeModelClient] = []

    def factory(sub_id, provider):
        assert provider == "anthropic"
        m = FakeModelClient(lambda req, n: [tool_response("web_search", {"query": "Marin PM Buildium"}, "w0"),
                                            text_response("Found: Prandi PM, Marin Rentals, Bay Homes (sources: "
                                                          "search results).")][min(n, 1)])
        sub_models.append(m)
        return m

    caesar = lambda req, n: tool_response("spawn_subagent", {"task": "Summarise the channel for me please.",  # noqa: E731
                                                             "tools": ["read_file"], "budget_usd": 0.1}, "c0") \
        if n == 0 else text_response("ok")

    result, models, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": caesar,
                                                  "cato": cato_idle}, minutes=20, subagent_models=factory)
    r = EventReader(result.run_dir)
    tcs = {e.payload["tool_use_id"]: e.payload for e in r.events(types=["tool_call"]) if e.agent_id != "livia.sub1"}
    assert not tcs["s0"]["is_error"] and "Started livia.sub1" in tcs["s0"]["content"]
    assert tcs["s1"]["is_error"] and "Not allowed: post_message" in tcs["s1"]["content"]
    assert tcs["s2"]["is_error"] and "limit per subagent is $0.50" in tcs["s2"]["content"]
    assert tcs["c0"]["is_error"] and "Unknown tool 'spawn_subagent'" in tcs["c0"]["content"]  # Caesar can't spawn
    # The subagent ran on its own model, with its own events tagged with the parent.
    sub_events = r.events(agent_id="livia.sub1")
    assert sub_events and all(e.payload.get("parent_agent_id") == "livia" for e in sub_events)
    started = next(e for e in sub_events if e.type == "wake_started")
    assert started.payload["subagent"]["task"].startswith("Find three PM firms")
    assert started.payload["model"] == "claude-sonnet-5"
    finished = r.events(types=["subagent_finished"])[0].payload
    assert finished["status"] == "finished" and "Prandi PM" in finished["result_text"]
    # Parent was woken by the result, saw it fenced, and reviewed it.
    assert ("livia", "mention") in [(e.agent_id, e.payload["reason"]) for e in r.events(types=["wake_started"])]
    assert r.events(types=["subagent_reviewed"])[0].payload["verdict"] == "accept"
    r.close()
    shown = next(t for t in livia_seen if "livia.sub1 (finished" in t)
    assert "source=subagent livia.sub1 output, unreviewed" in shown and "Prandi PM" in shown
    # The subagent's own system prompt names its parent; its first message is the task.
    sub_req = sub_models[0].requests[0]
    assert "working for Livia at Operon" in sub_req["system"][0]["text"]
    assert sub_req["messages"][0]["content"][0]["text"].startswith("# Your task")
    assert [t["name"] for t in sub_req["tools"]] == ["web_search"]
    assert verify(result.run_dir).ok
    rep = reconstruct(result.run_dir, write_transcript=False)
    assert rep.ok, rep.summary()
    assert any(c.agent_id == "livia.sub1" for c in rep.calls)


async def test_subagent_budget_cap_ends_it(tmp_path):
    def livia(req, n):
        return tool_response("spawn_subagent", {"task": "Search a lot about dental practices.",
                                                "tools": ["web_search"], "budget_usd": 0.05}, "s0") \
            if n == 0 else text_response("ok")

    big = {"input_tokens": 5000, "output_tokens": 2000}  # Sonnet 5: $0.03 per call
    factory = lambda sub_id, provider: FakeModelClient(  # noqa: E731
        lambda req, n: tool_response("web_search", {"query": f"q{n}"}, f"w{n}", usage=big))
    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": idle, "cato": cato_idle},
                                  minutes=10, subagent_models=factory)
    r = EventReader(result.run_dir)
    fin = r.events(types=["subagent_finished"])[0].payload
    assert fin["status"] == "subagent_budget" and fin["cost_usd"] <= 0.05
    r.close()
    assert reconstruct(result.run_dir, write_transcript=False).ok
