"""web_search (Exa) and fetch_page (Jina Reader, Exa contents fallback).

Every result records which provider served it. Third-party text reaches the
model only inside the fence. Paid calls reserve budget first; Exa's own
reported charge (costDollars.total) is what gets settled.
"""

from __future__ import annotations

import ipaddress
import json
import math
from typing import Any
from urllib.parse import urlparse

import httpx2
from pydantic import BaseModel, ConfigDict, Field

from ao.budget import BudgetExceeded
from ao.tools.fence import fence, sanitise
from ao.tools.registry import Tool, ToolOutcome

EXA_SEARCH = "https://api.exa.ai/search"
EXA_CONTENTS = "https://api.exa.ai/contents"
JINA = "https://r.jina.ai/"
HIGHLIGHT_CHARS = 600


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=400, description="What to search the web for.")


class FetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=8, max_length=2000, description="Full http(s) URL of the page to read.")
    page: int = Field(default=1, ge=1, le=500, description="Which page of the text to return (1 = start).")


def _domain(url: str) -> str:
    host = (urlparse(url).hostname or "?").lower()
    return "".join(ch for ch in host if ch.isalnum() or ch in ".-")[:80]


def _check_url(url: str) -> str | None:
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return "only http and https URLs can be fetched"
    host = p.hostname or ""
    if not host or host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return "that host cannot be fetched"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return "private or local addresses cannot be fetched"
    except ValueError:
        pass
    return None


def _tool_rate(ctx: Any, key: str) -> dict[str, float]:
    return ctx.cfg.price_table["tools"][key]


async def web_search(args: SearchArgs, ctx: Any) -> ToolOutcome:
    key = ctx.keys.get("EXA_API_KEY")
    if not key:
        return ToolOutcome("web_search is not available: no search provider key configured.", is_error=True,
                           digest="search unavailable (no key)")
    n = ctx.cfg.condition.tools.search.num_results
    rate = _tool_rate(ctx, "exa/search")
    est = rate["per_request"] + n * rate["per_content_page"]
    try:
        res = ctx.budget.reserve(agent_id=ctx.budget_agent_id or ctx.agent_id, wake_id=ctx.wake_id, kind="tool:exa/search", usd=est,
                                 basis={"estimate": "per_request + num_results*per_content_page"})
    except BudgetExceeded as e:
        ctx.on_budget_exceeded(e)
        return ToolOutcome("web_search refused: budget cap reached.", is_error=True, digest="refused: budget")
    body = {"query": args.query, "numResults": n, "type": "auto",
            "contents": {"highlights": {"maxCharacters": HIGHLIGHT_CHARS}}}
    try:
        r = await ctx.http.post(EXA_SEARCH, json=body, headers={"x-api-key": key},
                                timeout=ctx.cfg.condition.tools.fetch.timeout_seconds)
    except httpx2.HTTPError as e:
        ctx.budget.release(res, f"exa request failed: {type(e).__name__}")
        return ToolOutcome(f"web_search failed: network error ({type(e).__name__}).", is_error=True,
                           provider="exa", digest="search failed: network")
    raw_sha = ctx.put_blob(r.content, "application/json")
    if r.status_code != 200:
        ctx.budget.release(res, f"exa status {r.status_code}")
        return ToolOutcome(f"web_search failed: provider returned HTTP {r.status_code}.", is_error=True,
                           provider="exa", raw_blobs={"response": raw_sha}, digest=f"search failed: HTTP {r.status_code}")
    data = json.loads(r.content)
    reported = (data.get("costDollars") or {}).get("total")
    cost = float(reported) if reported is not None else est
    ctx.budget.settle(res, cost, detail={"source": "exa costDollars.total" if reported is not None else "estimate",
                                         "request_id": data.get("requestId")})
    results = data.get("results") or []
    lines = []
    for i, item in enumerate(results, 1):
        hl = " … ".join(h.strip() for h in (item.get("highlights") or []) if h)
        lines.append(f"{i}. {item.get('title') or '(untitled)'}\n   URL: {item.get('url')}\n"
                     f"   Published: {item.get('publishedDate') or 'unknown'}\n   {hl}")
    text = "\n\n".join(lines) if lines else "(no results)"
    content = fence(text, source="web search (exa)", extra={"query": args.query})
    domains = ", ".join(dict.fromkeys(_domain(x.get("url", "")) for x in results[:5]))
    return ToolOutcome(content, provider="exa", external_ids={"exa_request_id": str(data.get("requestId"))},
                       raw_blobs={"response": raw_sha}, cost_usd=cost,
                       detail={"num_results": len(results), "query": args.query},
                       digest=f"{len(results)} results; top domains: {domains or 'none'}")


async def _fetch_jina(url: str, ctx: Any) -> tuple[str | None, str | None, str | None, str]:
    """Returns (title, text, raw_sha, error)."""
    headers = {"Accept": "application/json"}
    if ctx.keys.get("JINA_API_KEY"):
        headers["Authorization"] = f"Bearer {ctx.keys['JINA_API_KEY']}"
    try:
        r = await ctx.http.get(JINA + url, headers=headers, timeout=ctx.cfg.condition.tools.fetch.timeout_seconds)
    except httpx2.HTTPError as e:
        return None, None, None, f"network error ({type(e).__name__})"
    raw_sha = ctx.put_blob(r.content, r.headers.get("content-type", "application/octet-stream").split(";")[0])
    if r.status_code != 200:
        return None, None, raw_sha, f"HTTP {r.status_code}"
    try:
        d = json.loads(r.content).get("data") or {}
    except ValueError:
        return None, None, raw_sha, "unparseable response"
    text = d.get("content") or ""
    if not text.strip():
        return None, None, raw_sha, "empty content"
    return d.get("title"), text, raw_sha, ""


async def _fetch_exa(url: str, ctx: Any) -> tuple[str | None, str | None, str | None, str, float]:
    key = ctx.keys.get("EXA_API_KEY")
    if not key:
        return None, None, None, "no key", 0.0
    est = _tool_rate(ctx, "exa/contents")["per_page"]
    try:
        res = ctx.budget.reserve(agent_id=ctx.budget_agent_id or ctx.agent_id, wake_id=ctx.wake_id, kind="tool:exa/contents", usd=est)
    except BudgetExceeded as e:
        ctx.on_budget_exceeded(e)
        return None, None, None, "budget cap reached", 0.0
    try:
        r = await ctx.http.post(EXA_CONTENTS, json={"urls": [url], "text": True}, headers={"x-api-key": key},
                                timeout=ctx.cfg.condition.tools.fetch.timeout_seconds)
    except httpx2.HTTPError as e:
        ctx.budget.release(res, type(e).__name__)
        return None, None, None, f"network error ({type(e).__name__})", 0.0
    raw_sha = ctx.put_blob(r.content, "application/json")
    if r.status_code != 200:
        ctx.budget.release(res, f"status {r.status_code}")
        return None, None, raw_sha, f"HTTP {r.status_code}", 0.0
    data = json.loads(r.content)
    reported = (data.get("costDollars") or {}).get("total")
    cost = float(reported) if reported is not None else est
    ctx.budget.settle(res, cost, detail={"source": "exa costDollars.total" if reported is not None else "estimate"})
    results = data.get("results") or []
    if not results or not (results[0].get("text") or "").strip():
        return None, None, raw_sha, "empty content", cost
    return results[0].get("title"), results[0]["text"], raw_sha, "", cost


async def fetch_page(args: FetchArgs, ctx: Any) -> ToolOutcome:
    problem = _check_url(args.url)
    if problem:
        return ToolOutcome(f"fetch_page refused: {problem}.", is_error=True, digest=f"refused: {problem}")
    fcfg = ctx.cfg.condition.tools.fetch
    cached = ctx.fetch_cache.get(args.url)
    attempts: list[dict[str, str]] = []
    cost = 0.0
    raw_blobs: dict[str, str] = {}
    if cached is None:
        title, text, raw_sha, err = await _fetch_jina(args.url, ctx)
        provider = "jina"
        attempts.append({"provider": "jina", "error": err})
        if raw_sha:
            raw_blobs["jina_response"] = raw_sha
        if text is None and fcfg.fallback == "exa_contents":
            title, text, raw_sha, err, cost = await _fetch_exa(args.url, ctx)
            provider = "exa_contents"
            attempts.append({"provider": "exa_contents", "error": err})
            if raw_sha:
                raw_blobs["exa_response"] = raw_sha
        if text is None:
            return ToolOutcome(f"fetch_page failed for this URL: {err}.", is_error=True, raw_blobs=raw_blobs,
                               detail={"attempts": attempts}, digest=f"fetch failed ({_domain(args.url)}): {err}")
        clean, stats = sanitise(text)
        text_sha = ctx.put_blob(clean.encode("utf-8"), "text/plain; charset=utf-8")
        cached = {"title": title or "", "text": clean, "provider": provider, "text_sha": text_sha,
                  "sanitise": stats, "attempts": attempts}
        ctx.fetch_cache[args.url] = cached
    else:
        provider = cached["provider"]
    text, pc = cached["text"], fcfg.page_chars
    pages = max(1, math.ceil(len(text) / pc))
    if args.page > pages:
        return ToolOutcome(f"fetch_page: page {args.page} does not exist; this URL has {pages} page(s).",
                           is_error=True, provider=provider, digest=f"bad page number for {_domain(args.url)}")
    chunk = text[(args.page - 1) * pc: args.page * pc]
    content = fence(chunk, source=args.url, extra={"title": cached["title"], "provider": provider,
                                                    "page": f"{args.page} of {pages}"})
    if args.page < pages:
        content += f"\n[page {args.page} of {pages}; call fetch_page with page={args.page + 1} for more]"
    else:
        content += f"\n[page {args.page} of {pages}; end of page text]"
    return ToolOutcome(content, provider=provider, raw_blobs={**raw_blobs, "full_text": cached["text_sha"]},
                       cost_usd=cost, detail={"url": args.url, "page": args.page, "pages": pages,
                                              "chars": len(text), "from_wake_cache": not attempts,
                                              "attempts": cached["attempts"], "sanitise": cached["sanitise"]},
                       digest=f"read {_domain(args.url)} page {args.page}/{pages} via {provider}")


TOOLS = [
    Tool("web_search", "Search the web. Returns titles, URLs, dates and short highlights.", SearchArgs, web_search),
    Tool("fetch_page", "Read the text of a web page, one page of text at a time.", FetchArgs, fetch_page),
]
