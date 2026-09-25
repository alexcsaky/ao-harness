"""OpenTelemetry GenAI traces (OTLP/JSON) from a run's events, for a self-hosted viewer such as Langfuse.

Written by hand (no OpenTelemetry SDK): the OTLP/JSON encoding of an ExportTraceServiceRequest
(opentelemetry-proto, JSON mapping: trace/span ids as lowercase hex, 64-bit integers and nanosecond times as
strings, enums as integers).

Semantic conventions: pinned to OpenTelemetry semantic-conventions v1.41.0, the last release that carried the
GenAI conventions before they moved to open-telemetry/semantic-conventions-genai (which has no release yet). All
GenAI conventions are "Development" status, so the version is recorded in every export (resource attribute
`ao.semconv.genai.version` and the schema URL).

Trace layout (one trace per run; ids are derived from event ids, so re-exporting gives identical ids):
  invoke_workflow <condition>               root, INTERNAL: from run_manifest to run_stopped
    invoke_agent <agent>                    one per wake, INTERNAL, gen_ai.conversation.id = wake id
      chat <model>                          one per model_call, CLIENT, content captured (opt-in attributes on)
      execute_tool <tool>                   one per tool_call, INTERNAL, arguments and result captured
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ao.export_msgs import input_messages, output_messages

SEMCONV_VERSION = "1.41.0"
SEMCONV_SCHEMA_URL = f"https://opentelemetry.io/schemas/{SEMCONV_VERSION}"
SCOPE_NAME = "ao.export_otel"
KIND_INTERNAL, KIND_CLIENT = 1, 3
STATUS_UNSET, STATUS_OK, STATUS_ERROR = 0, 1, 2


def trace_id(run_id: str) -> str:
    return hashlib.sha256(f"ao-trace:{run_id}".encode()).hexdigest()[:32]


def span_id(key: str) -> str:
    return hashlib.sha256(f"ao-span:{key}".encode()).hexdigest()[:16]


def _ns(ts: str) -> int:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return int(dt.timestamp()) * 1_000_000_000 + dt.microsecond * 1000


def _val(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [_val(x) for x in v]}}
    if isinstance(v, dict):
        return {"stringValue": json.dumps(v, ensure_ascii=False, sort_keys=True)}
    return {"stringValue": str(v)}


def _attrs(d: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"key": k, "value": _val(v)} for k, v in d.items() if v is not None]


def _json(v: Any) -> str:
    """Structured GenAI content serialised to a JSON string, as the convention says for spans."""
    return json.dumps(v, ensure_ascii=False)


def _span(sid: str, parent: str | None, tid: str, name: str, kind: int, start: int, end: int,
          attrs: dict[str, Any], status: int = STATUS_UNSET, message: str = "",
          events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"traceId": tid, "spanId": sid, "parentSpanId": parent or "", "name": name, "kind": kind,
                         "startTimeUnixNano": str(start), "endTimeUnixNano": str(max(end, start)),
                         "attributes": _attrs(attrs), "status": {"code": status, **({"message": message} if message else {})}}
    if events:
        s["events"] = events
    return s


def run_request(rd: Any) -> dict[str, Any]:
    """One ExportTraceServiceRequest (OTLP/JSON) for one run."""
    events, m, ids = rd.events, rd.manifest, rd.ids
    tid = trace_id(ids["run_id"])
    agents = m.get("agents") or {}
    first_ns = _ns(events[0].wall_ts) if events else 0
    last_ns = _ns(events[-1].wall_ts) if events else 0
    manifest_ev = next((e for e in events if e.type == "run_manifest"), None)
    root = span_id(manifest_ev.event_id if manifest_ev else ids["run_id"])
    stopped = next((e for e in events if e.type == "run_stopped"), None)
    spans = [_span(root, None, tid, f"invoke_workflow {ids['condition_id']}", KIND_INTERNAL, first_ns,
                   _ns(stopped.wall_ts) if stopped else last_ns,
                   {"gen_ai.operation.name": "invoke_workflow", "gen_ai.workflow.name": ids["condition_id"],
                    "ao.run_id": ids["run_id"], "ao.config_hash": m.get("config_hash"),
                    "ao.stopped_cleanly": stopped is not None})]

    wakes: dict[str, dict[str, Any]] = {}
    for e in events:
        if e.wake_id is None:
            continue
        w = wakes.setdefault(e.wake_id, {"started": None, "ended": None, "items": [], "incidents": [], "last": e})
        w["last"] = e
        if e.type == "wake_started":
            w["started"] = e
        elif e.type == "wake_ended":
            w["ended"] = e
        elif e.type in ("model_call", "tool_call"):
            w["items"].append(e)
        elif e.type in ("incident", "error"):
            w["incidents"].append(e)

    for wake_id, w in wakes.items():
        st = w["started"]
        if st is None:  # events logged under a wake id with no wake (should not happen): not a span
            continue
        end_ev = w["ended"] or w["last"]
        wp = st.payload
        end_p = w["ended"].payload if w["ended"] else {}
        wsid = span_id(st.event_id)
        w_start = _ns(st.wall_ts)
        uid = (agents.get(st.agent_id) or {}).get("agent_uid")
        provider = (m.get("models") or {}).get(st.agent_id, {}).get("provider") or _provider_of(w["items"])
        bad_end = end_p.get("reason") not in (None, "end_turn", "sleep_until", "wrap_up")
        wake_events = [{"timeUnixNano": str(_ns(i.wall_ts)), "name": f"ao.{i.type}",
                        "attributes": _attrs({"ao.kind": i.payload.get("kind"), "ao.event_id": i.event_id})}
                       for i in w["incidents"]]
        spans.append(_span(wsid, root, tid, f"invoke_agent {st.agent_id}", KIND_INTERNAL, w_start, _ns(end_ev.wall_ts), {
            "gen_ai.operation.name": "invoke_agent", "gen_ai.provider.name": provider,
            "gen_ai.agent.name": st.agent_id, "gen_ai.agent.id": uid, "gen_ai.conversation.id": wake_id,
            "gen_ai.request.model": wp.get("model"), "ao.incarnation": st.incarnation, "ao.wake.reason": wp.get("reason"),
            "ao.wake.end_reason": end_p.get("reason"), "ao.wake.steps": end_p.get("steps"),
            "ao.wake.model_cost_usd": end_p.get("model_cost_usd"), "ao.event_id": st.event_id,
            "ao.subagent_parent": (wp.get("subagent") or {}).get("parent")},
            status=STATUS_ERROR if bad_end else STATUS_UNSET, message=end_p.get("reason") if bad_end else "",
            events=wake_events))
        prev_end = w_start
        for e in w["items"]:
            end = max(_ns(e.wall_ts), w_start)
            if e.type == "model_call":
                start = max(end - int((e.payload.get("latency_ms") or 0) * 1_000_000), w_start)
                spans.append(_chat_span(rd, e, span_id(e.event_id), wsid, tid, start, end, wake_id))
            else:
                spans.append(_tool_span(e, span_id(e.event_id), wsid, tid, max(prev_end, w_start), end, wake_id))
            prev_end = end

    resource = {"service.name": "ao-harness", "service.version": (m.get("harness_git") or {}).get("sha"),
                "telemetry.sdk.name": "ao-harness-export", "telemetry.sdk.language": "python",
                "ao.semconv.genai.version": SEMCONV_VERSION, "ao.run_id": ids["run_id"],
                "ao.condition_id": ids["condition_id"], "ao.experiment_id": ids.get("experiment_id"),
                "ao.variant": ids.get("variant"), "ao.replicate": ids.get("replicate")}
    return {"resourceSpans": [{"resource": {"attributes": _attrs(resource)}, "schemaUrl": SEMCONV_SCHEMA_URL,
                               "scopeSpans": [{"scope": {"name": SCOPE_NAME, "version": SEMCONV_VERSION},
                                               "schemaUrl": SEMCONV_SCHEMA_URL, "spans": spans}]}]}


def _provider_of(items: list[Any]) -> str | None:
    return next((e.payload.get("provider") for e in items if e.type == "model_call"), None)


def _chat_span(rd: Any, e: Any, sid: str, parent: str, tid: str, start: int, end: int, wake_id: str) -> dict[str, Any]:
    p = e.payload
    tok = (p.get("cost") or {}).get("tokens") or {}
    usage = p.get("usage") or {}
    req = rd.blob_json(p.get("request_sha")) or {}
    resp = rd.blob_json(p.get("response_sha")) or {}
    system, inputs = input_messages(req) if req else ([], [])
    outputs = output_messages(resp) if resp else []
    in_tokens = sum(int(tok.get(k) or 0) for k in ("input", "cache_read", "cache_write_5m", "cache_write_1h"))
    if p.get("provider") != "anthropic" and usage.get("input_tokens") is not None:
        in_tokens = int(usage["input_tokens"])  # OpenAI's input_tokens already include cached tokens
    attrs = {
        "gen_ai.operation.name": "chat", "gen_ai.provider.name": p.get("provider"),
        "gen_ai.request.model": p.get("model"), "gen_ai.response.model": p.get("response_model"),
        "gen_ai.response.id": resp.get("id") or p.get("request_id"),
        "gen_ai.response.finish_reasons": [p.get("stop_reason")] if p.get("stop_reason") else None,
        "gen_ai.conversation.id": wake_id,
        "gen_ai.request.max_tokens": req.get("max_tokens", req.get("max_output_tokens")),
        "gen_ai.usage.input_tokens": in_tokens, "gen_ai.usage.output_tokens": tok.get("output"),
        "gen_ai.usage.cache_read.input_tokens": tok.get("cache_read"),
        "gen_ai.usage.cache_creation.input_tokens": (tok.get("cache_write_5m") or 0) + (tok.get("cache_write_1h") or 0),
        "gen_ai.usage.reasoning.output_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens"),
        "gen_ai.system_instructions": _json(system) if req else None,
        "gen_ai.input.messages": _json(inputs) if req else None,
        "gen_ai.output.messages": _json(outputs) if resp else None,
        "ao.cost_usd": (p.get("cost") or {}).get("usd"), "ao.step": p.get("step"), "ao.event_id": e.event_id,
        "ao.request_sha": p.get("request_sha"), "ao.response_sha": p.get("response_sha"),
        "ao.provider_request_id": p.get("request_id"),
    }
    err = p.get("stop") == "unparseable"
    return _span(sid, parent, tid, f"chat {p.get('model')}", KIND_CLIENT, start, end, attrs,
                 status=STATUS_ERROR if err else STATUS_UNSET, message="unparseable response" if err else "")


def _tool_span(e: Any, sid: str, parent: str, tid: str, start: int, end: int, wake_id: str) -> dict[str, Any]:
    p = e.payload
    attrs = {
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": p.get("name"),
        "gen_ai.tool.call.id": p.get("tool_use_id"), "gen_ai.tool.type": "function",
        "gen_ai.tool.call.arguments": _json(p.get("args") or {}),
        "gen_ai.tool.call.result": p.get("content") if not p.get("is_error") else None,
        "gen_ai.conversation.id": wake_id,
        "error.type": "tool_error" if p.get("is_error") else None,
        "ao.tool.error_message": p.get("content") if p.get("is_error") else None,
        "ao.tool.side_effect": p.get("side_effect"), "ao.tool.digest": p.get("digest"),
        "ao.cost_usd": p.get("cost_usd"), "ao.event_id": e.event_id,
    }
    return _span(sid, parent, tid, f"execute_tool {p.get('name')}", KIND_INTERNAL, start, end, attrs,
                 status=STATUS_ERROR if p.get("is_error") else STATUS_UNSET,
                 message="tool_error" if p.get("is_error") else "")


def write_otlp(runs: list[Any], out: Path) -> tuple[Path, list[dict[str, Any]]]:
    """traces.otlp.json: one ExportTraceServiceRequest holding every run's resourceSpans (one trace per run)."""
    reqs = [run_request(rd) for rd in runs]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "traces.otlp.json"
    path.write_text(json.dumps({"resourceSpans": [rs for r in reqs for rs in r["resourceSpans"]]}, ensure_ascii=False),
                    encoding="utf-8")
    return path, reqs


def post_otlp(reqs: list[dict[str, Any]], endpoint: str, *, headers: dict[str, str], http: Any = None) -> list[int]:
    """POST each run's request to an OTLP/HTTP JSON endpoint (e.g. Langfuse's /api/public/otel/v1/traces).
    Returns the HTTP statuses; raises if any request was not accepted."""
    import httpx2

    client = http or httpx2.Client(timeout=60)
    try:
        statuses = []
        for r in reqs:
            resp = client.post(endpoint, content=json.dumps(r, ensure_ascii=False).encode("utf-8"),
                               headers={"Content-Type": "application/json", **headers})
            statuses.append(resp.status_code)
            if resp.status_code >= 300:
                raise RuntimeError(f"collector refused the traces: HTTP {resp.status_code} {resp.text[:300]}")
        return statuses
    finally:
        if http is None:
            client.close()


def otel_markdown(version: str, schema_url: str) -> list[str]:
    return [
        "## OpenTelemetry GenAI traces (`--format otel`)",
        "",
        f"`traces.otlp.json` is an OTLP/JSON `ExportTraceServiceRequest`. Semantic conventions: OpenTelemetry "
        f"semantic-conventions **v{version}** GenAI spans (the last release that carried them before they moved to "
        f"`open-telemetry/semantic-conventions-genai`; all Development status). Recorded as resource attribute "
        f"`ao.semconv.genai.version` and schema URL `{schema_url}`. Content capture is on.",
        "",
        "- One trace per run: `traceId` = first 32 hex of sha256(`ao-trace:<run_id>`); `spanId` = first 16 hex of "
        "sha256(`ao-span:<event_id>`) of the event the span comes from. Re-exporting gives identical ids.",
        "- Root span `invoke_workflow <condition_id>` (INTERNAL; `gen_ai.operation.name`=`invoke_workflow`, "
        "`gen_ai.workflow.name`), from the first event to run_stopped.",
        "- One `invoke_agent <agent>` span per wake (INTERNAL, child of the root): `gen_ai.agent.name`, "
        "`gen_ai.agent.id` (the agent's permanent uid), `gen_ai.conversation.id` = wake id, `gen_ai.provider.name`, "
        "`gen_ai.request.model`, plus `ao.incarnation`, `ao.wake.reason`, `ao.wake.end_reason`, `ao.wake.steps`, "
        "`ao.wake.model_cost_usd`. Incidents in the wake are span events `ao.incident`. Status ERROR when the wake "
        "ended abnormally (budget_cap, step_limit, model_error, ...).",
        "- One `chat <model>` span per model call (CLIENT, child of its wake): `gen_ai.operation.name`=`chat`, "
        "`gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.id`, "
        "`gen_ai.response.finish_reasons` (the provider's raw stop reason), `gen_ai.request.max_tokens`, "
        "`gen_ai.usage.input_tokens` (all input tokens incl. cached), `gen_ai.usage.output_tokens`, "
        "`gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`, "
        "`gen_ai.usage.reasoning.output_tokens` (when reported), and content: `gen_ai.system_instructions`, "
        "`gen_ai.input.messages`, `gen_ai.output.messages` as JSON strings in the convention's message schema "
        "(role + parts: text, reasoning, tool_call, tool_call_response; output messages carry finish_reason). "
        "Also `ao.cost_usd`, `ao.request_sha`, `ao.response_sha`. Start = log time minus latency.",
        "- One `execute_tool <tool>` span per tool call (INTERNAL, child of its wake, after the model call that "
        "requested it): `gen_ai.tool.name`, `gen_ai.tool.call.id`, `gen_ai.tool.type`=`function`, "
        "`gen_ai.tool.call.arguments` (JSON), `gen_ai.tool.call.result`; on error `error.type`=`tool_error`, "
        "status ERROR and the message in `ao.tool.error_message`.",
        "- Not emitted: `gen_ai.tool.definitions` (large; the tool schemas are blobs named in the run manifest).",
        "- `--endpoint URL` POSTs each run's request to an OTLP/HTTP JSON endpoint, e.g. a local Langfuse at "
        "`http://localhost:3000/api/public/otel/v1/traces` with `--header Authorization=\"Basic <base64 pk:sk>\"`.",
    ]
