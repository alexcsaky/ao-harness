"""job_codex: hand a bounded coding task in a client job to OpenAI's Codex CLI (M3).

Brief section 7: "For jobs above a size threshold, the owner calls a coding tool (Claude Code or Codex) running
inside the job's container. That tool's prompts are not ours, so its run is logged as a tool call with its own
full trace attached." Settings:
  - a fresh container per run (image with a pinned Codex CLI) sharing only the job's workspace;
  - `codex exec --json --ephemeral --ignore-user-config --ignore-rules`, a clean CODEX_HOME, the model pinned in
    the condition, sandboxed to the workspace;
  - no real key in the container: the proxy injects it for this container only (it holds the run's secret);
  - worst-case budget reserved up front (outside.codex.max_usd), settled from the usage Codex reports;
  - the whole JSONL event stream is stored and attached to the tool call, labelled as prompts not ours.
What the agent sees is Codex's final message and the list of files that changed, fenced (it was produced from
workspace content and a model we do not prompt).
"""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.budget import BudgetExceeded, cost_of_openai_usage, model_rates
from ao.tools.fence import fence
from ao.tools.jobs import JOB_ID, _mine, _need_containers, record_workspace, restore_workspace, workspace_of
from ao.tools.registry import Tool, ToolOutcome


class CodexArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID
    task: str = Field(min_length=20, max_length=8000, description="A bounded coding task with a checkable result.")


def codex_command(task: str, model: str) -> list[str]:
    # Asks Codex to hide the proxy settings (which carry this container's secret) from the commands it runs.
    # Seen live (codex-cli 0.156.1): it does not; they still appear. Not relied on: the proxy only honours the
    # secret from this container's own address, so a copied secret is useless elsewhere.
    policy = 'shell_environment_policy.exclude=["*PROXY*","*proxy*","CODEX_API_KEY","OPENAI_API_KEY"]'
    # CODEX_HOME must exist (Codex refuses to start otherwise); it is created empty for every run.
    # Sandbox: the job container is the sandbox (no route out, no keys, limits). Codex's own inner sandbox
    # (bubblewrap) cannot start inside it (seen live: "No permissions to create a new namespace"), so it is off.
    return ["sh", "-c", 'mkdir -p "$CODEX_HOME" && exec "$@"', "codex", "codex", "exec", "--json", "--ephemeral",
            "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--sandbox", "danger-full-access",
            "-c", policy, "-m", model, task]


def summarise_trace(stdout: str) -> dict[str, Any]:
    """Usage totals, the final agent message and any failure, from Codex's JSONL events."""
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    final, failed, n = "", None, 0
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        n += 1
        t = ev.get("type", "")
        if t == "turn.completed":
            for k in usage:
                usage[k] += int((ev.get("usage") or {}).get(k) or 0)
        elif t == "turn.failed":
            failed = str((ev.get("error") or {}).get("message") or ev)[:500]
        elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            final = ev["item"].get("text") or final
    return {"usage": usage, "final": final, "failed": failed, "events": n}


async def job_codex(args: CodexArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    codex = ctx.cfg.condition.outside.codex
    if codex is None:
        return ToolOutcome("Codex is not available in this setup.", is_error=True, digest="codex unavailable")
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    mgr = ctx.containers
    problem = await mgr.ensure_started()
    if problem:
        return ToolOutcome(f"Codex cannot run right now ({problem}).", is_error=True, digest="codex: containers unavailable")
    rates = model_rates(ctx.cfg.price_table, "openai", codex.model)
    try:
        res_budget = ctx.budget.reserve(agent_id=ctx.budget_agent_id or ctx.agent_id, wake_id=ctx.wake_id,
                                        kind=f"tool:codex/{codex.model}", usd=codex.max_usd,
                                        basis={"estimate": "outside.codex.max_usd (worst case per run)"})
    except BudgetExceeded as e:
        ctx.on_budget_exceeded(e)
        return ToolOutcome("Codex refused: budget cap reached.", is_error=True, digest="codex refused: budget")
    restore_workspace(ctx, job)
    n = sum(1 for e in ctx.own_events(["container_started"])
            if e.payload["name"].startswith(f"{args.job_id}-codex-")) + 1
    name = f"{args.job_id}-codex-{n}"
    before = dict(job.get("files") or {})
    t0 = time.monotonic()
    out = None
    try:
        cid = await mgr.container(name, agent=job["owner"], image=mgr.cfg.codex_image,
                                  workspace=workspace_of(ctx, args.job_id),
                                  codex={"max_usd": codex.max_usd, "rates": {k: rates[k] for k in ("input", "cache_read",
                                                                                                    "output")}})
        out = await mgr.exec(cid, codex_command(args.task, codex.model), timeout=codex.timeout_seconds)
    finally:
        await mgr.remove(name)  # revokes this container's proxy secret too
        if out is None:  # it failed before any result: money may have been spent, so keep the whole reservation
            ctx.budget.settle(res_budget, codex.max_usd, detail={"source": "no result; full reservation kept"})
    took = round(time.monotonic() - t0, 1)
    summary = summarise_trace(out.stdout)
    # Codex reports totals over many model calls. Counting reasoning tokens as output on top of output_tokens may
    # count them twice; that errs high, which is the safe side for the caps. The long-context surcharge is not
    # applied to the totals (it is per request).
    u = summary["usage"]
    cost = cost_of_openai_usage({k: v for k, v in rates.items() if not k.startswith("long_context")},
                                {"input_tokens": u["input_tokens"],
                                 "input_tokens_details": {"cached_tokens": u["cached_input_tokens"]},
                                 "output_tokens": u["output_tokens"] + u["reasoning_output_tokens"]})
    mgr.ingest_egress()
    metered = mgr.metered_usd(f"codex-{name}")
    reported = cost["usd"] if (u["input_tokens"] or u["output_tokens"]) else 0.0
    # The larger of what Codex reported and what the proxy metered. With neither (a timeout or crash before any
    # usage arrived), the whole reservation: money may still have been spent.
    spent = max(reported, metered) if (reported or metered) else codex.max_usd
    ctx.budget.settle(res_budget, spent, detail={"source": "max(codex usage, proxy metering)", "codex_reported": reported,
                                                 "proxy_metered": metered, **summary["usage"]})
    cost = {**cost, "usd": spent}
    trace_sha = ctx.put_blob(out.stdout.encode("utf-8"), "application/x-ndjson")
    after = record_workspace(ctx, args.job_id, f"codex {name}")
    changed = sorted(p for p in after if before.get(p, {}).get("sha256") != after[p]["sha256"])
    removed = sorted(set(before) - set(after))
    status = ("timed out" if out.timed_out else "failed: " + summary["failed"] if summary["failed"]
              else f"exit code {out.exit_code}")
    names = f"changed: {', '.join(changed) or 'none'}" + (f"; removed: {', '.join(removed)}" if removed else "")
    text = (f"Codex finished ({status}, {took}s, ${cost['usd']:.4f}).\n"
            + fence(f"Files {names}\n\n" + (summary["final"] or "(Codex gave no final message)"),
                    source=f"Codex output for job {args.job_id}"))
    return ToolOutcome(text, is_error=bool(out.timed_out or summary["failed"] or out.exit_code),
                       provider="codex", cost_usd=cost["usd"],
                       raw_blobs={"trace": trace_sha, "stderr": ctx.put_blob(out.stderr.encode(), "text/plain")},
                       detail={"container": name, "model": codex.model, "usage": summary["usage"], "events": summary["events"],
                               "exit_code": out.exit_code, "seconds": took, "changed": changed, "removed": removed,
                               "prompts_not_ours": True, "command": codex_command("<task>", codex.model)},
                       digest=f"codex in {args.job_id}: {status}, {len(changed)} file(s) changed")


TOOLS = [Tool("job_codex", "Hand a bounded coding task in one of your jobs to a coding agent (Codex) working in the "
                           "job's workspace. Use it for jobs too big to write yourself.", CodexArgs, job_codex)]
