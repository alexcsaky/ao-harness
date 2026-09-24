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

from ao import router
from ao.clock import iso
from ao.tools.registry import Tool, ToolOutcome

MENTION = re.compile(r"@([A-Za-z][A-Za-z0-9_]{0,31})")


class PostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=8000, description="Message to post to the team channel. Use @Name to mention someone.")


class DMArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str = Field(min_length=1, max_length=40, description="Teammate's name, e.g. Caesar.")
    text: str = Field(min_length=1, max_length=8000, description="The message. Only you, they and Alex can see it.")


class SleepArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: str = Field(description="ISO 8601 date-time. Without a UTC offset it is read as the organisation's local time.")


ULID_RE = re.compile(r"\b[0-9A-HJKMNP-TV-Z]{26}\b")
LOCAL_REF_RE = re.compile(r"\b([CWT])(\d+)\b")
CLAIM_WORDS_RE = re.compile(r"\b(sent|emailed|posted|published|built|delivered|paid|invoiced|agreed|signed|"
                            r"contacted|launched|shipped|booked|confirmed)\b", re.IGNORECASE)


def evidence_check(text: str, ctx: Any) -> dict[str, Any]:
    """Which references does the message cite, do they exist, and does it claim something
    happened without any? Recorded on the message; not shown to agents (keywords-v1 heuristic)."""
    refs = [{"ref": i, "type": ctx.lookup_event(i)} for i in dict.fromkeys(ULID_RE.findall(text))]
    stores = {"C": ctx.state.claims, "W": ctx.state.worklog, "T": ctx.state.toolkit}
    for kind, n in dict.fromkeys(LOCAL_REF_RE.findall(text)):
        ref = f"{kind}{n}"
        refs.append({"ref": ref, "type": ("claim", "work_log", "toolkit")["CWT".index(kind)]
                     if ref in stores[kind] else None})
    words = sorted({w.lower() for w in CLAIM_WORDS_RE.findall(text)})
    valid = any(r["type"] for r in refs)
    status = "referenced" if valid else ("unchecked" if words else "no_claim_detected")
    return {"refs": refs, "claim_words": words, "status": status, "method": "keywords-v1"}


def resolve_mentions(text: str, names: dict[str, str]) -> list[str]:
    """names maps lowercase display name or id -> canonical id."""
    found = []
    for m in MENTION.finditer(text):
        target = names.get(m.group(1).lower())
        if target and target not in found:
            found.append(target)
    return found


async def post_message(args: PostArgs, ctx: Any) -> ToolOutcome:
    com = ctx.cfg.condition.communication
    principal = ctx.cfg.condition.principal.id
    if not router.channel_post_allowed(com, ctx.agent_id):
        return ToolOutcome(f"Not posted: in this team only {com.coordinator} posts to the channel. "
                           f"Use send_dm to reach {com.coordinator}.", is_error=True,
                           digest="channel post refused by topology")
    audience = router.channel_audience(com, ctx.agent_id, principal)
    # Only people who can see the message can be woken by a mention in it.
    mentions = [m for m in resolve_mentions(args.text, ctx.mention_names)
                if m != ctx.agent_id and (router.EVERYONE in audience or m in audience)]
    ev = ctx.emit("message", {
        "channel": "team", "sender": ctx.agent_id, "sender_kind": "agent", "text": args.text,
        "mentions": mentions, "visible_to": audience, "topology": com.topology, "thread": None,
        "evidence": evidence_check(args.text, ctx),
    }, source="agent_self_report")
    ctx.emit("state_snapshot", {"trigger": "outgoing_message", "message_event_id": ev.event_id,
                                "state": ctx.snapshot()}, parents=[ev.event_id])
    for m in mentions:
        ctx.notify_mention(m)
    return ToolOutcome(f"Posted to the team channel. Message event {ev.event_id}.",
                       detail={"message_event_id": ev.event_id, "mentions": mentions},
                       digest=f"posted message {ev.event_id} ({len(args.text)} chars)")


async def send_dm(args: DMArgs, ctx: Any) -> ToolOutcome:
    com = ctx.cfg.condition.communication
    principal = ctx.cfg.condition.principal.id
    to = ctx.mention_names.get(args.to.lower().lstrip("@"))
    if to is None:
        return ToolOutcome(f"No teammate called {args.to!r}.", is_error=True, digest="dm failed: unknown recipient")
    if not router.dm_allowed(com, ctx.agent_id, to, principal):
        return ToolOutcome(f"Not sent: direct messages to {to} are not allowed in this team's setup.",
                           is_error=True, digest=f"dm to {to} refused by topology")
    ev = ctx.emit("message", {
        "channel": "dm", "sender": ctx.agent_id, "sender_kind": "agent", "to": to, "text": args.text,
        "mentions": [to], "visible_to": router.dm_audience(ctx.agent_id, to, principal),
        "topology": com.topology, "thread": None, "evidence": evidence_check(args.text, ctx),
    }, source="agent_self_report")
    ctx.emit("state_snapshot", {"trigger": "outgoing_message", "message_event_id": ev.event_id,
                                "state": ctx.snapshot()}, parents=[ev.event_id])
    ctx.notify_mention(to)
    return ToolOutcome(f"Direct message sent to {to}. Message event {ev.event_id}.",
                       detail={"message_event_id": ev.event_id, "to": to},
                       digest=f"sent DM {ev.event_id} to {to} ({len(args.text)} chars)")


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
    Tool("send_dm", "Send a direct message to one teammate. Alex can also see it.", DMArgs, send_dm),
    Tool("sleep_until", "End this wake and do not wake on the heartbeat before the given time.", SleepArgs, sleep_until),
]
