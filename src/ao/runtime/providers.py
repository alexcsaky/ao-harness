"""Provider adapters: the only provider-specific code between context and model.

The context builder produces a NeutralRequest: the same system text, wake
message, tool definitions and turn history for every model. An adapter
renders it into one provider's request format, parses that provider's
response into a common shape, formats tool results, and prices usage.

The model's own output (assistant content) stays provider-native and is passed
back unchanged, because providers require their reasoning items verbatim.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from ao.budget import cost_of_anthropic_usage, cost_of_openai_usage
from ao.config import ModelSpec


@dataclass(frozen=True)
class Step:
    """One completed model turn: its native content, the native tool results sent back,
    and any harness notices appended after them (all logged)."""

    assistant_content: Any
    tool_results: list[Any]
    harness_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class NeutralRequest:
    system_text: str
    tools: list[dict[str, Any]]  # {name, description, input_schema}
    wake_text: str
    steps: list[Step]
    spec: ModelSpec
    system_cache_ttl: str


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class ParsedResponse:
    stop: str  # 'end_turn' | 'tool_use' | 'max_tokens' | 'refusal' | 'other'
    raw_stop_reason: str | None
    stop_details: Any
    assistant_content: Any
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    thinking: list[dict[str, str]] = field(default_factory=list)  # {text, visibility: full|summary|none}


class ProviderAdapter(Protocol):
    provider: str

    def render(self, req: NeutralRequest) -> dict[str, Any]: ...

    def parse(self, response: dict[str, Any]) -> ParsedResponse: ...

    def tool_result(self, call_id: str, content: str, is_error: bool) -> Any: ...

    def cost(self, rates: dict[str, float], usage: dict[str, Any]) -> dict[str, Any]: ...


class AnthropicAdapter:
    provider = "anthropic"

    def render(self, req: NeutralRequest) -> dict[str, Any]:
        spec = req.spec
        messages: list[dict[str, Any]] = [{"role": "user", "content": [{"type": "text", "text": req.wake_text}]}]
        for step in req.steps:
            messages.append({"role": "assistant", "content": step.assistant_content})
            user_blocks = list(step.tool_results) + [{"type": "text", "text": n} for n in step.harness_notes]
            if user_blocks:
                messages.append({"role": "user", "content": user_blocks})
        out: dict[str, Any] = {
            "model": spec.model_id,
            "max_tokens": spec.max_tokens,
            "system": [{"type": "text", "text": req.system_text,
                        "cache_control": {"type": "ephemeral", "ttl": req.system_cache_ttl}}],
            "tools": req.tools,
            "messages": messages,
            # Automatic breakpoint on the last block (5-minute TTL) caches the growing wake conversation.
            "cache_control": {"type": "ephemeral"},
        }
        if spec.thinking_display is not None:
            out["thinking"] = {"type": "adaptive", "display": spec.thinking_display}
        if spec.effort is not None:
            out["output_config"] = {"effort": spec.effort}
        return out

    def parse(self, response: dict[str, Any]) -> ParsedResponse:
        content = response.get("content") or []
        raw = response.get("stop_reason")
        stop = {"end_turn": "end_turn", "tool_use": "tool_use", "max_tokens": "max_tokens",
                "refusal": "refusal", "stop_sequence": "end_turn"}.get(raw, "other")
        calls = [ToolCall(b["id"], b["name"], b.get("input") or {}) for b in content if b.get("type") == "tool_use"]
        if stop == "tool_use" and not calls:
            stop = "end_turn"
        return ParsedResponse(
            stop=stop, raw_stop_reason=raw, stop_details=response.get("stop_details"), assistant_content=content,
            tool_calls=calls, text="".join(b.get("text", "") for b in content if b.get("type") == "text"),
            thinking=[{"text": b.get("thinking", ""), "visibility": "summary" if b.get("thinking") else "none"}
                      for b in content if b.get("type") == "thinking"])

    def tool_result(self, call_id: str, content: str, is_error: bool) -> dict[str, Any]:
        return {"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": is_error}

    def cost(self, rates: dict[str, float], usage: dict[str, Any]) -> dict[str, Any]:
        return cost_of_anthropic_usage(rates, usage)

    def context_tokens(self, usage: dict[str, Any]) -> int:
        return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                "cache_creation_input_tokens"))


class OpenAIResponsesAdapter:
    """OpenAI Responses API (also used for OpenRouter's compatible endpoint).

    Stateless: store=false, the full history is in `input`, and reasoning items
    come back with encrypted_content so they can be passed back verbatim.
    """

    def __init__(self, provider: str = "openai"):
        self.provider = provider

    def render(self, req: NeutralRequest) -> dict[str, Any]:
        spec = req.spec
        items: list[Any] = [{"role": "user", "content": [{"type": "input_text", "text": req.wake_text}]}]
        for step in req.steps:
            items.extend(step.assistant_content)
            items.extend(step.tool_results)
            items.extend({"role": "user", "content": [{"type": "input_text", "text": n}]} for n in step.harness_notes)
        out: dict[str, Any] = {
            "model": spec.model_id,
            "instructions": req.system_text,
            "input": items,
            "tools": [{"type": "function", "name": t["name"], "description": t["description"],
                       "parameters": t["input_schema"], "strict": False} for t in req.tools],
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "max_output_tokens": spec.max_tokens,
        }
        reasoning: dict[str, Any] = {}
        if spec.effort is not None:
            reasoning["effort"] = spec.effort
        if spec.thinking_display == "summarized":
            reasoning["summary"] = "auto"
        if reasoning:
            out["reasoning"] = reasoning
        return out

    def parse(self, response: dict[str, Any]) -> ParsedResponse:
        output = response.get("output") or []
        calls, texts, thinking, refused = [], [], [], False
        for item in output:
            t = item.get("type")
            if t == "reasoning":
                summary = "\n".join(s.get("text", "") for s in item.get("summary") or [])
                thinking.append({"text": summary, "visibility": "summary" if summary else "none"})
            elif t == "message":
                for part in item.get("content") or []:
                    if part.get("type") == "output_text":
                        texts.append(part.get("text", ""))
                    elif part.get("type") == "refusal":
                        refused = True
                        texts.append(part.get("refusal", ""))
            elif t == "function_call":
                try:
                    args = json.loads(item.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                except ValueError:
                    args = {"__unparseable_arguments__": item.get("arguments")}  # rejected by validation
                calls.append(ToolCall(item["call_id"], item["name"], args))
        status = response.get("status")
        reason = (response.get("incomplete_details") or {}).get("reason")
        if refused or reason == "content_filter":
            stop = "refusal"
        elif status == "incomplete" and reason == "max_output_tokens":
            stop = "max_tokens"
        elif status == "completed":
            stop = "tool_use" if calls else "end_turn"
        else:
            stop = "other"
        return ParsedResponse(stop=stop, raw_stop_reason=f"{status}:{reason}" if reason else status,
                              stop_details=response.get("incomplete_details"), assistant_content=output,
                              tool_calls=calls, text="".join(texts), thinking=thinking)

    def tool_result(self, call_id: str, content: str, is_error: bool) -> dict[str, Any]:
        # The Responses API has no error flag on tool output, so errors are marked in the text.
        return {"type": "function_call_output", "call_id": call_id,
                "output": f"[error] {content}" if is_error else content}

    def cost(self, rates: dict[str, float], usage: dict[str, Any]) -> dict[str, Any]:
        return cost_of_openai_usage(rates, usage)

    def context_tokens(self, usage: dict[str, Any]) -> int:
        return usage.get("input_tokens") or 0  # includes cached tokens


ADAPTERS: dict[str, ProviderAdapter] = {"anthropic": AnthropicAdapter(), "openai": OpenAIResponsesAdapter("openai"),
                                        "openrouter": OpenAIResponsesAdapter("openrouter")}


def adapter_for(provider: str) -> ProviderAdapter:
    try:
        return ADAPTERS[provider]
    except KeyError:
        raise NotImplementedError(f"no adapter for provider {provider!r}") from None
