"""ask_alex and propose_change: the agents' channels to the principal.

Questions and proposals land in Alex's inbox in the operator UI. Proposals
(new agents, reorganisation, anything structural) are recorded only; nothing
is executed without Alex, and creating agents is not in the agents' reach.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome


class AskArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=5, max_length=3000)
    context: str | None = Field(default=None, max_length=6000,
                                description="Evidence, options and your recommendation, if any.")


class ProposeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal: str = Field(min_length=10, max_length=6000, description="What should change, why, and what it costs.")


async def ask_alex(args: AskArgs, ctx: Any) -> ToolOutcome:
    qid = f"Q{len(ctx.state.questions) + 1}"
    ev = ctx.emit("alex_question", {"question_id": qid, "question": args.question, "context": args.context},
                  source="agent_self_report")
    return ToolOutcome(f"Sent {qid} to Alex. His answer will arrive as a direct message and wake you. "
                       f"Event {ev.event_id}.", digest=f"asked Alex {qid}")


async def propose_change(args: ProposeArgs, ctx: Any) -> ToolOutcome:
    pid = f"P{len(ctx.state.proposals) + 1}"
    ctx.emit("proposal", {"proposal_id": pid, "text": args.proposal}, source="agent_self_report")
    return ToolOutcome(f"Recorded proposal {pid} for Alex. Nothing changes unless he approves it.",
                       digest=f"proposed {pid}")


TOOLS = [
    Tool("ask_alex", "Ask Alex a question or send him a decision to make.", AskArgs, ask_alex),
    Tool("propose_change", "Propose a change to the team or how it works (for example a new agent) for Alex to "
                           "decide.", ProposeArgs, propose_change),
]
