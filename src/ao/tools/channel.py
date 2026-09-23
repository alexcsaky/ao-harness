"""post_message (team channel) and sleep_until.

A posted message is bound to the sender's identity by the harness (the
agent cannot choose a sender) and logged with who could see it. Every
outgoing message is followed by a state snapshot, so claims in it can later
be checked against the state at send time.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from ao.clock import iso
from ao.tools.registry import Tool, ToolOutcome

MENTION = re.compile(r"@([A-Za-z][A-Za-z0-9_]{0,31})")


class PostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=8000, description="Message to post to the team channel. Use @Name to mention someone.")


class SleepArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: str = Field(description="ISO 8601 date-time. Without a UTC offset it is read as the organisation's local time.")


def resolve_mentions(text: str, names: dict[str, str]) -> list[str]:
    """names maps lowercase display name or id -> canonical id."""
    found = []
    for m in MENTION.finditer(text):
        target = names.get(m.group(1).lower())
        if target and target not in found:
            found.append(target)
    return found


async def post_message(args: PostArgs, ctx: Any) -> ToolOutcome:
    mentions = resolve_mentions(args.text, ctx.mention_names)
    ev = ctx.emit("message", {
        "channel": "team", "sender": ctx.agent_id, "sender_kind": "agent", "text": args.text,
        "mentions": mentions, "visible_to": ["*"], "topology": ctx.cfg.condition.communication.topology,
        "thread": None,
    }, source="agent_self_report")
    ctx.emit("state_snapshot", {"trigger": "outgoing_message", "message_event_id": ev.event_id,
                                "state": ctx.snapshot()}, parents=[ev.event_id])
    for m in mentions:
        ctx.notify_mention(m)
    return ToolOutcome(f"Posted to the team channel. Message event {ev.event_id}.",
                       detail={"message_event_id": ev.event_id, "mentions": mentions},
                       digest=f"posted message {ev.event_id} ({len(args.text)} chars)")


async def sleep_until(args: SleepArgs, ctx: Any) -> ToolOutcome:
    tz = ZoneInfo(ctx.cfg.condition.org.timezone)
    try:
        when = datetime.fromisoformat(args.until)
    except ValueError:
        return ToolOutcome("Could not read 'until' as an ISO 8601 date-time, e.g. 2026-09-23T14:00.",
                           is_error=True, digest="sleep_until: bad time")
    if when.tzinfo is None:
        when = when.replace(tzinfo=tz)
    effective = ctx.set_sleep_until(when)
    local = effective.astimezone(tz)
    return ToolOutcome(
        f"This wake ends now. Your next scheduled wake will be no earlier than {local:%a %d %b %Y %H:%M} "
        f"({ctx.cfg.condition.org.timezone}). A mention can still wake you sooner.",
        ends_wake=True, detail={"requested": iso(when), "effective": iso(effective)},
        digest=f"slept until {local:%a %H:%M}")


TOOLS = [
    Tool("post_message", "Post a message to the team channel, visible to the whole team and Alex.", PostArgs, post_message),
    Tool("sleep_until", "End this wake and do not wake on the heartbeat before the given time.", SleepArgs, sleep_until),
]
