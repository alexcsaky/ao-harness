"""OpenAI (GPT-6 Astra) path: adapter, pricing, client wire capture, and a full scripted run."""

import json
import os
from pathlib import Path

import httpx2
import openai
import pytest
import yaml

from ao.budget import cost_of_openai_usage, model_rates
from ao.canonical import canonical_json
from ao.config import load_condition, read_text_lf
from ao.models.fake import oa_text_response, oa_tool_response
from ao.models.openai_client import OpenAICompatibleClient, _on_request, _on_response
from ao.reconstruct import reconstruct
from ao.runtime.providers import NeutralRequest, OpenAIResponsesAdapter, Step
from ao.store.eventstore import EventReader
from tests.fakes import REPO, scripted_run

PRICES = yaml.safe_load((REPO / "config/prices/2026-09-24.yaml").read_text())
ASTRA = model_rates(PRICES, "openai", "gpt-6-astra")
COND = "tests/conditions/runtime_test_openai.yaml"


def neutral(steps=()):
    spec = load_condition(COND, root=REPO).condition.agents[0].model
    return NeutralRequest("SYSTEM", [{"name": "memory_view", "description": "d",
                                      "input_schema": {"type": "object", "properties": {}}}],
                          "WAKE", list(steps), spec, "1h")


def test_render_is_stateless_and_carries_same_text():
    a = OpenAIResponsesAdapter()
    r = a.render(neutral())
    assert r["instructions"] == "SYSTEM" and r["input"][0]["content"][0]["text"] == "WAKE"
    assert r["store"] is False and r["include"] == ["reasoning.encrypted_content"]
    assert "previous_response_id" not in r
    assert r["tools"][0] == {"type": "function", "name": "memory_view", "description": "d",
                             "parameters": {"type": "object", "properties": {}}, "strict": False}
    assert r["reasoning"] == {"effort": "high", "summary": "auto"}


def test_output_items_are_passed_back_verbatim_with_tool_output():
    a = OpenAIResponsesAdapter()
    resp = oa_tool_response("memory_view", {}, "call_9")
    p = a.parse(resp)
    assert p.stop == "tool_use" and p.tool_calls[0].id == "call_9"
    step = Step(p.assistant_content, [a.tool_result("call_9", "no blocks", False)], ("NOTE",))
    items = a.render(neutral([step]))["input"]
    assert items[1:3] == resp["output"]  # reasoning (with encrypted_content) and function_call, unchanged
    assert items[3] == {"type": "function_call_output", "call_id": "call_9", "output": "no blocks"}
    assert items[4] == {"role": "user", "content": [{"type": "input_text", "text": "NOTE"}]}
    assert a.tool_result("c", "bad", True)["output"] == "[error] bad"


def test_parse_stops_and_summaries():
    a = OpenAIResponsesAdapter()
    p = a.parse(oa_text_response("hi"))
    assert (p.stop, p.text, p.thinking) == ("end_turn", "hi", [{"text": "brief", "visibility": "summary"}])
    assert a.parse({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                    "output": []}).stop == "max_tokens"
    refusal = {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal",
                                                                                   "refusal": "no"}]}]}
    assert a.parse(refusal).stop == "refusal"
    bad_args = {"status": "completed", "output": [{"type": "function_call", "call_id": "c", "name": "x",
                                                   "arguments": "{not json"}]}
    assert a.parse(bad_args).tool_calls[0].args == {"__unparseable_arguments__": "{not json"}


def test_openai_cost():
    usage = {"input_tokens": 10_000, "input_tokens_details": {"cached_tokens": 6_000, "cache_write_tokens": 2_000},
             "output_tokens": 1_000, "output_tokens_details": {"reasoning_tokens": 700}}
    c = cost_of_openai_usage(ASTRA, usage)
    # uncached 2000*10 + write 2000*12.5 + read 6000*1 + out 1000*50 = 20000+25000+6000+50000 = 101000
    assert c["usd"] == pytest.approx(0.101)
    long = cost_of_openai_usage(ASTRA, {"input_tokens": 300_000, "output_tokens": 1_000})
    assert long["usd"] == pytest.approx(300_000 * 10 * 2 / 1e6 + 1_000 * 50 * 1.5 / 1e6) and long["long_context"]


async def test_client_wire_capture_and_refuses_server_state():
    seen = {}

    def handler(request):
        seen["body"] = request.content
        return httpx2.Response(200, json=oa_text_response("ok"), headers={"x-request-id": "req_oa"})

    http = openai.DefaultAsyncHttpx2Client(transport=httpx2.MockTransport(handler),
                                           event_hooks={"request": [_on_request], "response": [_on_response]})
    c = OpenAICompatibleClient("openai", api_key="k", base_url="https://api.test/v1", http_client=http)
    req = OpenAIResponsesAdapter().render(neutral())
    res = await c.call(req)
    assert res.final_request_bytes == seen["body"]
    assert canonical_json(json.loads(res.final_request_bytes)) == canonical_json(req)
    assert res.request_id == "req_oa" and res.stop_reason == "completed"
    with pytest.raises(ValueError, match="forbidden"):
        await c.call({**req, "previous_response_id": "resp_1"})
    with pytest.raises(ValueError, match="store"):
        await c.call({**req, "store": True})
    await c.close()


async def test_scripted_openai_run_reconstructs(tmp_path):
    def script(req, n):
        return [oa_tool_response("memory_write", {"block": "notes", "content": "x"}, "call_a"),
                oa_tool_response("post_message", {"text": "hello from GPT"}, "call_b"),
                oa_text_response("done")][min(n, 2)]

    lc = load_condition(COND, root=REPO)
    result, model, _ = await scripted_run(tmp_path, script, minutes=5, cond=lc)
    r = EventReader(result.run_dir)
    calls = r.events(types=["model_call"])
    assert [c.payload["stop"] for c in calls] == ["tool_use", "tool_use", "end_turn"]
    assert calls[-1].payload["thinking"] == [{"text": "brief", "visibility": "summary"}]
    assert r.events(types=["message"])[0].payload["text"] == "hello from GPT"
    r.close()
    rep = reconstruct(result.run_dir, write_transcript=False)
    assert rep.ok and rep.matched == 3, rep.summary()


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("AO_LIVE_TESTS") != "1", reason="live test; set AO_LIVE_TESTS=1")
@pytest.mark.parametrize("model_id", ["gpt-6-astra", "gpt-6-sol"])
async def test_live_gpt6_tool_roundtrip(model_id):
    """Checks a stateless tool round trip with encrypted reasoning passed back. Costs a few cents (Sol: under one)."""
    from ao.cli import load_keys

    c = OpenAICompatibleClient("openai", api_key=load_keys(Path(".env"))["OPENAI_API_KEY"])
    a = OpenAIResponsesAdapter()
    spec = load_condition(COND, root=REPO).condition.agents[0].model.model_copy(
        update={"effort": "low", "max_tokens": 2000, "model_id": model_id})
    tools = [{"name": "get_number", "description": "Returns a number.",
              "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}]
    base = NeutralRequest("Use the get_number tool, then state the number.", tools, "What is the number?",
                          [], spec, "1h")
    r1 = await c.call(a.render(base))
    p1 = a.parse(r1.response)
    assert p1.stop == "tool_use", r1.response
    step = Step(p1.assistant_content, [a.tool_result(p1.tool_calls[0].id, "42", False)])
    req2 = a.render(NeutralRequest(**{**base.__dict__, "steps": [step]}))
    r2 = await c.call(req2)
    p2 = a.parse(r2.response)
    assert p2.stop == "end_turn" and "42" in p2.text
    assert canonical_json(json.loads(r2.final_request_bytes)) == canonical_json(req2)
    rates = model_rates(yaml.safe_load(read_text_lf(REPO / "config/prices/2026-09-26.yaml")), "openai", model_id)
    print(model_id, "usage1", r1.usage, "usage2", r2.usage, "cost2", cost_of_openai_usage(rates, r2.usage))
    await c.close()
