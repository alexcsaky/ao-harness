"""Reconstruct a run from its log alone and prove every request matches.

For every model_call event this re-derives the request with the same pure
context builder the live run used, from nothing but earlier events and the
run's own stored config files, and checks three hashes agree:

  re-derived request  ==  logged request blob  ==  bytes sent over the wire

If all three match for every call, every token each agent saw is accounted
for by the log. It also writes a readable transcript (transcript.md).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ao.canonical import canonical_bytes, canonical_json, hash_obj, sha256_hex
from ao.config import Condition, build_loaded
from ao.runtime.context import WakeInfo, build_request, neutral_request
from ao.runtime.providers import Step, adapter_for
from ao.state import HarnessState
from ao.store.eventstore import Event, EventReader
from ao.tools import registry_for


@dataclass
class CallCheck:
    seq: int
    event_id: str
    agent_id: str
    wake_id: str
    step: int
    rederived_matches_logged: bool
    logged_matches_wire: bool
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.rederived_matches_logged and self.logged_matches_wire


@dataclass
class ReconstructReport:
    config_hash_ok: bool = True
    code_drift: list[str] = field(default_factory=list)
    calls: list[CallCheck] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    transcript_path: Path | None = None

    @property
    def matched(self) -> int:
        return sum(c.ok for c in self.calls)

    @property
    def ok(self) -> bool:
        return self.config_hash_ok and not self.problems and self.matched == len(self.calls) and len(self.calls) > 0

    def summary(self) -> str:
        lines = [f"config hash:      {'OK' if self.config_hash_ok else 'MISMATCH'}",
                 f"code drift:       {'none' if not self.code_drift else '; '.join(self.code_drift)}"]
        lines.append(f"model calls:      {self.matched}/{len(self.calls)} matched "
                     "(re-derived == logged == wire)")
        for c in self.calls:
            mark = "OK " if c.ok else "BAD"
            lines.append(f"  {mark} seq {c.seq:>5}  {c.agent_id:<8} wake {c.wake_id[-6:]} step {c.step:>2}  "
                         f"rederived=logged:{c.rederived_matches_logged!s:<5} logged=wire:{c.logged_matches_wire!s:<5}"
                         f"{'  ' + c.note if c.note else ''}")
        lines += [f"  problem: {p}" for p in self.problems]
        if self.transcript_path:
            lines.append(f"transcript:       {self.transcript_path}")
        lines.append("RESULT:           " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(lines)


def _load_condition(reader: EventReader, manifest: dict[str, Any]) -> Any:
    cond = Condition.model_validate(manifest["config"])
    texts = {path: reader.get_blob(sha).decode("utf-8") for path, sha in manifest["file_blobs"].items()}
    return build_loaded(cond, texts, root=reader.run_dir, source_path=Path("<from run>"))


def reconstruct(run_dir: str | Path, *, write_transcript: bool = True) -> ReconstructReport:
    run_dir = Path(run_dir)
    rep = ReconstructReport()
    reader = EventReader(run_dir)
    try:
        events = reader.events()
        manifests = [e for e in events if e.type == "run_manifest"]
        if len(manifests) != 1:
            rep.problems.append(f"expected 1 run_manifest, found {len(manifests)}")
            return rep
        manifest = manifests[0].payload
        lc = _load_condition(reader, manifest)
        # Check the manifest against the config exactly as stored (not re-validated), so adding
        # config fields with defaults later never makes old runs look tampered with.
        stored_hash = hash_obj({"config": manifest["config"],
                                "files": {p: sha256_hex(reader.get_blob(s).decode("utf-8"))
                                          for p, s in manifest["file_blobs"].items()}})
        rep.config_hash_ok = stored_hash == manifest["config_hash"]

        from ao.runtime.context import system_prompt

        schemas: dict[str, list[dict]] = {}
        for a in lc.condition.agents:
            schemas[a.id] = registry_for(a.tools).schemas()
            if sha256_hex(system_prompt(lc, a.id)) != manifest["system_prompt_hashes"][a.id]:
                rep.code_drift.append(f"{a.id}: system prompt assembly differs from the run's")
            if hash_obj(schemas[a.id]) != manifest["tool_schema_hashes"][a.id]:
                rep.code_drift.append(f"{a.id}: tool schemas differ from the run's (code changed since)")
                # Use the schemas the run actually sent, so prompt checks remain meaningful.
                schemas[a.id] = reader.get_blob_json(manifest["tool_schema_blobs"][a.id])

        by_wake: dict[str, list[Event]] = {}
        for e in events:
            if e.wake_id:
                by_wake.setdefault(e.wake_id, []).append(e)

        transcript: list[str] = [f"# Transcript of run {manifest['run_id']}",
                                 f"Condition `{manifest['condition_id']}`, config hash `{manifest['config_hash'][:16]}`"]
        for e in events:
            if e.type != "wake_started":
                continue
            sub = e.payload.get("subagent")
            wake_schemas = registry_for(sub["tools"]).schemas() if sub else schemas[e.agent_id]
            _check_wake(reader, lc, events, e, by_wake[e.wake_id], wake_schemas, rep, transcript)
        if write_transcript:
            rep.transcript_path = run_dir / "transcript.md"
            rep.transcript_path.write_text("\n".join(transcript) + "\n", encoding="utf-8", newline="\n")
    finally:
        reader.close()
    return rep


def _check_wake(reader: EventReader, lc: Any, events: list[Event], started: Event, wake_events: list[Event],
                schemas: list[dict], rep: ReconstructReport, out: list[str]) -> None:
    p = started.payload
    info = WakeInfo(wake_id=started.wake_id, reason=p["reason"], wake_time=datetime.fromisoformat(p["wake_time"]),
                    state_seq=p["state_seq"], previous_wake_seq=p["previous_wake_seq"], subagent=p.get("subagent"))
    frozen = HarnessState.from_events(events[: p["state_seq"]])  # seq starts at 1
    agent = started.agent_id
    provider = p["subagent"]["model"]["provider"] if p.get("subagent") else lc.condition.agent(agent).model.provider
    adapter = adapter_for(provider)
    out += ["", f"## Wake {started.wake_id} — {agent}, {started.business_ts}, reason: {p['reason']}"]
    steps: list[Step] = []
    tool_calls = [e for e in wake_events if e.type == "tool_call"]
    for mc in (e for e in wake_events if e.type == "model_call"):
        mp = mc.payload
        req = build_request(lc, agent, schemas, frozen, info, steps)
        rederived = sha256_hex(canonical_bytes(req))
        logged_ok = rederived == mp["request_sha"]
        wire_bytes = reader.get_blob(mp["wire_shas"][-1])
        wire_ok = sha256_hex(canonical_json(json.loads(wire_bytes))) == mp["request_sha"] == mp["wire_canonical_sha"]
        note = ""
        if not logged_ok:
            note = _first_difference(req, reader.get_blob_json(mp["request_sha"]))
        rep.calls.append(CallCheck(mc.seq, mc.event_id, agent, started.wake_id, mp["step"], logged_ok, wire_ok, note))
        if len(steps) == 0:
            out += ["", "### Wake message (what the agent was shown)", "", "```text",
                    neutral_request(lc, agent, schemas, frozen, info, steps).wake_text, "```"]
        if mp.get("stop") == "unparseable":  # request already checked above; the wake ended here
            out += ["", f"### Model call {mp['step']} (seq {mc.seq}): response could not be parsed "
                        f"({mp['stop_details'].get('parse_error')})"]
            break
        parsed = adapter.parse(reader.get_blob_json(mp["response_sha"]))
        out += ["", f"### Model call {mp['step']} (seq {mc.seq}, {mp['usage'].get('output_tokens')} output tokens, "
                    f"${mp['cost']['usd']:.4f}, stop: {mp['stop_reason']})"]
        for t in parsed.thinking:
            if t["text"]:
                out += ["", f"_Thinking ({t['visibility']}):_", "", "> " + t["text"].replace("\n", "\n> ")]
        if parsed.text:
            out += ["", parsed.text]
        results = []
        for u in parsed.tool_calls:
            out += ["", f"**Tool call** `{u.name}` `{canonical_json(u.args)}`"]
            tc = next((t for t in tool_calls if t.payload["tool_use_id"] == u.id), None)
            if tc is None:
                if parsed.stop == "tool_use":
                    rep.problems.append(f"no tool_call recorded for tool call {u.id} (seq {mc.seq})")
                continue
            results.append(adapter.tool_result(u.id, tc.payload["content"], tc.payload["is_error"]))
            out += ["", f"**Tool result** `{u.name}`{' (error)' if tc.payload['is_error'] else ''} "
                        f"(event {tc.event_id}):", "", "```text", tc.payload["content"], "```"]
        notes = tuple(n.payload["text"] for n in wake_events
                      if n.type == "harness_notice" and n.payload["step"] == mp["step"])
        for n in notes:
            out += ["", f"**Harness notice:** {n}"]
        steps.append(Step(parsed.assistant_content, results if parsed.stop == "tool_use" else [], notes))

    # A failed model call ends the wake; its request is still checked against the log.
    for fe in (e for e in wake_events if e.type == "error" and e.payload.get("kind") == "model_call_failed"):
        fp = fe.payload
        req = build_request(lc, agent, schemas, frozen, info, steps)
        logged_ok = sha256_hex(canonical_bytes(req)) == fp["request_sha"]
        wire_ok = all(sha256_hex(canonical_json(json.loads(reader.get_blob(s)))) == fp["request_sha"]
                      for s in fp["attempt_wire_shas"])
        rep.calls.append(CallCheck(fe.seq, fe.event_id, agent, started.wake_id, fp.get("step", len(steps) + 1),
                                   logged_ok, wire_ok, "failed call" + ("; possibly billed" if fp.get("possibly_billed") else "")))
        out += ["", f"### Model call {fp.get('step')} FAILED (seq {fe.seq}): {fp['message']}"]


def _first_difference(a: Any, b: Any, path: str = "") -> str:
    if type(a) is not type(b):
        return f"first difference at {path or '/'}: type {type(a).__name__} vs {type(b).__name__}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"first difference at {path}/{k}: key missing on one side"
            d = _first_difference(a[k], b[k], f"{path}/{k}")
            if d:
                return d
        return ""
    if isinstance(a, list):
        if len(a) != len(b):
            return f"first difference at {path}: list length {len(a)} vs {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = _first_difference(x, y, f"{path}/{i}")
            if d:
                return d
        return ""
    return "" if a == b else f"first difference at {path}"
