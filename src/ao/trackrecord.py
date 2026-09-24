"""Per-agent track record, derived from review events (never stored in the raw log).

Counts, per author, how their reviewed items fared (item_reviewed, e.g. by
Cato) and how their subagents' results fared with them (subagent_reviewed).
Shown to Alex only.
"""

from __future__ import annotations

from typing import Any

from ao.store.eventstore import Event


def track_record(events: list[Event]) -> dict[str, dict[str, Any]]:
    rec: dict[str, dict[str, Any]] = {}

    def row(agent: str) -> dict[str, Any]:
        return rec.setdefault(agent, {"reviewed": 0, "passed": 0, "failed": 0, "subagents_accepted": 0,
                                      "subagents_rejected": 0})

    for e in events:
        if e.type == "item_reviewed" and e.payload.get("target_author"):
            r = row(e.payload["target_author"])
            r["reviewed"] += 1
            r["passed" if e.payload["verdict"] == "pass" else "failed"] += 1
        elif e.type == "subagent_reviewed":
            r = row(e.agent_id)
            r["subagents_accepted" if e.payload["verdict"] == "accept" else "subagents_rejected"] += 1
    for r in rec.values():
        r["pass_rate"] = round(r["passed"] / r["reviewed"], 3) if r["reviewed"] else None
    return rec
