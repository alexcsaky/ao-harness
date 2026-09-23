"""Read-only operator interface (FastAPI + server-rendered HTML).

Opens each run's database in SQLite read-only mode, binds to 127.0.0.1 only,
and autoescapes everything (agent and web text may contain HTML). There are
no POST routes in milestone 0.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ao.cost import cost_report
from ao.store.eventstore import EventReader

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, sort_keys=True)
TEMPLATES.env.filters["short"] = lambda s, n=12: (s or "")[-n:]
TEMPLATES.env.filters["hm"] = lambda ts: datetime.fromisoformat(ts).strftime("%a %H:%M:%S") if ts else ""


def _open(runs_dir: Path, run_id: str) -> EventReader:
    if "/" in run_id or "\\" in run_id or run_id.startswith("."):
        raise HTTPException(404)
    d = runs_dir / run_id
    if not (d / "events.db").exists():
        raise HTTPException(404, "no such run")
    return EventReader(d)


def run_overview(r: EventReader) -> dict[str, Any]:
    manifest = next((e for e in r.events(types=["run_manifest"])), None)
    started = next((e for e in r.events(types=["run_started"])), None)
    stopped = next((e for e in r.events(types=["run_stopped"])), None)
    settles = r.events(types=["budget_settle"])
    totals = settles[-1].payload["totals"] if settles else None
    agents = []
    if manifest:
        for aid, m in manifest.payload["models"].items():
            evs = r.events(agent_id=aid, types=["wake_started", "wake_ended", "wake_scheduled"])
            last_start = next((e for e in reversed(evs) if e.type == "wake_started"), None)
            last_end = next((e for e in reversed(evs) if e.type == "wake_ended"), None)
            sched = next((e for e in reversed(evs) if e.type == "wake_scheduled"), None)
            awake = bool(last_start and (not last_end or last_end.seq < last_start.seq)) and not stopped
            agents.append({"id": aid, "model": f"{m['provider']}/{m['model_id']}", "awake": awake,
                           "wakes": sum(1 for e in evs if e.type == "wake_started"),
                           "next_wake": sched.payload["at"] if sched and not awake and not stopped else None,
                           "stop_reason": stopped.payload["stop_reasons"].get(aid) if stopped else None})
    flags = r.events(types=["incident", "error", "budget_block", "budget_warning", "schedule_gap"])
    return {"manifest": manifest.payload if manifest else None, "started": started, "stopped": stopped,
            "totals": totals, "agents": agents, "flags": flags,
            "channel": r.events(types=["message"]),
            "caps": manifest.payload["config"]["budget"] if manifest else None}


def create_app(runs_dir: Path, allowed_hosts: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="AO harness (read-only)", docs_url=None, redoc_url=None, openapi_url=None)
    # Reject other Host headers so a web page can't read run data via DNS rebinding.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or ["127.0.0.1", "localhost"])

    @app.get("/", response_class=HTMLResponse)
    def runs(request: Request):
        rows = []
        for d in sorted((p for p in runs_dir.glob("*") if (p / "events.db").exists()), reverse=True):
            r = EventReader(d)
            try:
                ov = run_overview(r)
                rows.append({"id": d.name, "condition": ov["manifest"]["condition_id"] if ov["manifest"] else "?",
                             "start": ov["started"].payload["start"] if ov["started"] else "",
                             "status": "stopped" if ov["stopped"] else "running",
                             "spent": ov["totals"]["run_spent_usd"] if ov["totals"] else 0.0})
            finally:
                r.close()
        return TEMPLATES.TemplateResponse(request, "runs.html", {"rows": rows})

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run(request: Request, run_id: str):
        r = _open(runs_dir, run_id)
        try:
            ov = run_overview(r)
            cost = cost_report(runs_dir / run_id)
        finally:
            r.close()
        return TEMPLATES.TemplateResponse(request, "run.html", {"run_id": run_id, "ov": ov, "cost": cost})

    @app.get("/runs/{run_id}/events", response_class=HTMLResponse)
    def timeline(request: Request, run_id: str, type: str | None = None, agent: str | None = None,
                 wake: str | None = None):
        r = _open(runs_dir, run_id)
        try:
            evs = r.events(types=[type] if type else None, agent_id=agent or None, wake_id=wake or None)
            all_types = sorted({e.type for e in r.events()})
        finally:
            r.close()
        return TEMPLATES.TemplateResponse(request, "events.html", {"run_id": run_id, "events": evs,
                                                                    "types": all_types, "f_type": type,
                                                                    "f_agent": agent, "f_wake": wake})

    @app.get("/runs/{run_id}/events/{seq}", response_class=HTMLResponse)
    def event(request: Request, run_id: str, seq: int):
        r = _open(runs_dir, run_id)
        try:
            evs = r.events(upto_seq=seq)
            if not evs or evs[-1].seq != seq:
                raise HTTPException(404)
            ev = evs[-1]
            request_json = response_json = None
            if ev.type == "model_call":
                request_json = r.get_blob_json(ev.payload["request_sha"])
                response_json = r.get_blob_json(ev.payload["response_sha"])
        finally:
            r.close()
        return TEMPLATES.TemplateResponse(request, "event.html", {"run_id": run_id, "ev": ev,
                                                                   "req": request_json, "resp": response_json})

    @app.get("/runs/{run_id}/transcript", response_class=PlainTextResponse)
    def transcript(run_id: str):
        _open(runs_dir, run_id).close()
        p = runs_dir / run_id / "transcript.md"
        if not p.exists():
            return PlainTextResponse("No transcript yet. Run: uv run ao reconstruct runs/" + run_id, status_code=404)
        return PlainTextResponse(p.read_text(encoding="utf-8"))

    return app
