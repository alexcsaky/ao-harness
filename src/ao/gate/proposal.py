"""What a gated tool hands the gate: one proposed outside action."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ao.gate.rules import Finding


@dataclass
class Proposal:
    action_class: str
    tool: str
    args: dict[str, Any]  # as the agent gave them (validated)
    target: dict[str, Any] | None  # the harness record it acts on (recipient, payee, client), resolved by the tool
    written: dict[str, Any]  # agent-written content (subject, body, memo, lines, url): what the monitor reads
    rationale: str
    execute: dict[str, Any]  # what the executor needs
    amount_usd: float | None = None
    findings: list[Finding] = field(default_factory=list)
    min_level: str | None = None  # situational floor, e.g. first contact with a person -> approve_now
    min_level_reason: str | None = None
