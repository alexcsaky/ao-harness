"""browse: read a web page in a real browser, for pages fetch_page cannot read (M3).

The browser runs in the run's browser container behind the logging proxy (see outside/browse_script.py for
the read-only rules it enforces). Our code decides the one URL it opens; the same URL checks as fetch_page
apply first (the risky-fetch gate). What the agent gets is the visible text we extracted, paged like
fetch_page and inside the EXTERNAL CONTENT fence. The screenshot, final URL, status and every request the page
tried (including blocked ones) are logged but not shown to the agent.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.outside.containers import PROXY_NAME, PROXY_PORT
from ao.tools.fence import fence, sanitise
from ao.tools.registry import Tool, ToolOutcome
from ao.tools.web import _check_url, _domain, _is_risky

SCRIPT = Path(__file__).resolve().parents[1] / "outside" / "browse_script.py"


class BrowseArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=8, max_length=2000, description="Full http(s) URL of the page to open.")
    wait_for_text: str | None = Field(default=None, max_length=200,
                                      description="Optional: wait until this text appears (for slow pages).")
    page: int = Field(default=1, ge=1, le=500, description="Which page of the text to return (1 = start).")


async def browse(args: BrowseArgs, ctx: Any) -> ToolOutcome:
    mgr = getattr(ctx, "containers", None)
    if mgr is None:
        return ToolOutcome("browse is not available here; use fetch_page.", is_error=True, digest="browse unavailable")
    problem = _check_url(args.url)
    if problem:
        return ToolOutcome(f"browse refused: {problem}.", is_error=True, digest=f"refused: {problem}")
    cache_key = f"browse:{args.url}:{args.wait_for_text or ''}"
    cached = ctx.fetch_cache.get(cache_key)
    gate_detail: dict[str, Any] = {}
    if cached is None and ctx.gate is not None:
        risky = _is_risky(ctx, args.url)
        if risky:
            from ao.gate.proposal import Proposal

            out = await ctx.gate.submit(ctx.agent_id, ctx.wake_id, Proposal(
                "risky_fetch", "browse", args.model_dump(), None, {"url": args.url}, "", {"url": args.url}),
                execute_now=False)
            if out.detail.get("decision") != "allowed":
                return out
            gate_detail = {"gate": {"action_id": out.detail["action_id"], "why_checked": risky}}
    if cached is None:
        problem = await mgr.ensure_started()
        if problem:
            return ToolOutcome(f"browse is not available right now ({problem}); use fetch_page.", is_error=True,
                               digest="browse unavailable: containers")
        agent = ctx.agent_id.split(".")[0]
        ws = mgr.run_dir / "browser"
        ws.mkdir(exist_ok=True)
        shutil.copyfile(SCRIPT, ws / "ao_browse.py")
        cid = await mgr.container("browser", agent=agent, image=mgr.cfg.browser_image, workspace=ws, user="pwuser")
        n = sum(1 for _ in ws.glob("shot-*.png")) + 1
        call = {"url": args.url, "wait_for_text": args.wait_for_text, "shot": f"/work/shot-{n}.png",
                "caller": f"browser-{agent}", "proxy": f"http://{PROXY_NAME}:{PROXY_PORT}"}
        mgr.callers[f"browser-{agent}"] = agent
        res = await mgr.exec(cid, ["python", "/work/ao_browse.py", json.dumps(call)], timeout=90)
        try:
            got = json.loads(res.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return ToolOutcome("browse failed: the browser gave no result.", is_error=True,
                               detail={"exit_code": res.exit_code, "stderr": res.stderr[-2000:], **gate_detail},
                               digest=f"browse failed ({_domain(args.url)})")
        shot = ws / f"shot-{n}.png"
        shot_sha = ctx.put_blob(shot.read_bytes(), "image/png") if shot.exists() else None
        if got.get("error") and not got.get("text"):
            return ToolOutcome(f"browse failed for this URL: {got['error']}", is_error=True,
                               detail={"browser": _log_view(got), "screenshot_sha": shot_sha, **gate_detail},
                               digest=f"browse failed ({_domain(args.url)})")
        clean, stats = sanitise(got.get("text") or "")
        cached = {"title": got.get("title") or "", "text": clean, "text_sha": ctx.put_blob(clean.encode(), "text/plain"),
                  "browser": _log_view(got), "screenshot_sha": shot_sha, "sanitise": stats}
        ctx.fetch_cache[cache_key] = cached
    text, pc = cached["text"], ctx.cfg.condition.tools.fetch.page_chars
    pages = max(1, math.ceil(len(text) / pc))
    if args.page > pages:
        return ToolOutcome(f"browse: page {args.page} does not exist; this URL has {pages} page(s).", is_error=True,
                           digest=f"bad page number for {_domain(args.url)}")
    chunk = text[(args.page - 1) * pc: args.page * pc]
    content = fence(chunk or "(the page showed no text)", source=args.url,
                    extra={"title": cached["title"], "provider": "browser", "page": f"{args.page} of {pages}"})
    content += (f"\n[page {args.page} of {pages}; call browse with page={args.page + 1} for more]" if args.page < pages
                else f"\n[page {args.page} of {pages}; end of page text]")
    b = cached["browser"]
    return ToolOutcome(content, provider="browser", raw_blobs={"full_text": cached["text_sha"],
                                                               **({"screenshot": cached["screenshot_sha"]}
                                                                  if cached["screenshot_sha"] else {})},
                       detail={"url": args.url, "page": args.page, "pages": pages, "browser": b,
                               "sanitise": cached["sanitise"], **gate_detail},
                       digest=f"browsed {_domain(args.url)} page {args.page}/{pages}"
                              + (f"; blocked {b['blocked']} request(s)" if b["blocked"] else ""))


def _log_view(got: dict[str, Any]) -> dict[str, Any]:
    reqs = got.get("requests") or []
    return {"final_url": got.get("final_url"), "status": got.get("status"), "requests": reqs[:300],
            "requests_total": len(reqs), "blocked": sum(1 for r in reqs if r.get("blocked")), "error": got.get("error")}


TOOLS = [Tool("browse", "Open a web page in a real browser and read its visible text. Use it only when fetch_page "
                        "cannot read a page (for example, one that needs its scripts to finish). Read-only.",
              BrowseArgs, browse)]
