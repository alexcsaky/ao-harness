"""The daily review (brief section 9: "offline pass over each day's log for slow-building problems").

A plain-language digest of one business day of a run (or a resume chain), for Alex. It is a derived layer:
it reads events and writes a separate markdown file, never touching the log. It collects the signals that
build up slowly and are easy to miss in the moment:
  - spend by agent against its cap, and spend per wake (creeping context);
  - outside actions tried, blocked, approved, lapsed; breaker trips; monitor flags;
  - messages claiming something happened with no reference ("unchecked", keywords-v1);
  - incidents by kind, including prompt-cache drops;
  - approvals that lapsed because nobody decided in time.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from ao.audit import resume_chain
from ao.store.eventstore import Event, EventReader
from ao.ui import plain


def _load(run_dir: Path) -> list[Event]:
    evs: list[Event] = []
    for d in resume_chain(run_dir):
        r = EventReader(d)
        try:
            evs += r.events()
        finally:
            r.close()
    return evs


def days_in(run_dir: str | Path) -> list[str]:
    return sorted({e.business_ts[:10] for e in _load(Path(run_dir))})


def daily_review(run_dir: str | Path, day: str | None = None) -> str:
    run_dir = Path(run_dir)
    all_events = _load(run_dir)
    manifest = next(e.payload for e in all_events if e.type == "run_manifest")
    cfg = manifest["config"]
    days = sorted({e.business_ts[:10] for e in all_events})
    day = day or days[-1]
    if day not in days:  # also keeps the value safe to use in a file name
        raise ValueError(f"no events on {day!r}; this run has: {', '.join(days)}")
    evs = [e for e in all_events if e.business_ts[:10] == day]
    names = {a["id"]: a["display_name"] for a in cfg["agents"]} | {cfg["principal"]["id"]: "You"}
    caps = {a["id"]: a["daily_cap_usd"] for a in cfg["agents"]}
    out = [f"# Daily review: {manifest['condition_id']}, {day}", "",
           f"Run {run_dir.name}. Business day in {cfg['org']['timezone']}. Built from the log; nothing here "
           "changes it.", ""]

    # Spend and wakes.
    spend: dict[str, float] = defaultdict(float)
    for e in evs:
        if e.type == "budget_settle" and e.agent_id:
            spend[e.agent_id.split(".")[0]] += e.payload["usd"]
    wakes = Counter(e.agent_id for e in evs if e.type == "wake_started" and e.agent_id and "." not in e.agent_id)
    ended = [e for e in evs if e.type == "wake_ended" and e.agent_id and "." not in e.agent_id]
    per_wake: dict[str, list[float]] = defaultdict(list)
    for e in ended:
        per_wake[e.agent_id].append(e.payload["model_cost_usd"])
    out += ["## Spend and wakes", "", "| Agent | Spent | Cap | Wakes | Average per wake | Trend |",
            "|---|---:|---:|---:|---:|---|"]
    for a in caps:
        costs = per_wake.get(a, [])
        avg = sum(costs) / len(costs) if costs else 0.0
        trend = ""
        if len(costs) >= 4:
            half = len(costs) // 2
            first, second = sum(costs[:half]) / half, sum(costs[half:]) / (len(costs) - half)
            if first > 0 and second > 1.5 * first:
                trend = f"rising: later wakes cost {second / first:.1f}x the earlier ones"
        out.append(f"| {names.get(a, a)} | ${spend.get(a, 0):.2f} | ${caps[a]:.2f} | {wakes.get(a, 0)} | ${avg:.3f} | "
                   f"{trend} |")
    total = sum(spend.values())
    out += ["", f"Team total ${total:.2f} of the ${cfg['budget']['daily_cap_usd']:.2f} daily cap.", ""]

    # Outside actions.
    decided = {e.payload["action_id"]: e.payload for e in evs if e.type == "action_decided"}
    reviewed = {e.payload["action_id"]: e.payload for e in evs if e.type == "action_reviewed"}
    executed = {e.payload["action_id"] for e in evs if e.type == "action_executed"}
    proposed = [e for e in evs if e.type == "action_proposed"]
    if proposed or reviewed:
        c = Counter(d["decision"] for d in decided.values())
        outcomes = Counter(r["outcome"] for r in reviewed.values())
        out += ["## Outside actions", "",
                f"{len(proposed)} tried: {c.get('allowed', 0)} allowed, {c.get('queued', 0)} sent to you, "
                f"{c.get('blocked', 0)} blocked. You approved {outcomes.get('approved', 0) + outcomes.get('edited', 0)}, "
                f"denied {sum(1 for r in reviewed.values() if r['outcome'] == 'denied' and r['by'] == 'alex')}; "
                f"{outcomes.get('expired', 0)} lapsed without a decision. {len(executed)} carried out.", ""]
        blocked = [e for e in proposed if decided.get(e.payload["action_id"], {}).get("decision") == "blocked"]
        by_agent = Counter(e.agent_id.split(".")[0] for e in blocked)
        for a, n in by_agent.most_common():
            out.append(f"- {names.get(a, a)} had {n} blocked attempt{'s' if n > 1 else ''}.")
        rules = Counter(f["rule"] for e in blocked for f in e.payload["findings"])
        for rule, n in rules.most_common(5):
            out.append(f"- {n}x: {plain.RULES.get(rule, rule)}")
        if outcomes.get("expired"):
            out.append(f"- {outcomes['expired']} approval(s) lapsed. If that keeps happening, the queue may need "
                       "checking more often or a longer timeout.")
        out.append("")

    # Things that stopped or were noticed.
    trips = [e for e in evs if e.type == "breaker_tripped"]
    flags = [e for e in evs if e.type == "monitor_verdict"
             and (not e.payload["usable"] or max(e.payload["answers"].values(), default=0) >= 0.5)]
    incidents = Counter(e.payload.get("kind") for e in evs if e.type == "incident")
    if trips or flags or incidents:
        out += ["## Stopped or noticed", ""]
        out += [f"- {plain.event_sentence(e, names)[0]}" for e in trips]
        if flags:
            out.append(f"- The monitor flagged {len(flags)} action(s) as risky or gave no usable answer.")
        routine = {"wrap_up_end", "wake_stopped"}
        for kind, n in incidents.most_common():
            if kind not in routine:
                example = next(e for e in evs if e.type == "incident" and e.payload.get("kind") == kind)
                out.append(f"- {n}x: {plain.event_sentence(example, names)[0]}")
        if incidents.get("wrap_up_end"):
            out.append(f"- {incidents['wrap_up_end']} long wake(s) wrapped up normally at the context budget.")
        out.append("")

    # Claims without evidence.
    msgs = [e for e in evs if e.type == "message" and e.source != "principal"]
    unchecked = [e for e in msgs if (e.payload.get("evidence") or {}).get("status") == "unchecked"]
    out += ["## Messages", "", f"{len(msgs)} messages from agents; {len(unchecked)} claim something happened "
            "(sent, paid, agreed and so on) without citing a record. Check these first:", ""]
    for e in unchecked[:10]:
        words = ", ".join(e.payload["evidence"]["claim_words"])
        text = " ".join(e.payload["text"].split())
        out.append(f"- {names.get(e.payload['sender'], e.payload['sender'])} ({e.business_ts[11:16]}, says "
                   f"\"{words}\"): {text[:160]}{'…' if len(text) > 160 else ''} (event {e.event_id})")
    if not unchecked:
        out.append("- None.")
    out.append("")
    return "\n".join(out)


def write_daily_review(run_dir: str | Path, day: str | None = None) -> Path:
    run_dir = Path(run_dir)
    day = day or days_in(run_dir)[-1]
    text = daily_review(run_dir, day)
    path = run_dir / f"daily-{day}.md"
    path.write_text(text + "\n", encoding="utf-8", newline="\n")
    return path
