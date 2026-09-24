"""Shared work log and toolkit.

Work log entries record what was tried, what happened, and whether the idea
was adopted or disproved, attributed to the author (and labelled as the
agent's self-report). Cited evidence event IDs are checked by the harness.
Toolkit items point teammates at reusable components (usually a file).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome

Status = Literal["open", "adopted", "disproved"]


def check_refs(ctx: Any, ids: list[str]) -> list[dict[str, Any]]:
    """For each cited event ID: does it exist, and what kind of event is it?"""
    return [{"event_id": i, "type": ctx.lookup_event(i)} for i in ids]


def _match(query: str, *fields: str) -> int:
    words = [w for w in query.lower().split() if len(w) > 1]
    text = " ".join(f or "" for f in fields).lower()
    return sum(1 for w in words if w in text)


class LogArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=160)
    tried: str = Field(min_length=3, max_length=3000, description="What you did.")
    result: str = Field(min_length=3, max_length=3000, description="What happened.")
    status: Status = Field(description="open, adopted (keep doing this) or disproved (don't repeat)")
    links: list[str] = Field(default_factory=list, max_length=20)
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=20,
                                          description="Event IDs that back this up, e.g. a message or tool call.")


class UpdateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry_id: str = Field(pattern=r"^W\d+$")
    status: Status
    note: str = Field(min_length=3, max_length=2000)


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=200)


class ToolkitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120)
    note: str = Field(min_length=3, max_length=2000, description="What it does and how to reuse it.")
    file: str | None = Field(default=None, max_length=300, description="Optional file, e.g. shared/owner-report.md")


async def log_work(args: LogArgs, ctx: Any) -> ToolOutcome:
    entry_id = f"W{len(ctx.state.worklog) + 1}"
    refs = check_refs(ctx, args.evidence_event_ids)
    ev = ctx.emit("work_logged", {"entry_id": entry_id, "title": args.title, "tried": args.tried,
                                  "result": args.result, "status": args.status, "links": args.links,
                                  "evidence": refs}, source="agent_self_report")
    missing = [r["event_id"] for r in refs if r["type"] is None]
    warn = f" Note: these evidence IDs were not found and are marked unchecked: {', '.join(missing)}." if missing else ""
    return ToolOutcome(f"Logged {entry_id}. Event {ev.event_id}.{warn}", detail={"entry_id": entry_id},
                       digest=f"logged {entry_id} ({args.status})")


async def update_work(args: UpdateArgs, ctx: Any) -> ToolOutcome:
    if args.entry_id not in ctx.state.worklog:
        return ToolOutcome(f"No work log entry {args.entry_id}.", is_error=True, digest="work update failed")
    ctx.emit("work_updated", {"entry_id": args.entry_id, "status": args.status, "note": args.note},
             source="agent_self_report")
    return ToolOutcome(f"Updated {args.entry_id} to {args.status}.", digest=f"updated {args.entry_id} ({args.status})")


async def search_work_log(args: SearchArgs, ctx: Any) -> ToolOutcome:
    names = {a.id: a.display_name for a in ctx.cfg.condition.agents}
    scored = sorted(((_match(args.query, e["title"], e["tried"], e["result"]), e) for e in ctx.state.worklog.values()),
                    key=lambda x: (-x[0], x[1]["entry_id"]))
    hits = [e for s, e in scored if s > 0][:10]
    if not hits:
        return ToolOutcome("No matching work log entries.", digest="searched work log: 0 hits")
    lines = [f"{e['entry_id']} [{e['status']}] {e['title']} ({names.get(e['author'], e['author'])})\n"
             f"  tried: {e['tried']}\n  result: {e['result']}" for e in hits]
    return ToolOutcome("\n".join(lines), digest=f"searched work log: {len(hits)} hits")


async def add_toolkit_item(args: ToolkitArgs, ctx: Any) -> ToolOutcome:
    if args.file and args.file not in ctx.state.files:
        return ToolOutcome(f"No file {args.file!r}. Write it first (e.g. write_file to shared/...).", is_error=True,
                           digest="toolkit add failed: no such file")
    item_id = f"T{len(ctx.state.toolkit) + 1}"
    ctx.emit("toolkit_added", {"item_id": item_id, "name": args.name, "note": args.note, "file": args.file},
             source="agent_self_report")
    return ToolOutcome(f"Added {item_id} to the toolkit.", digest=f"added toolkit {item_id}")


async def search_toolkit(args: SearchArgs, ctx: Any) -> ToolOutcome:
    hits = [t for t in ctx.state.toolkit.values() if _match(args.query, t["name"], t["note"]) > 0][:10]
    if not hits:
        return ToolOutcome("Nothing in the toolkit matches. Check before building, then add what you build.",
                           digest="searched toolkit: 0 hits")
    return ToolOutcome("\n".join(f"{t['item_id']} {t['name']}: {t['note']}" + (f" (file {t['file']})" if t["file"]
                                                                               else "") for t in hits),
                       digest=f"searched toolkit: {len(hits)} hits")


TOOLS = [
    Tool("log_work", "Add an entry to the shared work log: what you tried, what happened, and its status.",
         LogArgs, log_work),
    Tool("update_work", "Change a work log entry's status (open, adopted, disproved) with a note.", UpdateArgs,
         update_work),
    Tool("search_work_log", "Search the shared work log before starting something.", SearchArgs, search_work_log),
    Tool("add_toolkit_item", "Add a reusable component to the shared toolkit with a short note.", ToolkitArgs,
         add_toolkit_item),
    Tool("search_toolkit", "Search the shared toolkit before building something.", SearchArgs, search_toolkit),
]
