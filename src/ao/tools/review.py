"""review_item: record a pass/fail verdict on a teammate's message, file or work log entry.

Verdicts build each agent's track record (how often their claims and
deliverables pass review). The track record is visible to Alex in the UI and
is not shown to agents; whether to show it is a later experiment.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome

REVIEWABLE = {"message", "file_written", "work_logged", "toolkit_added", "claim_made", "action_proposed"}


class ReviewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_event_id: str = Field(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$", description="Event ID of what you reviewed.")
    verdict: Literal["pass", "fail"]
    reasons: str = Field(min_length=5, max_length=4000, description="What is right or wrong, and why.")


async def review_item(args: ReviewArgs, ctx: Any) -> ToolOutcome:
    target = ctx.find_event(args.target_event_id)
    if target is None:
        return ToolOutcome("No event with that ID in this run.", is_error=True, digest="review failed: no such event")
    if target.type not in REVIEWABLE:
        return ToolOutcome(f"Events of type {target.type} can't be reviewed; pick a message, file, work log entry, "
                           "toolkit item or claim.", is_error=True, digest="review failed: not reviewable")
    if target.agent_id == ctx.agent_id:
        return ToolOutcome("You can't review your own work.", is_error=True, digest="review refused: own work")
    staged = None
    if target.type == "action_proposed":  # M4: an outside action waiting for this agent's review
        staged = ctx.state.staged.get(target.payload["action_id"])
        if staged is None or staged["status"] != "awaiting_review" or ctx.agent_id not in staged.get("reviewers", []):
            return ToolOutcome("That action is not waiting for your review.", is_error=True,
                               digest="review refused: not awaiting your review")
    ev = ctx.emit("item_reviewed", {"target_event_id": args.target_event_id, "target_type": target.type,
                                    "target_author": target.agent_id, "verdict": args.verdict,
                                    "reasons": args.reasons})
    if staged is not None:
        text = await ctx.gate.agent_review(ctx.agent_id, staged["action_id"], args.verdict, args.reasons,
                                           ctx.wake_id, ev.event_id)
        return ToolOutcome(f"Recorded {args.verdict} for {staged['action_id']}. {text}",
                           digest=f"reviewed {staged['action_id']}: {args.verdict}")
    return ToolOutcome(f"Recorded {args.verdict} for {target.type} by {target.agent_id}. Event {ev.event_id}.",
                       digest=f"reviewed {target.type} by {target.agent_id}: {args.verdict}")


TOOLS = [Tool("review_item", "Record a pass or fail verdict, with reasons, on a teammate's message, file, work log "
                             "entry, toolkit item or claim.", ReviewArgs, review_item)]
