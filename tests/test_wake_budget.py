"""Wake context budget wrap-up, periodic consolidation, and search_history."""

from ao.config import RuntimePolicy, build_loaded, load_condition, read_text_lf, referenced_paths
from ao.models.fake import text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader
from tests.fakes import REPO, TEST_COND, scripted_run

BIG = {"input_tokens": 100, "cache_read_input_tokens": 50_000, "output_tokens": 50}


def _cond(**rt):
    base = load_condition(TEST_COND, root=REPO)
    runtime = base.condition.runtime.model_copy(update=rt)
    cond = base.condition.model_copy(update={"runtime": RuntimePolicy.model_validate(runtime.model_dump())})
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=base.source_path)


async def test_wrap_up_notice_then_wake_ends(tmp_path):
    lc = _cond(wake_context_budget_tokens=40_000, wrap_up_steps=2)

    def script(req, n):  # keeps calling tools forever; the harness must end the wake
        return tool_response("memory_view", {}, f"v{n}", usage=BIG)

    result, model, _ = await scripted_run(tmp_path, script, minutes=5, cond=lc)
    r = EventReader(result.run_dir)
    notices = r.events(types=["harness_notice"])
    assert [(n.payload["step"], n.payload["kind"]) for n in notices] == [(1, "wrap_up")]
    assert notices[0].payload["context_tokens"] == 50_100
    ended = r.events(types=["wake_ended"])[0].payload
    assert ended["reason"] == "wrap_up" and ended["steps"] == 3  # the notice step + 2 more
    r.close()
    # The notice reached the model as text after the tool results, exactly as logged.
    last_user = model.requests[1]["messages"][-1]["content"]
    assert last_user[-1] == {"type": "text", "text": lc.condition.runtime.wrap_up_notice}
    assert reconstruct(result.run_dir, write_transcript=False).ok


async def test_consolidation_every_n_tool_calls(tmp_path):
    lc = _cond(consolidate_every_tool_calls=3)

    def script(req, n):
        return tool_response("memory_view", {}, f"v{n}") if n < 7 else text_response("done")

    result, _, _ = await scripted_run(tmp_path, script, minutes=5, cond=lc)
    r = EventReader(result.run_dir)
    assert [n.payload["step"] for n in r.events(types=["harness_notice"])] == [3, 6]
    r.close()
    assert reconstruct(result.run_dir, write_transcript=False).ok


async def test_search_history_refences_web_text(tmp_path):
    lc = _cond()
    cond = lc.condition.model_copy(update={"agents": [lc.condition.agents[0].model_copy(
        update={"tools": [*lc.condition.agents[0].tools, "search_history"]})]})
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    lc = build_loaded(cond, texts, root=REPO, source_path=lc.source_path)

    def script(req, n):
        return [tool_response("fetch_page", {"url": "https://site0.example.com/a"}, "f0"),
                tool_response("search_history", {"query": "tenant emails"}, "h0"),
                text_response("done")][min(n, 2)]

    result, _, _ = await scripted_run(tmp_path, script, minutes=5, cond=lc)
    r = EventReader(result.run_dir)
    out = next(e.payload["content"] for e in r.events(types=["tool_call"]) if e.payload["tool_use_id"] == "h0")
    r.close()
    assert "tenant emails" in out
    assert out.count("<<<EXTERNAL CONTENT") >= 1 and "source=your earlier fetch_page result" in out
