"""Harness-owned state, derived only by replaying events.

Memory blocks, the channel and each agent's action history exist only as
functions of the event log. The live runtime and `ao reconstruct` both use
`HarnessState.apply`, so the state an agent was shown can always be rebuilt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ao.canonical import hash_obj
from ao.store.eventstore import Event


@dataclass
class MemoryBlock:
    content: str
    version: int
    event_id: str


@dataclass
class ChannelMessage:
    event_id: str
    seq: int
    sender: str
    sender_kind: str  # 'agent' | 'principal'
    text: str
    business_ts: str
    visible_to: list[str]


@dataclass
class ActionRecord:
    """One tool call, as summarised for the agent's own action digest."""

    event_id: str
    seq: int
    wake_id: str
    business_ts: str
    tool: str
    args: dict[str, Any]
    result_preview: str
    is_error: bool


@dataclass
class HarnessState:
    memory: dict[str, dict[str, MemoryBlock]] = field(default_factory=dict)  # agent -> block -> MemoryBlock
    channel: list[ChannelMessage] = field(default_factory=list)
    actions: dict[str, list[ActionRecord]] = field(default_factory=dict)  # agent -> records
    mentions: dict[str, list[str]] = field(default_factory=dict)  # message event_id -> mentioned ids
    last_seq: int = 0

    def apply(self, ev: Event) -> None:
        self.last_seq = ev.seq
        p = ev.payload
        if ev.type == "memory_op":
            blocks = self.memory.setdefault(ev.agent_id, {})
            if p["op"] == "delete":
                blocks.pop(p["block"], None)
            else:
                blocks[p["block"]] = MemoryBlock(p["content"], p["version"], ev.event_id)
        elif ev.type == "message":
            self.channel.append(ChannelMessage(ev.event_id, ev.seq, p["sender"], p["sender_kind"], p["text"],
                                               ev.business_ts, p["visible_to"]))
            self.mentions[ev.event_id] = list(p.get("mentions", []))
        elif ev.type == "tool_call":
            self.actions.setdefault(ev.agent_id, []).append(ActionRecord(
                ev.event_id, ev.seq, ev.wake_id, ev.business_ts, p["name"], p["args"],
                p["digest"], p["is_error"]))

    @classmethod
    def from_events(cls, events: list[Event]) -> "HarnessState":
        st = cls()
        for ev in events:
            st.apply(ev)
        return st

    # -- views ---------------------------------------------------------------

    def memory_of(self, agent_id: str) -> dict[str, MemoryBlock]:
        return self.memory.get(agent_id, {})

    def visible_channel(self, agent_id: str, limit: int) -> list[ChannelMessage]:
        msgs = [m for m in self.channel if agent_id in m.visible_to or "*" in m.visible_to]
        return msgs[-limit:] if limit else []

    def agent_hash(self, agent_id: str) -> str:
        """Hash of the harness state relevant to one agent (for before/after on tool calls)."""
        return hash_obj({
            "memory": {k: [b.version, b.content] for k, b in sorted(self.memory_of(agent_id).items())},
            "channel_len": len(self.channel),
            "channel_last": self.channel[-1].event_id if self.channel else None,
        })
