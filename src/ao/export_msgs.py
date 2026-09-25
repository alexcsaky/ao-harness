"""Provider request/response bodies -> neutral chat messages, for the OTel and Scout exports.

The neutral form is the OpenTelemetry GenAI message shape (see export_otel.SEMCONV_VERSION): a message is
{"role": ..., "parts": [...]} and a part is one of
  {"type": "text", "content": str}
  {"type": "reasoning", "content": str}
  {"type": "tool_call", "id": str, "name": str, "arguments": dict}
  {"type": "tool_call_response", "id": str, "response": str}  (in a message with role "tool")
Output messages also carry "finish_reason". Only what the logged request/response blobs hold is used, so the
export shows exactly what the model saw and said. Reasoning is whatever the provider returned (Opus 5.5 returns
summaries or nothing; OpenAI reasoning summaries); encrypted reasoning is never decoded.
"""

from __future__ import annotations

import json
from typing import Any

# GenAI FinishReason enum values (gen-ai-output-messages.json): stop, length, content_filter, tool_call, error.
_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_call", "max_tokens": "length",
           "refusal": "content_filter", "pause_turn": "stop", "completed": "stop", "incomplete": "length"}


def finish_reason(stop_reason: str | None, has_tool_calls: bool = False) -> str:
    if has_tool_calls:
        return "tool_call"
    return _FINISH.get(str(stop_reason or "").split(":")[0], "stop" if stop_reason else "error")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text_of(c.get("text", c.get("content", ""))) if isinstance(c, dict) else str(c)
                         for c in content)
    return "" if content is None else str(content)


def _args(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v if v is not None else {}


# -- Anthropic Messages API --------------------------------------------------------------------------------------

def _anthropic_blocks(role: str, content: Any) -> list[dict[str, Any]]:
    """One Anthropic message -> one or more neutral messages (tool results become a role 'tool' message)."""
    if isinstance(content, str):
        return [{"role": role, "parts": [{"type": "text", "content": content}]}]
    parts, tool_parts = [], []
    for b in content or []:
        t = b.get("type")
        if t == "text":
            parts.append({"type": "text", "content": b.get("text", "")})
        elif t in ("thinking", "redacted_thinking"):
            text = b.get("thinking", "")
            if text:
                parts.append({"type": "reasoning", "content": text})
        elif t == "tool_use":
            parts.append({"type": "tool_call", "id": b.get("id"), "name": b.get("name"), "arguments": b.get("input") or {}})
        elif t == "tool_result":
            tool_parts.append({"type": "tool_call_response", "id": b.get("tool_use_id"),
                               "response": _text_of(b.get("content")),
                               **({"is_error": True} if b.get("is_error") else {})})
    out = []
    if tool_parts:
        out.append({"role": "tool", "parts": tool_parts})
    if parts:
        out.append({"role": role, "parts": parts})
    return out


def _anthropic_input(req: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system = req.get("system")
    sys_parts = ([{"type": "text", "content": system}] if isinstance(system, str)
                 else [{"type": "text", "content": b.get("text", "")} for b in system or []])
    msgs: list[dict[str, Any]] = []
    for m in req.get("messages") or []:
        msgs += _anthropic_blocks(m.get("role", "user"), m.get("content"))
    return sys_parts, msgs


def _anthropic_output(resp: dict[str, Any]) -> list[dict[str, Any]]:
    out = _anthropic_blocks("assistant", resp.get("content") or [])
    msg = out[-1] if out else {"role": "assistant", "parts": []}
    has_calls = any(p["type"] == "tool_call" for p in msg["parts"])
    msg["finish_reason"] = finish_reason(resp.get("stop_reason"), has_calls)
    return [msg]


# -- OpenAI Responses API (also OpenRouter) ----------------------------------------------------------------------

def _openai_items(items: list[Any]) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []

    def add(role: str, part: dict[str, Any]) -> None:
        if msgs and msgs[-1]["role"] == role and role != "user":
            msgs[-1]["parts"].append(part)
        else:
            msgs.append({"role": role, "parts": [part]})

    for it in items or []:
        t = it.get("type")
        if t == "reasoning":
            text = "\n".join(s.get("text", "") for s in it.get("summary") or [])
            if text:
                add("assistant", {"type": "reasoning", "content": text})
        elif t == "function_call":
            add("assistant", {"type": "tool_call", "id": it.get("call_id"), "name": it.get("name"),
                              "arguments": _args(it.get("arguments"))})
        elif t == "function_call_output":
            add("tool", {"type": "tool_call_response", "id": it.get("call_id"), "response": _text_of(it.get("output"))})
        elif t == "message" or "role" in it:
            role = it.get("role", "assistant")
            for c in it.get("content") or []:
                ct = c.get("type") if isinstance(c, dict) else None
                if ct in ("input_text", "output_text", "text"):
                    add(role, {"type": "text", "content": c.get("text", "")})
                elif ct == "refusal":
                    add(role, {"type": "text", "content": c.get("refusal", "")})
            if isinstance(it.get("content"), str):
                add(role, {"type": "text", "content": it["content"]})
    return msgs


def _openai_input(req: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ins = req.get("instructions")
    return ([{"type": "text", "content": ins}] if ins else []), _openai_items(req.get("input") or [])


def _openai_output(resp: dict[str, Any]) -> list[dict[str, Any]]:
    msgs = [m for m in _openai_items(resp.get("output") or []) if m["role"] == "assistant"]
    parts = [p for m in msgs for p in m["parts"]]
    has_calls = any(p["type"] == "tool_call" for p in parts)
    reason = (resp.get("incomplete_details") or {}).get("reason")
    fr = "content_filter" if reason == "content_filter" else finish_reason(resp.get("status"), has_calls)
    return [{"role": "assistant", "parts": parts, "finish_reason": fr}]


def is_openai_shape(req: dict[str, Any]) -> bool:
    return "input" in req and "messages" not in req


def input_messages(req: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(system instruction parts, input messages) from a logged request body."""
    return _openai_input(req) if is_openai_shape(req) else _anthropic_input(req)


def output_messages(resp: dict[str, Any]) -> list[dict[str, Any]]:
    """Output messages (one per choice; we always have one) from a logged response body."""
    return _openai_output(resp) if "output" in resp and "content" not in resp else _anthropic_output(resp)
