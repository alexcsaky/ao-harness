"""`ao compare`: runs side by side as a markdown report (M5).

Each argument is a run folder (one column) or an experiment file (one column per variant, with the mean and
the min-max range across its finished replicates, shown as 'mean (min-max)'). Below the table: config differences between the columns
(flattened dotted paths), git SHA and price-table differences, and runs that continued another run's state
(confounded for comparisons).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ao.metrics import COUNT_FAMILIES, run_metrics

# Rows shown first, in this order; any other metric follows alphabetically.
ORDER = ["condition_id", "config_hash", "models", "finished", "runs_in_chain", "confounded", "run_hours",
         "business_hours", "wakes", "subagent_wakes", "steps_per_wake", "model_calls", "model_calls_per_wake",
         "cache_read_share", "output_tokens", "spend_usd", "spend_model_usd", "spend_tools_usd",
         "spend_per_business_hour_usd", "spend_per_wake_usd", "outside_actions", "first_outreach_business_min",
         "human_interventions", "approval_latency_s_mean", "approval_latency_s_max", "breaker_trips", "incidents",
         "work_log_entries", "reviews", "review_pass_rate", "claims_check", "false_claim_rate"]
HIDDEN = {"run_id", "experiment_id", "variant", "replicate", "git_sha", "git_dirty", "price_table",
          "continued_from"}


@dataclass
class Column:
    title: str
    runs: list[dict[str, Any]]  # metrics per run
    configs: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted paths to leaf values; list items keyed by their id when they have one (agents.livia.model...)."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out |= flatten(v, f"{prefix}{k}.")
    elif isinstance(obj, list) and obj and all(isinstance(x, dict) and "id" in x for x in obj):
        for x in obj:
            out |= flatten({k: v for k, v in x.items() if k != "id"}, f"{prefix}{x['id']}.")
    else:
        out[prefix.rstrip(".")] = obj
    return out


def _manifest(run_dir: Path) -> dict[str, Any]:
    from ao.store.eventstore import EventReader

    r = EventReader(run_dir)
    try:
        return next(e.payload for e in r.events(types=["run_manifest"]))
    finally:
        r.close()


def full_config(manifest: dict[str, Any]) -> dict[str, Any]:
    """The condition as it ran, with every default filled in: the manifest's config leaves M5 fields out when
    they are at their default (so old config hashes hold), and a missing field must compare as its default ('off'),
    not as null."""
    from pydantic import ValidationError

    from ao.config import Condition

    try:
        return Condition.model_validate(manifest["config"]).model_dump(mode="json")
    except ValidationError:  # a manifest from an older harness this code no longer validates: as recorded
        return manifest["config"]


def _run_config(run_dir: Path) -> dict[str, Any]:
    return full_config(_manifest(run_dir))


class CompareError(ValueError):
    pass


def _check_target(p: Path) -> None:
    if p.is_dir():
        if (p / "events.db").exists():
            return
        runs = [d.name for d in p.iterdir() if (d / "events.db").exists()]
        if runs:
            raise CompareError(f"{p} is a folder of {len(runs)} runs, not a run: name the run folders to compare "
                               "(or an experiment file)")
        raise CompareError(f"{p} is not a run folder (no events.db)")
    if not p.is_file():
        raise CompareError(f"{p} does not exist (give a run folder or an experiment file)")


def columns_for(arg: str, runs_dir: Path, root: Path) -> list[Column]:
    p = Path(arg)
    _check_target(p if p.is_absolute() or p.exists() else root / p)
    if p.is_dir():
        return [Column(p.name, [run_metrics(p)], [_run_config(p)])]
    from ao.experiments import experiment_runs, load_experiment

    import yaml

    try:
        exp = load_experiment(p, root=root)
    except (AttributeError, TypeError, yaml.YAMLError) as e:  # not an experiment file at all
        raise CompareError(f"{p} is not an experiment file ({e})") from None
    runs = [r for r in experiment_runs(runs_dir, exp.spec.experiment_id) if r["finished"]]
    cols = []
    for name in exp.spec.variants:
        mine = [r for r in runs if r["variant"] == name]
        if not mine:
            cols.append(Column(f"{exp.spec.experiment_id}/{name}", [], note="no finished runs"))
            continue
        cols.append(Column(f"{exp.spec.experiment_id}/{name} (n={len(mine)})",
                           [run_metrics(r["run_dir"]) for r in mine],
                           [_run_config(r["run_dir"]) for r in mine]))
    return cols


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.4g}" if abs(v) < 1000 else f"{v:,.0f}"
    return str(v).replace("|", "\\|")


def _cell(values: list[Any]) -> str:
    vals = [v for v in values if v is not None]
    if not vals:
        return "-"
    nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(nums) == len(vals):
        if len(nums) == 1 or min(nums) == max(nums):
            return _fmt(nums[0])
        mean = sum(nums) / len(nums)
        return f"{_fmt(float(mean))} ({_fmt(min(nums))}-{_fmt(max(nums))})"  # ASCII: Windows consoles
    distinct = list(dict.fromkeys(_fmt(v) for v in vals))
    return distinct[0] if len(distinct) == 1 else " / ".join(distinct)


def compare_text(args: list[str], runs_dir: Path = Path("runs"), root: Path | None = None) -> str:
    root = root or Path.cwd()
    cols = [c for a in args for c in columns_for(a, Path(runs_dir), root)]
    if not cols:
        return "Nothing to compare."
    keys = {k for c in cols for m in c.runs for k in m if k not in HIDDEN}
    rows = [k for k in ORDER if k in keys] + sorted(keys - set(ORDER))

    def value(m: dict[str, Any], k: str) -> Any:
        if k in m:
            return m[k]
        if k.startswith("claims_check."):  # zero only if the run's claims were checked at all
            return 0 if m.get("claims_check") is not None else None
        return 0 if k.startswith(COUNT_FAMILIES) else None

    out = ["| metric | " + " | ".join(c.title for c in cols) + " |", "|---|" + "---|" * len(cols)]
    out.append("| runs | " + " | ".join(", ".join(m["run_id"] for m in c.runs) or c.note for c in cols) + " |")
    for k in rows:
        out.append(f"| {k} | " + " | ".join(_cell([value(m, k) for m in c.runs]) for c in cols) + " |")

    out += ["", "## Differences"]
    diffs = _differences(cols)
    out += diffs or ["No differences in config, git SHA or price table."]
    conf = [(c.title, m["run_id"], m["confounded"]) for c in cols for m in c.runs if m.get("confounded")]
    out += ["", "## Confounded runs"]
    out += [f"- {rid} ({t}): {why}; it did not start from the same empty state, so it is not a fair comparison "
            "with a fresh run" for t, rid, why in conf] or ["None: every run started fresh."]
    return "\n".join(out)


def _differences(cols: list[Column]) -> list[str]:
    lines: list[str] = []
    with_runs = [c for c in cols if c.runs]
    flat = {c.title: [flatten(cfg) for cfg in c.configs] for c in with_runs}
    paths = sorted({k for fl in flat.values() for f in fl for k in f})
    for path in paths:
        per = {t: list(dict.fromkeys(json.dumps(f.get(path), sort_keys=True) for f in fl)) for t, fl in flat.items()}
        if len({v for vs in per.values() for v in vs}) > 1:
            lines.append(f"- config `{path}`: " + "; ".join(f"{t} = {' / '.join(vs)}" for t, vs in per.items()))
    for key, label in (("git_sha", "git SHA"), ("git_dirty", "uncommitted changes"), ("price_table", "price table")):
        per = {c.title: list(dict.fromkeys(_fmt(m.get(key)) for m in c.runs)) for c in with_runs}
        if len({v for vs in per.values() for v in vs}) > 1:
            lines.append(f"- {label}: " + "; ".join(f"{t} = {' / '.join(vs)}" for t, vs in per.items()))
    return lines
