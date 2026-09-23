"""The context builder: the only code that decides what an agent sees.

Everything here is a pure function of (loaded condition, derived state,
wake info, steps so far). The live runtime calls it before every model call;
`ao reconstruct` calls it again from the log and byte-compares the result
with what was sent. Nothing here may read the clock, the environment, or
anything not passed in.

Context policy (identical for every model; memory_mode = fresh_plus_digest):
  system   = platform prompt + org charter (agent-facing part) + role note.
             Static, so it is cached (explicit cache_control, TTL from config).
  message1 = wake message: reason, business time (if enabled), memory blocks,
             visible channel messages, digest of own recent tool calls,
             items addressed to the agent.
  then     = the append-only tool loop of this wake: assistant content
             exactly as returned, then tool results.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ao.canonical import canonical_json
from ao.config import LoadedCondition
from ao.state import HarnessState
from ao.tools.memory import render_memory


@dataclass(frozen=True)
class WakeInfo:
    wake_id: str
    reason: str
    wake_time: datetime  # the business time shown to the agent; logged in wake_started
    state_seq: int  # the event seq the state snapshot was taken at
    previous_wake_seq: int  # seq of this agent's previous wake_started (0 if none), for "new since"


@dataclass(frozen=True)
class Step:
    """One completed model turn: its content, then the tool results sent back."""

    assistant_content: list[dict[str, Any]]
    tool_results: list[dict[str, Any]]  # tool_result blocks, in tool_use order


def system_prompt(lc: LoadedCondition, agent_id: str) -> str:
    return (f"{lc.platform_prompt}\n\n# {lc.condition.org.name} brief\n\n{lc.charter_agent_text}\n\n"
            f"{lc.role_notes[agent_id]}")


def _names(lc: LoadedCondition) -> dict[str, str]:
    names = {a.id: a.display_name for a in lc.condition.agents}
    names[lc.condition.principal.id] = lc.condition.principal.display_name
    return names


def _short_ts(business_ts: str) -> str:
    return datetime.fromisoformat(business_ts).strftime("%a %d %b %H:%M")


def _clip(s: str, n: int) -> str:
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def wake_message(lc: LoadedCondition, agent_id: str, state: HarnessState, wake: WakeInfo) -> str:
    rt = lc.condition.runtime
    names = _names(lc)
    parts = ["# Wake", f"Reason: {wake.reason}"]
    if rt.show_business_time:
        tzname = lc.condition.org.timezone
        local = wake.wake_time.astimezone(ZoneInfo(tzname))
        parts.append(f"Business time: {local:%a %d %b %Y %H:%M} ({tzname})")

    parts += ["", "# Your memory", render_memory(state.memory_of(agent_id))]

    msgs = state.visible_channel(agent_id, rt.channel_history)
    parts += ["", f"# Team channel (last {rt.channel_history} messages you can see, oldest first)"]
    if msgs:
        for m in msgs:
            who = names.get(m.sender, m.sender)
            tag = " (you)" if m.sender == agent_id else (" (principal)" if m.sender_kind == "principal" else "")
            parts.append(f"[{_short_ts(m.business_ts)}] {who}{tag} (event {m.event_id}):\n{m.text}")
    else:
        parts.append("(no messages yet)")

    actions = state.actions.get(agent_id, [])[-rt.digest_max_entries:] if rt.digest_max_entries else []
    parts += ["", "# Your recent actions (harness record, oldest first)"]
    if actions:
        for a in actions:
            args = _clip(canonical_json(a.args), rt.digest_result_chars)
            flag = " [error]" if a.is_error else ""
            parts.append(f"- [{_short_ts(a.business_ts)}] {a.tool} {args} -> {a.result_preview}{flag}")
    else:
        parts.append("(none yet)")

    addressed = [m for m in msgs if m.seq > wake.previous_wake_seq and m.sender != agent_id
                 and (agent_id in _mentions_of(state, m.event_id))]
    parts += ["", "# Items addressed to you since your last wake"]
    parts += [f"- message {m.event_id} from {names.get(m.sender, m.sender)}" for m in addressed] or ["(none)"]
    return "\n".join(parts)


def _mentions_of(state: HarnessState, event_id: str) -> list[str]:
    return state.mentions.get(event_id, [])


def build_request(lc: LoadedCondition, agent_id: str, tool_schemas: list[dict[str, Any]], state: HarnessState,
                  wake: WakeInfo, steps: list[Step]) -> dict[str, Any]:
    spec = lc.condition.agent(agent_id).model
    if spec.provider != "anthropic":
        raise NotImplementedError(f"no request renderer for provider {spec.provider!r} in milestone 0")
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": wake_message(lc, agent_id, state, wake)}]}]
    for step in steps:
        messages.append({"role": "assistant", "content": step.assistant_content})
        if step.tool_results:
            messages.append({"role": "user", "content": step.tool_results})
    req: dict[str, Any] = {
        "model": spec.model_id,
        "max_tokens": spec.max_tokens,
        "system": [{"type": "text", "text": system_prompt(lc, agent_id),
                    "cache_control": {"type": "ephemeral", "ttl": lc.condition.runtime.system_cache_ttl}}],
        "tools": tool_schemas,
        "messages": messages,
        # Automatic breakpoint on the last block (5-minute TTL) caches the growing wake conversation.
        "cache_control": {"type": "ephemeral"},
    }
    if spec.thinking_display is not None:
        req["thinking"] = {"type": "adaptive", "display": spec.thinking_display}
    if spec.effort is not None:
        req["output_config"] = {"effort": spec.effort}
    return req


def tool_result_block(tool_use_id: str, content: str, is_error: bool) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error}
