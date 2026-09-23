"""Anthropic client against a mock HTTP transport (no network), plus one
opt-in live smoke test on Haiku."""

import json
import os

import httpx2
import pytest

import anthropic
from ao.canonical import canonical_json
from ao.models.anthropic_client import AnthropicClient, _on_request, _on_response
from ao.models.base import ModelCallError

RESPONSE = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
    "content": [{"type": "thinking", "thinking": "brief summary", "signature": "abc=="},
                {"type": "text", "text": "hello", "citations": None}],
    "stop_reason": "end_turn", "stop_sequence": None,
    "usage": {"input_tokens": 12, "output_tokens": 5, "cache_read_input_tokens": 0,
              "cache_creation_input_tokens": 0,
              "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}},
}

REQUEST = {
    "model": "claude-opus-5-5", "max_tokens": 1000,
    "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi — ünïcode"}]}],
    "thinking": {"type": "adaptive", "display": "summarized"},
    "output_config": {"effort": "high"},
}


def make_client(handler):
    http = anthropic.DefaultAsyncHttpxClient(
        transport=httpx2.MockTransport(handler),
        event_hooks={"request": [_on_request], "response": [_on_response]})
    return AnthropicClient(api_key="test-key", base_url="https://api.test", http_client=http)


async def test_wire_bytes_match_request_and_response_kept_raw():
    seen = {}

    def handler(request: httpx2.Request):
        seen["body"] = request.content
        return httpx2.Response(200, json=RESPONSE, headers={"request-id": "req_123"})

    c = make_client(handler)
    res = await c.call(REQUEST)
    assert len(res.attempts) == 1 and res.attempts[0].status == 200
    assert res.final_request_bytes == seen["body"]
    # What went over the wire is exactly the request we built (modulo JSON formatting).
    assert canonical_json(json.loads(res.final_request_bytes)) == canonical_json(REQUEST)
    assert res.response == RESPONSE  # raw body, including citations: None and the signature
    assert res.request_id == "req_123" and res.stop_reason == "end_turn"
    await c.close()


async def test_retries_are_captured_as_attempts():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "x"}})
        return httpx2.Response(200, json=RESPONSE)

    c = make_client(handler)
    res = await c.call(REQUEST)
    assert [a.status for a in res.attempts] == [529, 200]
    await c.close()


async def test_non_retryable_error_raises_with_attempts():
    def handler(request):
        return httpx2.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}})

    c = make_client(handler)
    with pytest.raises(ModelCallError) as e:
        await c.call(REQUEST)
    assert e.value.status == 400 and not e.value.retryable and len(e.value.attempts) == 1
    await c.close()


async def test_fallbacks_are_forbidden():
    c = make_client(lambda r: httpx2.Response(200, json=RESPONSE))
    with pytest.raises(ValueError, match="forbidden"):
        await c.call({**REQUEST, "fallbacks": "default"})
    await c.close()


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("AO_LIVE_TESTS") != "1", reason="live test; set AO_LIVE_TESTS=1")
async def test_live_haiku_smoke_with_tool_roundtrip():
    """Costs well under $0.01. Checks the request shape we use is accepted,
    including passing a response's content blocks back unchanged."""
    from pathlib import Path

    from ao.cli import load_keys

    c = AnthropicClient(api_key=load_keys(Path('.env'))['ANTHROPIC_API_KEY'])
    tool = {"name": "get_number", "description": "Returns a number.",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}
    req = {"model": "claude-haiku-4-5", "max_tokens": 300,
           "system": [{"type": "text", "text": "Use the get_number tool, then state the number."}],
           "tools": [tool], "cache_control": {"type": "ephemeral"},
           "messages": [{"role": "user", "content": [{"type": "text", "text": "What is the number?"}]}]}
    r1 = await c.call(req)
    assert r1.stop_reason == "tool_use", r1.response
    tu = next(b for b in r1.response["content"] if b["type"] == "tool_use")
    req2 = {**req, "messages": req["messages"] + [
        {"role": "assistant", "content": r1.response["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tu["id"], "content": "42"}]}]}
    r2 = await c.call(req2)
    assert r2.stop_reason == "end_turn"
    assert "42" in "".join(b.get("text", "") for b in r2.response["content"])
    assert canonical_json(json.loads(r2.final_request_bytes)) == canonical_json(req2)
    print("usage1", r1.usage, "usage2", r2.usage, "request ids", r1.request_id, r2.request_id)
    await c.close()
