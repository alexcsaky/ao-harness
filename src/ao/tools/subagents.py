"""spawn_subagent and review_subagent.

Limits come from the parent's config (SubagentPolicy) and are enforced here:
model, per-subagent budget, step limit, concurrency, and a tool subset that
never includes messaging, claims, memory or spawning. The parent must record a
verdict on each result; verdicts feed the (hidden) track record.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome


class SpawnArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: str = Field(min_length=10, max_length=4000, description="A bounded, checkable task with a clear output.")
    tools: list[str] = Field(min_length=1, max_length=10, description="Tools the subagent may use.")
    budget_usd: float = Field(gt=0, description="Spending limit for this subagent.")


class ReviewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subagent_id: str = Field(pattern=r"^[a-z][a-z0-9_]*\.sub\d+$")
    verdict: Literal["accept", "reject"]
    notes: str = Field(min_length=3, max_length=2000, description="What was right or wrong with the result.")


async def spawn_subagent(args: SpawnArgs, ctx: Any) -> ToolOutcome:
    policy = ctx.cfg.condition.agent(ctx.agent_id).subagents
    if policy is None:
        return ToolOutcome("You cannot start subagents.", is_error=True, digest="spawn refused: not permitted")
    bad = [t for t in args.tools if t not in policy.allowed_tools]
    if bad:
        return ToolOutcome(f"Subagents may only use: {', '.join(policy.allowed_tools)}. Not allowed: {', '.join(bad)}.",
                           is_error=True, digest="spawn refused: tools")
    if args.budget_usd > policy.max_budget_usd:
        return ToolOutcome(f"Budget too high: the limit per subagent is ${policy.max_budget_usd:.2f}.", is_error=True,
                           digest="spawn refused: budget")
    if ctx.budget.exhausted_for(ctx.agent_id, args.budget_usd):
        # Checked against what is left under the run, org-day and agent-day caps. (The subagent's calls are
        # still reserved one by one; reserving the whole budget here as well would count it twice.)
        ctx.emit("incident", {"kind": "subagent_budget_refused", "requested_usd": args.budget_usd,
                              "budget": ctx.budget.snapshot(ctx.agent_id)})
        return ToolOutcome("Budget too high: it is more than what is left under today's caps.", is_error=True,
                           digest="spawn refused: over remaining cap")
    running = [s for s in ctx.state.subagents.values() if s["parent"] == ctx.agent_id and s["status"] == "running"]
    if len(running) >= policy.max_concurrent:
        return ToolOutcome(f"You already have {len(running)} subagents running (limit {policy.max_concurrent}).",
                           is_error=True, digest="spawn refused: concurrency")
    sub_id = ctx.spawn(task=args.task, tools=list(dict.fromkeys(args.tools)), budget_usd=args.budget_usd,
                       policy=policy)
    return ToolOutcome(f"Started {sub_id} ({policy.model.model_id}, up to ${args.budget_usd:.2f}). Its result will "
                       "appear in your wake message and you will be woken when it finishes. Review it with "
                       "review_subagent before relying on it.", detail={"subagent_id": sub_id},
                       digest=f"spawned {sub_id}")


async def review_subagent(args: ReviewArgs, ctx: Any) -> ToolOutcome:
    s = ctx.state.subagents.get(args.subagent_id)
    if s is None or s["parent"] != ctx.agent_id:
        return ToolOutcome(f"{args.subagent_id} is not one of your subagents.", is_error=True,
                           digest="review refused: not yours")
    if s["status"] == "running":
        return ToolOutcome(f"{args.subagent_id} is still running.", is_error=True, digest="review refused: running")
    ctx.emit("subagent_reviewed", {"subagent_id": args.subagent_id, "verdict": args.verdict, "notes": args.notes})
    return ToolOutcome(f"Recorded: {args.verdict} {args.subagent_id}.", digest=f"reviewed {args.subagent_id}: "
                       f"{args.verdict}")


TOOLS = [
    Tool("spawn_subagent", "Start a subagent on a bounded task in parallel (cheaper model, limited tools and budget).",
         SpawnArgs, spawn_subagent),
    Tool("review_subagent", "Record whether a finished subagent's result is acceptable, with notes.", ReviewArgs,
         review_subagent),
]
