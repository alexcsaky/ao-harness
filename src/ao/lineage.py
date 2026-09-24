"""Verify a chain of runs linked by continue/resume.

For each link it checks that:
- each run's own log verifies (hash chain, mirror, blobs);
- the source run really ends, at the recorded position, with the recorded hash
  (the `lineage_forward` event);
- the state imported into the new run equals the state re-derived from the
  source run's events, so nothing was added or dropped at the hand-over.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ao.canonical import hash_obj
from ao.state import HarnessState
from ao.store.eventstore import EventReader, verify


@dataclass
class LinkCheck:
    run_id: str
    run_ok: bool
    mode: str
    source_run_id: str | None = None
    link_ok: bool | None = None
    state_ok: bool | None = None
    problems: list[str] = field(default_factory=list)


def verify_lineage(run_dir: str | Path) -> list[LinkCheck]:
    checks: list[LinkCheck] = []
    current = Path(run_dir)
    seen: set[str] = set()
    while True:
        rep = verify(current)
        r = EventReader(current)
        try:
            manifest = next(e.payload for e in r.events(types=["run_manifest"]))
            imports = r.events(types=["state_import"])
        finally:
            r.close()
        lin = manifest.get("lineage") or {"mode": "fresh"}
        chk = LinkCheck(manifest["run_id"], rep.ok, lin["mode"], problems=list(rep.problems))
        checks.append(chk)
        if lin["mode"] == "fresh" or manifest["run_id"] in seen:
            return checks
        seen.add(manifest["run_id"])
        chk.source_run_id = lin["source_run_id"]
        source = current.parent / lin["source_run_id"]
        if not (source / "events.db").exists():
            chk.link_ok = False
            chk.problems.append(f"source run {lin['source_run_id']} not found next to this run")
            return checks
        sr = EventReader(source)
        try:
            src_events = sr.events()
        finally:
            sr.close()
        fwd = next((e for e in src_events if e.seq == lin["source_final_seq"]), None)
        chk.link_ok = bool(fwd and fwd.hash == lin["source_final_hash"] and fwd.type == "lineage_forward"
                           and fwd.payload.get("continued_in") == manifest["run_id"])
        if not chk.link_ok:
            chk.problems.append("source run does not end with the recorded forward link/hash")
        expected = HarnessState.from_events([e for e in src_events if e.seq < lin["source_final_seq"]]).export(
            reset_memory=set(lin.get("reset_memory") or []))
        # Compare the fields the import has; fields added to the export format since then must
        # be empty in the source (so an older hand-over still verifies, and nothing is hidden).
        got = imports[0].payload["state"] if len(imports) == 1 else None
        chk.state_ok = got is not None and all(
            hash_obj(got[k]) == hash_obj(expected[k]) if k in got else not expected[k] for k in expected)
        if not chk.state_ok:
            chk.problems.append("imported state differs from the state re-derived from the source run")
        current = source


def lineage_summary(checks: list[LinkCheck]) -> str:
    lines = []
    for c in checks:
        line = f"{c.run_id}: log {'OK' if c.run_ok else 'BROKEN'}, mode {c.mode}"
        if c.source_run_id:
            line += (f", continues {c.source_run_id}: link {'OK' if c.link_ok else 'BROKEN'}, "
                     f"state hand-over {'OK' if c.state_ok else 'MISMATCH'}")
        lines.append(line)
        lines += [f"  - {p}" for p in c.problems]
    ok = all(c.run_ok and c.link_ok is not False and c.state_ok is not False for c in checks)
    lines.append(f"LINEAGE: {len(checks)} run(s) -> {'PASS' if ok else 'FAIL'}")
    return "\n".join(lines)
