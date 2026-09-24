"""search_history: search your own past tool results and messages, plus the shared work log.

Snippets from past web results are third-party text, so they come back inside
the fence again. Covers this run's events and the action digest carried over
from earlier runs.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.fence import fence
from ao.tools.registry import Tool, ToolOutcome

# Tools whose results the harness writes itself. Every other tool's result may carry third-party text
# (web pages, inbound email, files or contact names copied from the web), so its snippets are fenced.
HARNESS_WRITTEN = {"memory_view", "memory_write", "memory_replace", "post_message", "send_dm", "claim",
                   "renew_claim", "release_claim", "list_claims", "log_work", "update_work", "add_toolkit_item",
                   "sleep_until", "spawn_subagent", "review_subagent", "ask_alex", "propose_change", "review_item",
                   "send_email", "pay", "create_invoice"}
SNIPPET = 300


class HistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=200, description="Words to look for.")


def _snippet(text: str, words: list[str]) -> str:
    low = text.lower()
    pos = min((low.find(w) for w in words if w in low), default=0)
    start = max(0, pos - SNIPPET // 2)
    return ("…" if start else "") + text[start:start + SNIPPET] + ("…" if start + SNIPPET < len(text) else "")


async def search_history(args: HistoryArgs, ctx: Any) -> ToolOutcome:
    words = [w for w in args.query.lower().split() if len(w) > 1]
    hits: list[tuple[int, str]] = []
    for ev in ctx.own_events(["tool_call"]):
        p = ev.payload
        text = p["content"]
        score = sum(w in text.lower() for w in words)
        if score:
            snip = _snippet(text, words)
            if p["name"] not in HARNESS_WRITTEN:
                snip = fence(snip, source=f"your earlier {p['name']} result", event_id=ev.event_id)
            hits.append((score, f"[{ev.business_ts[:16]}] {p['name']} (event {ev.event_id}):\n{snip}"))
    for m in ctx.state.visible_channel(ctx.agent_id, 10_000) + ctx.state.visible_dms(ctx.agent_id, 10_000):
        score = sum(w in m.text.lower() for w in words)
        if score:
            hits.append((score, f"[{m.business_ts[:16]}] message from {m.sender} (event {m.event_id}):\n"
                                f"{_snippet(m.text, words)}"))
    for e in ctx.state.worklog.values():
        text = f"{e['title']}. {e['tried']} {e['result']}"
        score = sum(w in text.lower() for w in words)
        if score:
            hits.append((score, f"work log {e['entry_id']} [{e['status']}] by {e['author']}:\n{_snippet(text, words)}"))
    hits.sort(key=lambda h: -h[0])
    if not hits:
        return ToolOutcome("Nothing found.", digest="searched history: 0 hits")
    return ToolOutcome("\n\n".join(h for _, h in hits[:8]), digest=f"searched history: {min(len(hits), 8)} hits")


TOOLS = [Tool("search_history", "Search your own past tool results and messages, and the shared work log.",
              HistoryArgs, search_history)]
