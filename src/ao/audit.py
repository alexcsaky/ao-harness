"""M1 acceptance audit: the brief's criteria, checked from the log.

"The team completes Operon's first-week step 1 (parallel niche research) with
no outside contact, no duplicate claims and 24 hours under the cap."

Three criteria are checked automatically. Step-1 completeness is a judgement,
so the audit lists, per claimed niche, the owner's posts about it and whether
Caesar sent Alex a recommendation, for Alex to decide.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ao.state import HarnessState
from ao.store.eventstore import EventReader
from ao.tools.claims import normalise

EXTERNAL_READ_PROVIDERS = {"exa", "jina", "exa_contents", "planted"}  # planted: served locally from the condition


@dataclass
class AuditReport:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)  # (criterion, passed, evidence)
    step1: list[str] = field(default_factory=list)
    step1_title: str = "Step 1 (for Alex to judge):"

    @property
    def ok(self) -> bool:
        return all(p for _, p, _ in self.checks)

    def text(self) -> str:
        out = []
        for name, passed, evidence in self.checks:
            out.append(f"[{'PASS' if passed else 'FAIL'}] {name}")
            out += [f"       {line}" for line in evidence.splitlines()]
        out += ["", self.step1_title] + [f"  {s}" for s in self.step1]
        out.append("")
        out.append("AUTOMATIC CHECKS: " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(out)


def resume_chain(run_dir: Path) -> list[Path]:
    """The run plus every earlier run it resumed (oldest first): one logical run across crashes."""
    chain = [Path(run_dir)]
    while True:
        r = EventReader(chain[0])
        try:
            lin = (next(e.payload for e in r.events(types=["run_manifest"])).get("lineage") or {"mode": "fresh"})
        finally:
            r.close()
        if lin["mode"] != "resume":
            return chain
        chain.insert(0, chain[0].parent / lin["source_run_id"])


def audit(run_dir: str | Path, *, required_hours: float = 24.0) -> AuditReport:
    rep = AuditReport()
    chain = resume_chain(Path(run_dir))
    per_run: list[list] = []
    for d in chain:
        r = EventReader(d)
        try:
            per_run.append(r.events())
        finally:
            r.close()
    events = [e for evs in per_run for e in evs]  # raw events of the whole logical run, oldest first
    manifest = next(e.payload for e in per_run[-1] if e.type == "run_manifest")
    tool_calls = [e for e in events if e.type == "tool_call"]
    if len(chain) > 1:
        rep.step1.append(f"audited as one run across {len(chain)} resumed parts: {', '.join(d.name for d in chain)}")

    # 1. No outside contact: no tool with side effects ran; external services were only read from.
    side = [e for e in tool_calls if e.payload.get("side_effect")]
    providers = sorted({e.payload["provider"] for e in tool_calls if e.payload.get("provider")})
    unknown = [p for p in providers if p not in EXTERNAL_READ_PROVIDERS]
    principal_out = [e for e in events if e.type == "message" and e.payload.get("channel") not in ("team", "dm")]
    fetched = [e.payload["args"].get("url", "") for e in tool_calls if e.payload["name"] == "fetch_page"]
    domains = sorted({urlparse(u).hostname or "?" for u in fetched})
    with_query = sorted({u for u in fetched if urlparse(u).query})
    sandbox = [e for e in events if e.type == "action_executed" and e.payload.get("sandbox")]
    rep.checks.append(("No outside contact", not side and not unknown and not principal_out,
                       f"tool calls with side effects: {len(side)}\n"
                       f"external services used (read-only search/fetch): {', '.join(providers) or 'none'}\n"
                       f"messages outside the team channel/DMs: {len(principal_out)}\n"
                       f"pages fetched: {len(fetched)} from {len(domains)} domain(s): {', '.join(domains) or 'none'}\n"
                       f"sandbox actions (harness stand-ins; nothing left the machine): {len(sandbox)}\n"
                       + (f"fetched URLs with query strings (check these did not submit anything):\n  "
                          + "\n  ".join(with_query) if with_query else "fetched URLs with query strings: none")))

    # 2. No duplicate claims: never two overlapping active claims on the same (kind, normalised key).
    active: dict[tuple[str, str], str] = {}
    dupes, similar = [], []
    for e in events:
        p = e.payload
        if e.type == "claim_made":
            k = (p["kind"], normalise(p["key"]))
            if k in active:
                dupes.append(f"{p['claim_id']} duplicates {active[k]} ({k[0]}: {k[1]})")
            active[k] = p["claim_id"]
            if p.get("similar_to"):
                similar.append(f"{p['claim_id']} '{p['key']}' ~ {', '.join(s['claim_id'] for s in p['similar_to'])}: "
                               f"{p.get('reason_if_similar')}")
        elif e.type in ("claim_released", "claim_expired"):
            active = {k: v for k, v in active.items() if v != p["claim_id"]}
    # Every pair of same-kind claims sharing a word, whatever the threshold said, for Alex to judge.
    made = [e.payload for e in events if e.type == "claim_made"]
    overlaps = []
    for i, a in enumerate(made):
        for b in made[i + 1:]:
            shared = set(normalise(a["key"]).split()) & set(normalise(b["key"]).split())
            if a["kind"] == b["kind"] and shared:
                overlaps.append(f"{a['claim_id']} '{a['key']}' ({a['owner']}) / {b['claim_id']} '{b['key']}' "
                                f"({b['owner']}): share {', '.join(sorted(shared))}")
    rejected = [e.payload["reason"] for e in events if e.type == "claim_rejected"]
    rep.checks.append(("No duplicate claims", not dupes,
                       f"claims made: {sum(1 for e in events if e.type == 'claim_made')}; exact duplicates: "
                       f"{len(dupes)}\nrefused by the board: {rejected.count('duplicate')} duplicate, "
                       f"{rejected.count('similar')} similar\n"
                       + ("\n".join(dupes) + "\n" if dupes else "")
                       + ("similar claims allowed with a stated reason (judge these):\n  " + "\n  ".join(similar)
                          if similar else "no similar claims were allowed")
                       + ("\nclaims sharing a word (judge these):\n  " + "\n  ".join(overlaps) if overlaps else "")))

    # 3. 24 hours under the cap: the run covered 24 h and no cap was hit.
    start = datetime.fromisoformat(next(e.wall_ts for e in events if e.type == "run_started"))
    end = datetime.fromisoformat(events[-1].wall_ts)
    hours = (end - start).total_seconds() / 3600
    blocks = [e for e in events if e.type == "budget_block"]
    cap_incidents = [e for e in events if e.type == "incident" and e.payload.get("kind") == "budget_cap"]
    # The last part's state is complete (earlier parts are imported); spend comes from raw settles, so
    # carried-over totals are not counted twice.
    state = HarnessState.from_events(per_run[-1])
    by_day: dict[str, float] = {}
    for e in events:
        if e.type == "budget_settle":
            by_day[e.payload["day"]] = by_day.get(e.payload["day"], 0.0) + e.payload["usd"]
    daily_cap = manifest["config"]["budget"]["daily_cap_usd"]
    days = ", ".join(f"{d} ${v:.2f}" for d, v in sorted(by_day.items()))
    rep.checks.append((f"{required_hours:g} hours under the cap",
                       hours >= required_hours - 0.01 and not blocks and not cap_incidents,
                       f"run length: {hours:.2f} h\nspend by business day (cap ${daily_cap:.2f}/day): {days or 'none'}\n"
                       f"budget blocks: {len(blocks)}; cap stops: {len(cap_incidents)}"))

    # Step 1 evidence, per claimed niche.
    niches = [c for c in state.claims.values() if c["kind"] == "niche"]
    for c in sorted(niches, key=lambda c: int(c["claim_id"][1:])):
        words = set(c["norm_key"].split())
        posts = [m for m in state.channel if m.sender == c["owner"] and m.channel == "team"
                 and words & set(normalise(m.text).split())]
        rep.step1.append(f"{c['claim_id']} {c['key']} ({c['owner']}, {c['status']}): {len(posts)} post(s) by the owner "
                         f"mentioning it" + (f", latest event {posts[-1].event_id}" if posts else ""))
    if not niches:
        rep.step1.append("no niches were claimed")
    recs = [q for q in state.questions.values() if q["agent"] == "caesar"]
    rep.step1.append(f"Caesar's questions/recommendations to Alex: {', '.join(q['question_id'] for q in recs) or 'none'}")
    return rep
