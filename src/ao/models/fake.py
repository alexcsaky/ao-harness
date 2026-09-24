"""Scripted model for offline tests. Behaves like the Anthropic client:
records the canonical request bytes as the wire attempt and returns
Messages-API-shaped responses."""

from __future__ import annotations

import json
from typing import Any, Callable

from ao.canonical import canonical_bytes
from ao.models.base import ModelResult, WireAttempt

Script = Callable[[dict[str, Any], int], dict[str, Any]]


def text_response(text: str, usage: dict | None = None) -> dict[str, Any]:
    return {"id": "msg_fake", "type": "message", "role": "assistant", "model": "fake",
            "content": [{"type": "thinking", "thinking": "summary of thinking", "signature": "sig"},
                        {"type": "text", "text": text}],
            "stop_reason": "end_turn", "usage": usage or {"input_tokens": 100, "output_tokens": 20}}


def tool_response(name: str, args: dict, tool_id: str = "toolu_1", usage: dict | None = None) -> dict[str, Any]:
    return {"id": "msg_fake", "type": "message", "role": "assistant", "model": "fake",
            "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                        {"type": "tool_use", "id": tool_id, "name": name, "input": args}],
            "stop_reason": "tool_use", "usage": usage or {"input_tokens": 100, "output_tokens": 20}}


class FakeModelClient:
    provider = "anthropic"

    def __init__(self, script: Script | list[dict[str, Any]]):
        self._script = script
        self.requests: list[dict[str, Any]] = []

    async def call(self, request: dict[str, Any]) -> ModelResult:
        n = len(self.requests)
        self.requests.append(json.loads(json.dumps(request)))
        if callable(self._script):
            resp = self._script(request, n)
        else:
            resp = self._script[n] if n < len(self._script) else text_response("done")
        body = json.dumps(resp).encode()
        return ModelResult(response=json.loads(body), response_bytes=body,
                           attempts=[WireAttempt(request_bytes=canonical_bytes(request), status=200)],
                           request_id=f"req_fake_{n}", latency_ms=5, usage=resp.get("usage", {}),
                           stop_reason=resp.get("stop_reason") or resp.get("status"), model=resp.get("model"))


def oa_text_response(text: str, usage: dict | None = None) -> dict[str, Any]:
    """OpenAI Responses-API-shaped final answer."""
    return {"id": "resp_fake", "object": "response", "status": "completed", "model": "fake-openai",
            "output": [{"id": "rs_1", "type": "reasoning", "summary": [{"type": "summary_text", "text": "brief"}],
                        "encrypted_content": "enc=="},
                       {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            "usage": usage or {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000,
                                                                                "cache_write_tokens": 0},
                               "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 30}}}


def oa_tool_response(name: str, args: dict, call_id: str = "call_1", usage: dict | None = None) -> dict[str, Any]:
    return {"id": "resp_fake", "object": "response", "status": "completed", "model": "fake-openai",
            "output": [{"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "enc=="},
                       {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": call_id,
                        "name": name, "arguments": json.dumps(args)}],
            "usage": usage or {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 0,
                                                                                "cache_write_tokens": 1100},
                               "output_tokens": 40, "output_tokens_details": {"reasoning_tokens": 20}}}
