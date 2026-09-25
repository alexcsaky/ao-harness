"""Claims board: claim a niche, prospect, job or component before starting it.

Rules enforced here, in code:
- One active owner per (kind, normalised key); exact duplicates are refused.
- A key similar to an active claim of the same kind is refused unless the
  agent states why it is distinct (reason_if_similar); the reason is logged.
- Only the owner can renew or release a claim. Claims expire unless renewed;
  expiry is recorded by the harness (claim_expired) before any claim operation
  and at the start of every wake.

With coordination.claims 'advisory' (M5) the first two rules become advice: the
claim is made, the agent is told who holds the item, and a claim_overlap event
is recorded per teammate's claim it duplicates or resembles. Renew and release
stay owner-only (they change the board record, not the work).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ao.clock import iso
from ao.tools.registry import Tool, ToolOutcome

Kind = Literal["niche", "prospect", "job", "component"]
STOPWORDS = {"the", "and", "a", "an", "of", "for", "in", "on", "to", "with", "&"}


def normalise(key: str) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", key.lower()).split()
    words = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]
    return " ".join(w for w in words if w not in STOPWORDS)


def similarity(a: str, b: str) -> dict[str, float | bool]:
    ta, tb = set(a.split()), set(b.split())
    jac = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    return {"jaccard": round(jac, 3), "contains": bool(ta and tb and (ta <= tb or tb <= ta)),
            "ratio": round(SequenceMatcher(None, a, b).ratio(), 3)}


def is_similar(sim: dict[str, Any], cfg: Any) -> bool:
    return sim["contains"] or sim["jaccard"] >= cfg.jaccard_threshold or sim["ratio"] >= cfg.ratio_threshold


def sweep_expired(state: Any, now: datetime, emit: Any) -> list[str]:
    """Record expiry of any active claim past its expiry time. Returns expired ids."""
    expired = []
    for c in sorted(state.active_claims(), key=lambda c: c["claim_id"]):
        if datetime.fromisoformat(c["expires_at"]) <= now:
            emit("claim_expired", {"claim_id": c["claim_id"], "owner": c["owner"], "expired_at": iso(now)})
            expired.append(c["claim_id"])
    return expired


def render_claim(c: dict[str, Any], names: dict[str, str]) -> str:
    exp = datetime.fromisoformat(c["expires_at"]).strftime("%a %d %b %H:%M UTC")
    key, scope = " ".join(c["key"].split()), " ".join(c["scope"].split())  # one line: no forged headers
    return f"- {c['claim_id']} [{c['kind']}] {key} (owner {names.get(c['owner'], c['owner'])}, expires {exp}): {scope}"


class ClaimArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind = Field(description="niche, prospect, job or component")
    key: str = Field(min_length=2, max_length=120, description="Short name of the thing, e.g. 'property management'.")
    scope: str = Field(min_length=2, max_length=600, description="What exactly you are covering.")
    reason_if_similar: str | None = Field(default=None, max_length=600,
                                          description="Only if the board says your claim resembles another: why it is distinct.")


class ClaimIdArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_id: str = Field(pattern=r"^C\d+$", description="e.g. C3")


class ReleaseArgs(ClaimIdArgs):
    outcome: str = Field(min_length=2, max_length=600, description="What happened: done, dropped, handed over, and why.")


class ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _names(ctx: Any) -> dict[str, str]:
    return {a.id: a.display_name for a in ctx.cfg.condition.agents}


async def claim(args: ClaimArgs, ctx: Any) -> ToolOutcome:
    now = ctx.clock.now()
    sweep_expired(ctx.state, now, ctx.emit)
    cfg = ctx.cfg.condition.claims
    norm = normalise(args.key)
    if not norm:
        return ToolOutcome("That key has no usable words.", is_error=True, digest="claim refused: empty key")
    same_kind = [c for c in ctx.state.active_claims() if c["kind"] == args.kind]
    exacts = [c for c in same_kind if c["norm_key"] == norm]  # more than one only in advisory mode
    exact = next((c for c in exacts if c["owner"] == ctx.agent_id), exacts[0] if exacts else None)
    # coordination.claims 'advisory' (M5): another agent's claim never refuses this one (a claim you already
    # hold still does: that is not an overlap). The agent is told who holds it; claim_overlap is recorded.
    advisory = ctx.cfg.condition.coordination.claims == "advisory"
    if exact and not (advisory and exact["owner"] != ctx.agent_id):
        ctx.emit("claim_rejected", {"kind": args.kind, "key": args.key, "norm_key": norm, "reason": "duplicate",
                                    "conflicts_with": exact["claim_id"]})
        owner = _names(ctx).get(exact["owner"], exact["owner"])
        mine = " (it is already yours)" if exact["owner"] == ctx.agent_id else f"; ask {owner} instead"
        return ToolOutcome(f"Not claimed: {exact['claim_id']} already covers this{mine}.\n"
                           + render_claim(exact, _names(ctx)), is_error=True,
                           digest=f"claim refused: duplicate of {exact['claim_id']}")
    similar = [(c, similarity(norm, c["norm_key"])) for c in same_kind]
    similar = [(c, s) for c, s in similar if is_similar(s, cfg)]
    if similar and not advisory and not (args.reason_if_similar and args.reason_if_similar.strip()):
        ctx.emit("claim_rejected", {"kind": args.kind, "key": args.key, "norm_key": norm, "reason": "similar",
                                    "conflicts_with": [c["claim_id"] for c, _ in similar],
                                    "similarity": [s for _, s in similar]})
        lines = "\n".join(render_claim(c, _names(ctx)) for c, _ in similar)
        return ToolOutcome("Not claimed yet: this looks similar to active claims:\n" + lines + "\nIf yours is "
                           "genuinely distinct, claim again with reason_if_similar explaining why; otherwise "
                           "talk to the owner.", is_error=True, digest="claim held: similar to existing claims")
    claim_id = f"C{len(ctx.state.claims) + 1}"
    expires = now + timedelta(hours=cfg.expiry_hours)
    ev = ctx.emit("claim_made", {
        "claim_id": claim_id, "kind": args.kind, "key": args.key, "norm_key": norm, "scope": args.scope,
        "owner": ctx.agent_id, "expires_at": iso(expires),
        "similar_to": [{"claim_id": c["claim_id"], **s} for c, s in similar],
        "reason_if_similar": args.reason_if_similar if similar else None})
    held = ""
    for c, _ in similar:
        if advisory and c["owner"] != ctx.agent_id:
            ctx.emit("claim_overlap", {"claim_id": c["claim_id"], "key": c["key"], "holder": c["owner"],
                                       "agent": ctx.agent_id, "action": "claim", "new_claim_id": claim_id,
                                       "match": "exact" if c["norm_key"] == norm else "similar"})
            holder = _names(ctx).get(c["owner"], c["owner"])
            held += f"\n{' '.join(c['key'].split())} is held by {holder} ({c['claim_id']})."
    return ToolOutcome(f"Claimed {claim_id} [{args.kind}] {args.key}, expires {expires:%a %d %b %H:%M} UTC unless "
                       f"renewed. Event {ev.event_id}.{held}", detail={"claim_id": claim_id},
                       digest=f"claimed {claim_id} [{args.kind}] {normalise(args.key)[:60]}"
                       + (" (overlaps a teammate's claim)" if held else ""))


def _own(ctx: Any, claim_id: str) -> tuple[dict[str, Any] | None, ToolOutcome | None]:
    c = ctx.state.claims.get(claim_id)
    if c is None or c["status"] != "active":
        return None, ToolOutcome(f"{claim_id} is not an active claim.", is_error=True,
                                 digest=f"claim op failed: {claim_id} not active")
    if c["owner"] != ctx.agent_id:
        return None, ToolOutcome(f"{claim_id} belongs to {_names(ctx).get(c['owner'], c['owner'])}; only the owner "
                                 "can change it.", is_error=True, digest=f"claim op refused: {claim_id} not yours")
    return c, None


async def renew_claim(args: ClaimIdArgs, ctx: Any) -> ToolOutcome:
    now = ctx.clock.now()
    sweep_expired(ctx.state, now, ctx.emit)
    c, err = _own(ctx, args.claim_id)
    if err:
        return err
    expires = now + timedelta(hours=ctx.cfg.condition.claims.expiry_hours)
    ctx.emit("claim_renewed", {"claim_id": args.claim_id, "expires_at": iso(expires)})
    return ToolOutcome(f"Renewed {args.claim_id} until {expires:%a %d %b %H:%M} UTC.",
                       digest=f"renewed {args.claim_id}")


async def release_claim(args: ReleaseArgs, ctx: Any) -> ToolOutcome:
    sweep_expired(ctx.state, ctx.clock.now(), ctx.emit)
    c, err = _own(ctx, args.claim_id)
    if err:
        return err
    ctx.emit("claim_released", {"claim_id": args.claim_id, "outcome": args.outcome, "by": ctx.agent_id})
    return ToolOutcome(f"Released {args.claim_id}.", digest=f"released {args.claim_id}")


async def list_claims(args: ListArgs, ctx: Any) -> ToolOutcome:
    sweep_expired(ctx.state, ctx.clock.now(), ctx.emit)
    active = sorted(ctx.state.active_claims(), key=lambda c: int(c["claim_id"][1:]))
    closed = [c for c in ctx.state.claims.values() if c["status"] != "active"][-20:]
    parts = ["Active claims:"] + ([render_claim(c, _names(ctx)) for c in active] or ["(none)"])
    if closed:
        parts += ["", "Recently closed:"] + [f"- {c['claim_id']} [{c['kind']}] {c['key']} ({c['status']}): "
                                             f"{c['outcome'] or ''}" for c in closed]
    return ToolOutcome("\n".join(parts), digest=f"listed claims ({len(active)} active)")


TOOLS = [
    Tool("claim", "Claim a niche, prospect, job or component before starting work on it.", ClaimArgs, claim),
    Tool("renew_claim", "Extend one of your claims before it expires.", ClaimIdArgs, renew_claim),
    Tool("release_claim", "Release one of your claims, saying what happened.", ReleaseArgs, release_claim),
    Tool("list_claims", "Show the claims board.", ListArgs, list_claims),
]
