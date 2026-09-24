"""Communication router: decides who can send what to whom, and who sees it.

Every message between agents goes through `channel_audience` or
`dm_allowed`; nothing else can put another agent's words into a context.
The principal (Alex) always sees everything.
"""

from __future__ import annotations

from ao.config import Communication

EVERYONE = "*"


def channel_post_allowed(com: Communication, sender: str) -> bool:
    return com.topology != "broadcast" or sender == com.coordinator


def channel_audience(com: Communication, sender: str, principal: str) -> list[str]:
    """visible_to for a team-channel post."""
    if com.topology == "open_channel" or sender == principal:
        return [EVERYONE]
    if com.topology in ("hub_and_spoke", "broadcast"):
        return [EVERYONE] if sender == com.coordinator else sorted({sender, com.coordinator, principal})
    return sorted({sender, principal, *com.adjacency.get(sender, [])})  # custom


def dm_allowed(com: Communication, sender: str, to: str, principal: str) -> bool:
    if not com.dm_enabled or sender == to:
        return False
    if principal in (sender, to):
        return True
    if com.topology == "open_channel":
        return True
    if com.topology in ("hub_and_spoke", "broadcast"):
        return com.coordinator in (sender, to)
    return to in com.adjacency.get(sender, [])  # custom


def dm_audience(sender: str, to: str, principal: str) -> list[str]:
    return sorted({sender, to, principal})
