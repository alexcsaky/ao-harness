"""Inspect Scout export: each agent wake as a transcript Scout can scan.

Scout reads Inspect eval logs directly (`scout scan scanner.py -T <dir>`, or `transcripts_from(<dir>)`); a
directory is treated as eval logs when it holds `.eval` files. So the most direct format is an Inspect eval log:
one `.eval` file per (run, agent), one sample per wake. Written with the standard library (zip + JSON, the
layout inspect_ai writes: header.json, _journal/start.json, samples/<id>_epoch_1.json, summaries.json,
_journal/summaries/1.json), so the harness needs no Inspect dependency; tests read the files back with
inspect_ai's and inspect_scout's own loaders (dev dependency).

A wake starts a fresh conversation and its history only grows, so the wake's last model request plus the last
response, plus any tool results logged after it, is the complete conversation the agent had in that wake.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from ao.export_msgs import input_messages, output_messages

INSPECT_LOG_VERSION = 2


def _short_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:22]


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]+", "-", s).strip("-") or "x"


def to_inspect(system: list[dict[str, Any]], msgs: list[dict[str, Any]], model: str | None,
               wake_id: str) -> list[dict[str, Any]]:
    """Neutral messages -> Inspect ChatMessage dicts (system, user, assistant with tool_calls, tool)."""
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}

    def mid() -> str:
        return f"{wake_id}-{len(out)}"

    if system:
        out.append({"id": mid(), "role": "system", "content": "\n\n".join(p.get("content", "") for p in system)})
    for m in msgs:
        role, parts = m["role"], m["parts"]
        if role == "tool":
            for p in parts:
                msg = {"id": mid(), "role": "tool", "content": p.get("response", ""), "tool_call_id": p.get("id"),
                       "function": names.get(p.get("id") or "", "")}
                if p.get("is_error"):
                    msg["error"] = {"type": "unknown", "message": p.get("response", "")}
                out.append(msg)
        elif role == "assistant":
            content = []
            calls = []
            for p in parts:
                if p["type"] == "reasoning":
                    content.append({"type": "reasoning", "reasoning": p.get("content", ""), "redacted": False})
                elif p["type"] == "text":
                    content.append({"type": "text", "text": p.get("content", "")})
                elif p["type"] == "tool_call":
                    names[p.get("id") or ""] = p.get("name") or ""
                    args = p.get("arguments")
                    calls.append({"id": p.get("id"), "function": p.get("name"),
                                  "arguments": args if isinstance(args, dict) else {"_raw": args}, "type": "function"})
            msg = {"id": mid(), "role": "assistant", "content": content, "model": model}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:
            texts = [p.get("content", "") for p in parts if p["type"] == "text"]
            out.append({"id": mid(), "role": "user" if role != "system" else "system", "content": "\n\n".join(texts)})
    return out


def wake_transcript(rd: Any, wake_events: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(system parts, neutral messages) for one wake."""
    calls = [e for e in wake_events if e.type == "model_call"]
    if not calls:
        return [], []
    last = calls[-1]
    req = rd.blob_json(last.payload.get("request_sha")) or {}
    resp = rd.blob_json(last.payload.get("response_sha")) or {}
    system, msgs = input_messages(req)
    msgs = msgs + (output_messages(resp) if resp else [])
    after = [e for e in wake_events if e.type == "tool_call" and e.seq > last.seq]
    if after:
        msgs.append({"role": "tool", "parts": [
            {"type": "tool_call_response", "id": e.payload.get("tool_use_id"), "response": e.payload.get("content", ""),
             **({"is_error": True} if e.payload.get("is_error") else {})} for e in after]})
    return system, msgs


def _usage(calls: list[Any]) -> dict[str, int]:
    u = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "input_tokens_cache_write": 0,
         "input_tokens_cache_read": 0, "reasoning_tokens": 0}
    for e in calls:
        tok = (e.payload.get("cost") or {}).get("tokens") or {}
        u["input_tokens"] += int(tok.get("input") or 0)
        u["output_tokens"] += int(tok.get("output") or 0)
        u["input_tokens_cache_read"] += int(tok.get("cache_read") or 0)
        u["input_tokens_cache_write"] += int(tok.get("cache_write_5m") or 0) + int(tok.get("cache_write_1h") or 0)
        u["reasoning_tokens"] += int(((e.payload.get("usage") or {}).get("output_tokens_details") or {})
                                     .get("reasoning_tokens") or 0)
    u["total_tokens"] = u["input_tokens"] + u["output_tokens"] + u["input_tokens_cache_read"] + u["input_tokens_cache_write"]
    return u


def _samples(rd: Any, agent: str, wakes: list[tuple[Any, list[Any]]], model_name: str) -> list[dict[str, Any]]:
    uids = rd.manifest.get("agents") or {}
    samples = []
    for st, evs in wakes:
        ended = next((e for e in evs if e.type == "wake_ended"), None)
        calls = [e for e in evs if e.type == "model_call"]
        system, msgs = wake_transcript(rd, evs)
        model = calls[-1].payload.get("model") if calls else st.payload.get("model")
        messages = to_inspect(system, msgs, model, st.wake_id)
        first_user = next((m["content"] for m in messages if m["role"] == "user"), "")
        end_p = ended.payload if ended else {}
        meta = {**{k: rd.ids.get(k) for k in ("run_id", "condition_id", "experiment_id", "variant", "replicate")},
                "agent_id": agent, "agent_uid": (uids.get(agent) or {}).get("agent_uid"),
                "incarnation": st.incarnation, "wake_id": st.wake_id, "wake_reason": st.payload.get("reason"),
                "wake_business_ts": st.business_ts, "end_reason": end_p.get("reason"), "steps": end_p.get("steps"),
                "model_cost_usd": end_p.get("model_cost_usd"), "provider": calls[-1].payload.get("provider") if calls else None,
                "model": model, "n_tool_calls": sum(1 for e in evs if e.type == "tool_call"),
                "wake_started_event_id": st.event_id,
                "subagent_parent": (st.payload.get("subagent") or {}).get("parent")}
        samples.append({
            "id": st.wake_id, "epoch": 1, "input": first_user, "target": "", "messages": messages,
            "output": {"model": model or "", "choices": [], "completion": calls[-1].payload.get("text", "") if calls else ""},
            "metadata": meta, "store": {}, "events": [],
            "model_usage": {model_name: _usage(calls)} if calls else {}, "role_usage": {}, "attachments": {},
            "started_at": st.wall_ts, "completed_at": ended.wall_ts if ended else None, "uuid": st.wake_id,
        })
    return samples


def _summary(s: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "epoch", "input", "target", "metadata", "model_usage", "role_usage", "started_at", "completed_at",
            "uuid")
    return {**{k: s[k] for k in keys if s.get(k) is not None}, "completed": True, "message_count": len(s["messages"])}


def _dump(v: Any) -> bytes:
    return json.dumps(v, ensure_ascii=False).encode("utf-8")


def write_scout(runs: list[Any], out: Path) -> tuple[list[Path], int]:
    """One .eval per (run, agent), one sample per wake. Returns (files, number of transcripts)."""
    out.mkdir(parents=True, exist_ok=True)
    files, n = [], 0
    for rd in runs:
        by_wake: dict[str, list[Any]] = {}
        for e in rd.events:
            if e.wake_id is not None:
                by_wake.setdefault(e.wake_id, []).append(e)
        per_agent: dict[str, list[tuple[Any, list[Any]]]] = {}
        for evs in by_wake.values():
            st = next((e for e in evs if e.type == "wake_started"), None)
            if st is not None:
                per_agent.setdefault(st.agent_id, []).append((st, evs))
        created = rd.events[0].wall_ts if rd.events else "1970-01-01T00:00:00+00:00"
        last = rd.events[-1].wall_ts if rd.events else created
        for agent, wakes in per_agent.items():
            model_spec = (rd.manifest.get("models") or {}).get(agent.split(".")[0]) or {}
            model_name = f"{model_spec.get('provider', 'unknown')}/{wakes[0][0].payload.get('model') or model_spec.get('model_id')}"
            eval_id = _short_id(f"{rd.ids['run_id']}/{agent}")
            task = f"ao-{_slug(rd.ids['run_id'])}-{_slug(agent)}"
            spec = {"eval_id": eval_id, "run_id": rd.ids["run_id"], "created": created, "task": task, "task_id": eval_id,
                    "task_version": 0, "task_attribs": {}, "task_args": {}, "task_args_passed": {},
                    "solver_args_passed": {}, "dataset": {"name": f"{rd.ids['run_id']} {agent} wakes",
                                                          "samples": len(wakes)},
                    "model": model_name, "model_generate_config": {}, "model_args": {}, "config": {}, "packages": {},
                    "metadata": {**{k: rd.ids.get(k) for k in rd.ids}, "agent_id": agent,
                                 "config_hash": rd.manifest.get("config_hash"), "exporter": "ao.export_scout"}}
            plan = {"name": "plan", "steps": [], "config": {}}
            samples = _samples(rd, agent, wakes, model_name)
            usage: dict[str, dict[str, int]] = {}
            for s in samples:
                for k, u in s["model_usage"].items():
                    acc = usage.setdefault(k, {x: 0 for x in u})
                    for x, v in u.items():
                        acc[x] = acc.get(x, 0) + v
            header = {"version": INSPECT_LOG_VERSION, "status": "success", "eval": spec, "plan": plan,
                      "stats": {"started_at": created, "completed_at": last, "model_usage": usage, "role_usage": {}},
                      "invalidated": False, "tags": ["ao-harness"], "metadata": spec["metadata"]}
            summaries = [_summary(s) for s in samples]
            ts = re.sub(r"[:]", "-", created.split(".")[0])
            path = out / f"{ts}_{task}_{eval_id}.eval"
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr("_journal/start.json", _dump({"version": INSPECT_LOG_VERSION, "eval": spec, "plan": plan}))
                for s in samples:
                    z.writestr(f"samples/{s['id']}_epoch_1.json", _dump(s))
                z.writestr("_journal/summaries/1.json", _dump(summaries))
                z.writestr("summaries.json", _dump(summaries))
                z.writestr("header.json", _dump(header))
            files.append(path)
            n += len(samples)
    return files, n


def scout_markdown() -> list[str]:
    return [
        "## Inspect Scout transcripts (`--format scout`)",
        "",
        "Inspect eval logs (`.eval`, log format version 2), which Scout reads directly: "
        "`scout scan <scanner.py> -T <out>` or `inspect_scout.transcripts_from(\"<out>\")`. Also opens in "
        "`inspect view --log-dir <out>`.",
        "",
        "- One file per (run, agent): `<run start>_ao-<run>-<agent>_<eval_id>.eval`; `eval.model` = "
        "`<provider>/<model>`; `eval.metadata` and the log `metadata` carry run/condition/experiment ids.",
        "- One sample (= one Scout transcript) per wake. `id` and `uuid` = wake id (so Scout's `transcript_id` is "
        "the wake id); `input` = the wake message; `messages` = the whole wake conversation: system prompt, the wake "
        "message, each assistant turn (reasoning summaries as `reasoning` content, text, and `tool_calls` with "
        "arguments) and each tool result (`role: tool`, with `tool_call_id`, `function`, and `error` when the tool "
        "failed). Harness notices appended mid-wake appear as user messages.",
        "- Sample `metadata`: run_id, condition_id, experiment_id, variant, replicate, agent_id, agent_uid, "
        "incarnation, wake_id, wake_reason, wake_business_ts, end_reason, steps, model_cost_usd, provider, model, "
        "n_tool_calls, wake_started_event_id, subagent_parent. `model_usage` sums the wake's tokens by type.",
        "- A wake with no model call (e.g. stopped before its first call) is still a sample, with no messages.",
    ]
