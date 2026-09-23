"""Agent-editable memory blocks: view, write, replace. Versioned.

The agent's memory is state derived from `memory_op` events, so every
version is in the log. Memory content is the agent's own writing and is
labelled agent_self_report.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome

BLOCK_NAME = r"^[a-z0-9][a-z0-9_-]{0,39}$"


class ViewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block: str = Field(pattern=BLOCK_NAME, description="Block name: lowercase letters, digits, - or _.")
    content: str = Field(description="Full new content of the block (replaces any existing content).")


class ReplaceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block: str = Field(pattern=BLOCK_NAME, description="Existing block name.")
    old_text: str = Field(min_length=1, description="Exact text to replace; must occur exactly once.")
    new_text: str = Field(description="Replacement text.")


def render_memory(blocks: dict[str, Any]) -> str:
    if not blocks:
        return "(no memory blocks yet)"
    return "\n\n".join(f'<memory block="{name}" version="{b.version}">\n{b.content}\n</memory>'
                       for name, b in sorted(blocks.items()))


def _limits(ctx: Any) -> tuple[int, int]:
    rt = ctx.cfg.condition.runtime
    return rt.memory_max_blocks, rt.memory_block_chars


def _commit(ctx: Any, op: str, block: str, content: str) -> ToolOutcome:
    blocks = ctx.state.memory_of(ctx.agent_id)
    version = blocks[block].version + 1 if block in blocks else 1
    ev = ctx.emit("memory_op", {"op": op, "block": block, "content": content, "version": version,
                                "chars": len(content)}, source="agent_self_report")
    return ToolOutcome(f"Saved memory block '{block}' (version {version}, {len(content)} chars). Event {ev.event_id}.",
                       detail={"memory_event_id": ev.event_id}, digest=f"{op} memory '{block}' v{version}")


async def memory_view(args: ViewArgs, ctx: Any) -> ToolOutcome:
    blocks = ctx.state.memory_of(ctx.agent_id)
    return ToolOutcome(render_memory(blocks), digest=f"viewed memory ({len(blocks)} blocks)")


async def memory_write(args: WriteArgs, ctx: Any) -> ToolOutcome:
    max_blocks, max_chars = _limits(ctx)
    blocks = ctx.state.memory_of(ctx.agent_id)
    if len(args.content) > max_chars:
        return ToolOutcome(f"Not saved: content is {len(args.content)} chars; the limit per block is {max_chars}.",
                           is_error=True, digest=f"memory write rejected: too long ({args.block})")
    if args.block not in blocks and len(blocks) >= max_blocks:
        return ToolOutcome(f"Not saved: you already have {max_blocks} blocks (the limit). Reuse or overwrite one.",
                           is_error=True, digest="memory write rejected: block limit")
    return _commit(ctx, "write", args.block, args.content)


async def memory_replace(args: ReplaceArgs, ctx: Any) -> ToolOutcome:
    _, max_chars = _limits(ctx)
    blocks = ctx.state.memory_of(ctx.agent_id)
    if args.block not in blocks:
        return ToolOutcome(f"No memory block named '{args.block}'.", is_error=True,
                           digest=f"memory replace failed: no block {args.block}")
    current = blocks[args.block].content
    n = current.count(args.old_text)
    if n != 1:
        return ToolOutcome(f"old_text occurs {n} times in '{args.block}'; it must occur exactly once.",
                           is_error=True, digest=f"memory replace failed: {n} matches")
    new = current.replace(args.old_text, args.new_text, 1)
    if len(new) > max_chars:
        return ToolOutcome(f"Not saved: result would be {len(new)} chars; the limit is {max_chars}.",
                           is_error=True, digest="memory replace rejected: too long")
    return _commit(ctx, "replace", args.block, new)


TOOLS = [
    Tool("memory_view", "Show all your memory blocks with their current versions.", ViewArgs, memory_view),
    Tool("memory_write", "Create a memory block or overwrite it with new full content.", WriteArgs, memory_write),
    Tool("memory_replace", "Replace one exact piece of text inside a memory block.", ReplaceArgs, memory_replace),
]
