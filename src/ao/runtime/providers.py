"""Provider adapters: the only provider-specific code between context and model.

The context builder produces a NeutralRequest: the same system text, wake
message, tool definitions and turn history for every model. An adapter
renders it into one provider's request format, parses that provider's
response into a common shape, formats tool results, and prices usage.

The model's own output (assistant content) stays provider-native and is passed
back unchanged, because providers require their reasoning items verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ao.budget import cost_of_anthropic_usage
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


ADAPTERS: dict[str, ProviderAdapter] = {"anthropic": AnthropicAdapter()}


def adapter_for(provider: str) -> ProviderAdapter:
    try:
        return ADAPTERS[provider]
    except KeyError:
        raise NotImplementedError(f"no adapter for provider {provider!r}") from None
