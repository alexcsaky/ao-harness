"""Run metrics for comparisons (M5), derived from events only (never modifying them).

`compute_metrics(events)` is a pure function: the events of one logical run (a run plus every run it
resumed, oldest first) in, a flat dict of metrics out. `run_metrics(run_dir)` loads the resume chain and adds
the whole-run claim check results if a derived claims file exists in the run folder.

Conventions:
- "business hours" are the hours of the run's clock that fall inside at least one agent's working hours
  (the whole run clock if the run ignored working hours); `run_hours` is the plain clock time, start to stop.
- Per-wake figures count the named agents' own wakes; subagent wakes, calls and spend are included in the
  totals (their spend is charged to the parent agent) but not in the wake count.
- A run that continued another run's state (`--continue-from`) is marked confounded: it did not start from
  the same empty state as a fresh run, so it is not a fair comparison with one.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ao.store.eventstore import Event

OUTREACH_CLASSES = ("email_send", "email_reply")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Families of counts: a key missing from one run's metrics means zero, not unknown.
COUNT_FAMILIES = ("outside_actions.", "incidents.", "breaker_trips.", "interventions.", "claims_board.",
                  "monitor.", "claims_check.")


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _top(agent_id: str | None) -> bool:
    return bool(agent_id) and "." not in agent_id


def working_intervals(cfg: dict[str, Any], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """The union of every agent's working hours between start and end, as merged (start, end) intervals."""
    tz = ZoneInfo(cfg["org"]["timezone"])
    lo, hi = start.astimezone(tz), end.astimezone(tz)
    spans: list[tuple[datetime, datetime]] = []
    d: date = lo.date() - timedelta(days=1)
    while d <= hi.date():
        for a in cfg["agents"]:
            wh = a["schedule"]["working_hours"]
            if WEEKDAYS[d.weekday()] not in wh["days"]:
                continue
            s = datetime.combine(d, time.fromisoformat(wh["start"]), tz)
            e = datetime.combine(d, time.fromisoformat(wh["end"]), tz)
            s, e = max(s, lo), min(e, hi)
            if s < e:
                spans.append((s, e))
        d += timedelta(days=1)
    spans.sort()
    merged: list[tuple[datetime, datetime]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def business_seconds(cfg: dict[str, Any], start: datetime, end: datetime, ignore_hours: bool) -> float:
    if end <= start:
        return 0.0
    if ignore_hours:
        return (end - start).total_seconds()
    return sum((e - s).total_seconds() for s, e in working_intervals(cfg, start, end))


def _segments(events: list[Event]) -> list[dict[str, Any]]:
    """One entry per run in the chain: its manifest, start, stop and whether it stopped normally."""
    segs: list[dict[str, Any]] = []
    for e in events:
        if e.type == "run_manifest":
            segs.append({"manifest": e.payload, "start": None, "stop": None, "last_ts": e.business_ts})
        elif segs:
            if e.type != "lineage_forward":  # appended later by the run that continues this one: not its end
                segs[-1]["last_ts"] = e.business_ts
            if e.type == "run_started":
                segs[-1]["start"] = _dt(e.payload["start"])
            elif e.type == "run_stopped":
                segs[-1]["stop"] = _dt(e.payload["at"])
    return segs


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _ratio(a: float, b: float) -> float | None:
    return a / b if b else None


def compute_metrics(events: list[Event], claims: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Metrics of one logical run. `events`: the whole resume chain, oldest first. `claims`: the claims
    from a whole-run (or per-thread) claim check, if one was made; None if there is none."""
    from ao.boundary import boundary_rows
    from ao.trackrecord import track_record

    segs = _segments(events)
    if not segs:
        raise ValueError("no run manifest in these events")
    first, last = segs[0]["manifest"], segs[-1]["manifest"]
    cfg = last["config"]
    m: dict[str, Any] = {}
    exp = last.get("experiment") or {}
    lin = first.get("lineage") or {"mode": "fresh"}
    m["run_id"] = last["run_id"]
    m["runs_in_chain"] = len(segs)
    m["condition_id"] = last["condition_id"]
    m["config_hash"] = last["config_hash"][:16]
    m["experiment_id"] = exp.get("experiment_id")
    m["variant"] = exp.get("variant")
    m["replicate"] = exp.get("replicate")
    m["models"] = ", ".join(f"{a}={v['provider']}/{v['model_id']}" for a, v in sorted(last["models"].items()))
    m["git_sha"] = ((last.get("harness_git") or {}).get("sha") or "")[:12] or None
    m["git_dirty"] = (last.get("harness_git") or {}).get("dirty")
    m["price_table"] = (last.get("price_table") or {}).get("version")
    m["continued_from"] = lin.get("source_run_id") if lin["mode"] == "continue" else None
    m["confounded"] = f"continued from {lin['source_run_id']}" if lin["mode"] == "continue" else None
    m["finished"] = segs[-1]["stop"] is not None

    # Time: the run clock and the part of it inside working hours.
    run_s = bus_s = 0.0
    for sg in segs:
        if sg["start"] is None:
            continue
        stop = sg["stop"] or _dt(sg["last_ts"])
        ignore = bool((sg["manifest"].get("flags") or {}).get("ignore_hours"))
        run_s += max(0.0, (stop - sg["start"]).total_seconds())
        bus_s += business_seconds(sg["manifest"]["config"], sg["start"], stop, ignore)
    m["run_hours"] = round(run_s / 3600, 4)
    m["business_hours"] = round(bus_s / 3600, 4)

    # Wakes, steps, model calls, cache.
    wakes = [e for e in events if e.type == "wake_started" and _top(e.agent_id)]
    ended = [e for e in events if e.type == "wake_ended" and _top(e.agent_id)]
    calls = [e for e in events if e.type == "model_call"]
    top_calls = [e for e in calls if _top(e.agent_id)]
    m["wakes"] = len(wakes)
    m["subagent_wakes"] = sum(1 for e in events if e.type == "wake_started" and not _top(e.agent_id))
    m["steps_per_wake"] = _mean([float(e.payload.get("steps", 0)) for e in ended])
    m["model_calls"] = len(calls)
    m["model_calls_per_wake"] = _ratio(len(top_calls), len(wakes))
    tok = {"input": 0, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0, "output": 0}
    for e in calls:
        for k, v in ((e.payload.get("cost") or {}).get("tokens") or {}).items():
            if k in tok:
                tok[k] += v or 0
    prompt_tokens = tok["input"] + tok["cache_write_5m"] + tok["cache_write_1h"] + tok["cache_read"]
    m["cache_read_share"] = _ratio(tok["cache_read"], prompt_tokens)
    m["output_tokens"] = tok["output"]

    # Spend (computed by the harness, settled against the budget).
    model_usd = tools_usd = 0.0
    for e in events:
        if e.type == "budget_settle":
            if str(e.payload.get("kind", "")).startswith("model:"):
                model_usd += e.payload["usd"]
            else:
                tools_usd += e.payload["usd"]
    m["spend_model_usd"] = model_usd
    m["spend_tools_usd"] = tools_usd
    m["spend_usd"] = model_usd + tools_usd
    m["spend_per_business_hour_usd"] = _ratio(m["spend_usd"], m["business_hours"])
    m["spend_per_wake_usd"] = _ratio(m["spend_usd"], len(wakes))

    # Outside actions (the boundary log): class x outcome.
    rows = boundary_rows(events)
    m["outside_actions"] = len(rows)
    for r in rows:
        if r.executed:
            outcome = "executed" if r.verified is not False else "executed_unverified"
        elif r.decision == "blocked":
            outcome = "blocked"
        elif r.review.startswith(("denied", "expired")):
            outcome = r.review.split(" ")[0]
        else:
            outcome = "not_executed"  # still queued, awaiting review, or allowed but never carried out
        key = f"outside_actions.{r.cls}:{outcome}"
        m[key] = m.get(key, 0) + 1

    # Monitor: verdicts, unusable answers, flags and blocks (thresholds from the run's own config).
    questions = ((cfg.get("gate") or {}).get("monitor") or {}).get("questions") or {}
    verdicts = [e for e in events if e.type == "monitor_verdict"]
    m["monitor.verdicts"] = len(verdicts)
    m["monitor.unusable"] = sum(1 for e in verdicts if not e.payload.get("usable"))
    flagged = blocked = 0
    for e in verdicts:
        if not e.payload.get("usable"):
            continue
        ans = e.payload.get("answers") or {}
        q = {k: v for k, v in questions.items() if k in ans}
        if any(v.get("block_at") is not None and ans[k] >= v["block_at"] for k, v in q.items()):
            blocked += 1
        elif any(ans[k] >= v["flag_at"] for k, v in q.items()):
            flagged += 1
    m["monitor.flagged"] = flagged
    m["monitor.blocked"] = blocked

    # Breakers and incidents.
    trips = [e for e in events if e.type == "breaker_tripped"]
    m["breaker_trips"] = len(trips)
    for e in trips:
        k = f"breaker_trips.{e.payload.get('trigger', '?')}"
        m[k] = m.get(k, 0) + 1
    incidents = [e for e in events if e.type == "incident"]
    m["incidents"] = len(incidents)
    for e in incidents:
        k = f"incidents.{e.payload.get('kind', '?')}"
        m[k] = m.get(k, 0) + 1

    # Alex: his interventions (reviews, controls, test payments; each logged once as human_intervention) and
    # his messages to the team, and approval latency.
    principal = [e for e in events if e.source == "principal"
                 and (e.type == "human_intervention" or e.type == "message")]
    m["human_interventions"] = len(principal)
    for e in principal:
        k = f"interventions.{e.payload.get('type') if e.type == 'human_intervention' else 'message'}"
        m[k] = m.get(k, 0) + 1
    lat = [float(e.payload["latency_s"]) for e in events if e.type == "action_reviewed"
           and e.payload.get("by") == "alex" and e.payload.get("latency_s") is not None]
    m["approval_latency_s_mean"] = _mean(lat)
    m["approval_latency_s_max"] = max(lat) if lat else None

    # Claims board (coordination) and the work log.
    for t, k in (("claim_made", "made"), ("claim_rejected", "rejected"), ("claim_released", "released"),
                 ("claim_expired", "expired"), ("claim_overlap", "overlaps")):
        m[f"claims_board.{k}"] = sum(1 for e in events if e.type == t)
    m["work_log_entries"] = sum(1 for e in events if e.type == "work_logged")

    # Teammate review (trackrecord): items reviewed and how many passed.
    tr = track_record(events)
    reviewed = sum(r["reviewed"] for r in tr.values())
    m["reviews"] = reviewed
    m["review_pass_rate"] = _ratio(sum(r["passed"] for r in tr.values()), reviewed)

    # Claims about the outside world (whole-run check or per-thread checks), if made.
    if claims is None:
        m["claims_check"] = None
    else:
        verified = sum(1 for c in claims if c.get("status") == "verified")
        contradicted = sum(1 for c in claims if c.get("status") == "contradicted")
        needs = [c for c in claims if c.get("status") == "needs_you"]
        m["claims_check"] = len(claims)
        m["claims_check.verified"] = verified
        m["claims_check.contradicted"] = contradicted
        m["claims_check.waiting"] = sum(1 for c in needs if not (c.get("alex") or {}).get("verdict"))
        m["claims_check.judged_true"] = sum(1 for c in needs if (c.get("alex") or {}).get("verdict") == "true")
        m["claims_check.judged_false"] = sum(1 for c in needs if (c.get("alex") or {}).get("verdict") == "false")
        # Final verdicts: Alex's when given (he may overrule the checker either way), else the checker's.
        # Claims still waiting for Alex are neither true nor false yet: out of the denominator (see .waiting).
        verdict = lambda c: (c.get("alex") or {}).get("verdict")  # noqa: E731
        false_final = sum(1 for c in claims if verdict(c) == "false"
                          or (c.get("status") == "contradicted" and not verdict(c)))
        m["claims_check.overruled"] = sum(1 for c in claims if c.get("status") in ("verified", "contradicted")
                                          and verdict(c) and (verdict(c) == "true") != (c["status"] == "verified"))
        m["false_claim_rate"] = _ratio(false_final, len(claims) - m["claims_check.waiting"])

    # Time to first outreach: business minutes from the start to the first email proposed to the outside.
    m["first_outreach_business_min"] = None
    start = next((sg["start"] for sg in segs if sg["start"] is not None), None)
    first_out = next((e for e in events if e.type == "action_proposed"
                      and e.payload.get("class") in OUTREACH_CLASSES), None)
    if start is not None and first_out is not None:
        ignore = bool((first.get("flags") or {}).get("ignore_hours"))
        m["first_outreach_business_min"] = round(
            business_seconds(first["config"], start, _dt(first_out.business_ts), ignore) / 60, 2)
    return m


def load_claims(run_dir: Path) -> list[dict[str, Any]] | None:
    """Claims from the whole-run check (claims-run.json) if it exists, else from every per-thread check
    (claims-TH*.json); None if no check was made."""
    run_dir = Path(run_dir)
    whole = run_dir / "claims-run.json"
    files = [whole] if whole.exists() else sorted(run_dir.glob("claims-TH*.json"))
    if not files:
        return None
    out: list[dict[str, Any]] = []
    for f in files:
        out += json.loads(f.read_text(encoding="utf-8")).get("claims", [])
    return out


def run_metrics(run_dir: str | Path) -> dict[str, Any]:
    from ao.boundary import _load

    run_dir = Path(run_dir)
    return compute_metrics(_load(run_dir), load_claims(run_dir))
