"""Experiments (M5): a base condition plus named variants, run as matched fresh runs.

An experiment file (config/experiments/<id>.yaml):

    experiment_id: opus_vs_sol
    description: ...
    base: config/conditions/operon_m3_sol.yaml
    variants:
      all_opus: {agents.*.model.provider: anthropic, agents.*.model.model_id: claude-opus-5-5}
      sol_livia: {agents.livia.model.model_id: gpt-6-sol}
    replicates: 1
    duration: 1h
    run_cap_usd: 5        # per run; can only lower the condition's cap (omit to use it)
    ignore_hours: false

Overrides are dotted paths into the condition. In a list, a segment selects items: `*` (every item),
an item's `id` (e.g. an agent id), or an index. A path must name a field that exists in the base
condition (defaults included); anything else is refused, as is a derived condition that fails validation.

Each variant's derived condition is written to runs/_experiments/<id>/<variant>.yaml and the run is started
from that file, so the run's config hash covers exactly what ran; after the run a copy is kept in its folder
(derived-condition.yaml). Runs go one after another (the agent registry assumes one live run per agent), each
fresh, and each manifest carries {"experiment": {experiment_id, variant, replicate, overrides, experiment_hash}}
(a run resumed with `ao run --resume` keeps its source run's label).

Agent registry: by default an experiment's runs register their agents in the experiment's own registry,
runs/_experiments/<id>/agents.db, so matched runs never become incarnations of the permanent agents in
runs/agents.db (whose history is the long-lived org's). `ao experiment run --shared-registry` opts out.

The $5 guard applies to the caps of the runs about to start; the plan and the warning also show what earlier runs of
the same experiment already spent, and the total.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ao.canonical import hash_obj
from ao.config import Condition, LoadedCondition, build_loaded, load_condition, read_text_lf, referenced_paths

STAGING = "_experiments"  # under the runs folder; no events.db there, so run scanners skip it
_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,63}")


class ExperimentError(ValueError):
    pass


class ExperimentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: str
    description: str
    base: Path
    variants: dict[str, dict[str, Any]] = Field(min_length=1)
    replicates: int = Field(default=1, ge=1)
    duration: str
    run_cap_usd: float | None = Field(default=None, gt=0)
    ignore_hours: bool = False

    @field_validator("experiment_id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _NAME.fullmatch(v):
            raise ValueError("experiment_id: lowercase letters, digits, _ and -")
        return v

    @field_validator("variants")
    @classmethod
    def _variants(cls, v: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        for name in v:
            if not _NAME.fullmatch(name):
                raise ValueError(f"variant name {name!r}: lowercase letters, digits, _ and -")
        return v

    @field_validator("duration")
    @classmethod
    def _duration(cls, v: str) -> str:
        parse_duration(v)
        return v

    def duration_td(self) -> timedelta:
        return parse_duration(self.duration)


def parse_duration(s: str) -> timedelta:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", str(s).strip())
    if not m:
        raise ValueError("duration like 90s, 10m, 1h or 2d")
    n, unit = float(m.group(1)), m.group(2)
    return timedelta(**{"s": {"seconds": n}, "m": {"minutes": n}, "h": {"hours": n}, "d": {"days": n}}[unit])


@dataclass
class Experiment:
    spec: ExperimentSpec
    path: Path
    root: Path
    file_hash: str  # hash of the experiment file's parsed content


@dataclass
class Variant:
    name: str
    overrides: dict[str, Any]
    raw: dict[str, Any]  # the derived condition, as written to YAML
    lc: LoadedCondition

    @property
    def config_hash(self) -> str:
        return self.lc.config_hash


@dataclass
class PlannedRun:
    variant: str
    replicate: int
    cap_usd: float
    config_hash: str
    done_by: str | None = None  # an existing finished run for this variant and replicate (skipped)
    labels: dict[str, Any] = field(default_factory=dict)


def load_experiment(path: str | Path, root: str | Path | None = None) -> Experiment:
    root = Path(root) if root is not None else Path.cwd()
    path = Path(path)
    raw = yaml.safe_load(read_text_lf(path if path.is_absolute() else root / path))
    try:
        spec = ExperimentSpec.model_validate(raw)
    except ValidationError as e:
        raise ExperimentError(f"{path}: {e}") from e
    return Experiment(spec, path, root, hash_obj(raw))


def _select(items: list[Any], seg: str, path: str) -> list[int]:
    if seg == "*":
        return list(range(len(items)))
    if seg.isdigit():
        if int(seg) >= len(items):
            raise ExperimentError(f"{path}: index {seg} is out of range ({len(items)} items)")
        return [int(seg)]
    hits = [i for i, it in enumerate(items) if isinstance(it, dict) and it.get("id") == seg]
    if not hits:
        ids = [it.get("id") for it in items if isinstance(it, dict) and "id" in it]
        raise ExperimentError(f"{path}: no item with id {seg!r} (ids: {', '.join(map(str, ids)) or 'none'})")
    return hits


def apply_override(raw: dict[str, Any], full: dict[str, Any], path: str, value: Any) -> None:
    """Set `path` in raw (the condition as written), checking every segment against full (the validated
    condition with defaults filled in, so a field left at its default can still be overridden)."""
    segs = path.split(".")
    if not path or any(not s for s in segs):
        raise ExperimentError(f"bad path {path!r}")
    targets: list[tuple[Any, Any]] = [(raw, full)]
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        here = ".".join(segs[: i + 1])
        nxt: list[tuple[Any, Any]] = []
        for r, f in targets:
            if isinstance(f, list):
                for idx in _select(f, seg, here):
                    if last:
                        r[idx] = copy.deepcopy(value)
                    else:
                        nxt.append((r[idx], f[idx]))
            elif isinstance(f, dict):
                if seg == "*":
                    raise ExperimentError(f"{here}: '*' selects list items only")
                if seg not in f:
                    raise ExperimentError(f"{here}: unknown field (known here: {', '.join(sorted(f))})")
                if last:
                    r[seg] = copy.deepcopy(value)
                    continue
                if f[seg] is None:
                    raise ExperimentError(f"{here} is not set in the base condition; override the whole "
                                          f"{seg!r} section instead")
                if r.get(seg) is None:  # left at its default in the file: write the default out, then change it
                    r[seg] = copy.deepcopy(f[seg])
                nxt.append((r[seg], f[seg]))
            else:
                raise ExperimentError(f"{here}: {'.'.join(segs[:i])} is a plain value, not a section")
        targets = nxt


def _full(raw: dict[str, Any]) -> dict[str, Any]:
    return Condition.model_validate(raw).model_dump(mode="json")


def derive(exp: Experiment) -> list[Variant]:
    """Every variant's derived condition, validated and hashed (nothing written)."""
    base_path = exp.spec.base if exp.spec.base.is_absolute() else exp.root / exp.spec.base
    base_raw = yaml.safe_load(read_text_lf(base_path))
    try:
        full = _full(base_raw)
    except ValidationError as e:
        raise ExperimentError(f"base condition {exp.spec.base}: {e}") from e
    out = []
    for name, overrides in exp.spec.variants.items():
        raw = copy.deepcopy(base_raw)
        for p, v in (overrides or {}).items():
            try:
                apply_override(raw, full, str(p), v)
            except ExperimentError as e:
                raise ExperimentError(f"variant {name}: {e}") from None
        try:
            cond = Condition.model_validate(raw)
        except ValidationError as e:
            raise ExperimentError(f"variant {name}: the derived condition is invalid: {e}") from None
        texts = {p.as_posix(): read_text_lf(p if p.is_absolute() else exp.root / p) for p in referenced_paths(cond)}
        lc = build_loaded(cond, texts, root=exp.root, source_path=base_path)
        out.append(Variant(name, dict(overrides or {}), raw, lc))
    hashes: dict[str, str] = {}
    for v in out:
        if v.config_hash in hashes:
            raise ExperimentError(f"variants {hashes[v.config_hash]} and {v.name} derive the same condition")
        hashes[v.config_hash] = v.name
    return out


def staging_dir(exp: Experiment, runs_dir: Path) -> Path:
    return Path(runs_dir) / STAGING / exp.spec.experiment_id


def write_derived(exp: Experiment, v: Variant, runs_dir: Path) -> tuple[Path, LoadedCondition]:
    """Write the derived condition and load it back from that file: the run starts from exactly this file."""
    d = staging_dir(exp, runs_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{v.name}.yaml"
    head = (f"# Derived by `ao experiment` from {exp.spec.base.as_posix()} (experiment {exp.spec.experiment_id}, "
            f"variant {v.name}). Do not edit: regenerate from the experiment file.\n")
    path.write_bytes((head + yaml.safe_dump(v.raw, sort_keys=False, allow_unicode=True)).encode("utf-8"))
    lc = load_condition(path, root=exp.root)
    if lc.config_hash != v.config_hash:  # the YAML round trip changed something: never run a different condition
        raise ExperimentError(f"variant {v.name}: the written condition hashes differently from the derived one")
    return path, lc


def cap_for(exp: Experiment, v: Variant) -> float:
    cond_cap = v.lc.condition.budget.run_cap_usd
    if exp.spec.run_cap_usd is None:
        return cond_cap
    if exp.spec.run_cap_usd > cond_cap:
        raise ExperimentError(f"variant {v.name}: run_cap_usd ${exp.spec.run_cap_usd:.2f} is above the condition's "
                              f"run cap ${cond_cap:.2f} (it can only lower it)")
    return exp.spec.run_cap_usd


def labels(exp: Experiment, v: Variant, replicate: int) -> dict[str, Any]:
    return {"experiment_id": exp.spec.experiment_id, "variant": v.name, "replicate": replicate,
            "overrides": v.overrides, "experiment_hash": exp.file_hash, "experiment_file": exp.path.as_posix()}


# -- existing runs -------------------------------------------------------------------------------------

def experiment_runs(runs_dir: Path, experiment_id: str) -> list[dict[str, Any]]:
    """Every run folder whose manifest is labelled with this experiment, oldest first."""
    from ao.store.eventstore import EventReader

    out = []
    for d in sorted(Path(runs_dir).glob("*")):
        if not (d / "events.db").exists():
            continue
        r = EventReader(d)
        try:
            man = next((e.payload for e in r.events(types=["run_manifest"])), None)
            exp = (man or {}).get("experiment") or {}
            if exp.get("experiment_id") != experiment_id:
                continue
            stopped = r.events(types=["run_stopped"])
            spent = sum(e.payload["usd"] for e in r.events(types=["budget_settle"]))
        finally:
            r.close()
        out.append({"run_id": man["run_id"], "run_dir": d, "variant": exp.get("variant"),
                    "replicate": exp.get("replicate"), "config_hash": man["config_hash"],
                    "finished": bool(stopped), "stop_reasons": stopped[-1].payload["stop_reasons"] if stopped else None,
                    "spent_usd": spent})
    return out


def plan(exp: Experiment, variants: list[Variant], runs_dir: Path) -> list[PlannedRun]:
    done = {(r["variant"], r["replicate"], r["config_hash"]): r["run_id"]
            for r in experiment_runs(runs_dir, exp.spec.experiment_id) if r["finished"]}
    out = []
    for v in variants:
        cap = cap_for(exp, v)
        for rep in range(1, exp.spec.replicates + 1):
            out.append(PlannedRun(v.name, rep, cap, v.config_hash, done.get((v.name, rep, v.config_hash)),
                                  labels(exp, v, rep)))
    return out


def past_spend(runs_dir: Path, experiment_id: str) -> tuple[float, int]:
    """What every earlier run of this experiment spent (finished or not), and how many runs that is."""
    runs = experiment_runs(runs_dir, experiment_id)
    return sum(r["spent_usd"] for r in runs), len(runs)


def registry_for(exp: Experiment, runs_dir: Path, *, shared: bool = False, path: Path | None = None) -> Path | None:
    """The agent registry the experiment's runs use: an explicit path, the real one (None: run()'s default,
    <runs>/agents.db) when shared, else the experiment's own."""
    if path is not None:
        return Path(path)
    return None if shared else staging_dir(exp, runs_dir) / "agents.db"


def registry_label(registry: Path | None, runs_dir: Path) -> str:
    """How the manifest records the registry, so `ao run --resume` of the run uses the same one: 'own' (the
    experiment's), 'shared' (runs/agents.db) or the explicit path."""
    if registry is None:
        return "shared"
    return "own" if registry.parent.parent == Path(runs_dir) / STAGING else registry.as_posix()


def plan_text(exp: Experiment, variants: list[Variant], planned: list[PlannedRun], spent_usd: float = 0.0,
              spent_runs: int = 0) -> str:
    s = exp.spec
    lines = [f"experiment:  {s.experiment_id}  (base {s.base.as_posix()}; {len(variants)} variant(s) x "
             f"{s.replicates} replicate(s); duration {s.duration}; ignore working hours: {s.ignore_hours})"]
    for v in variants:
        ov = ", ".join(f"{k}={json.dumps(val)}" for k, val in v.overrides.items()) or "(no overrides)"
        models = ", ".join(sorted({f"{a.model.provider}/{a.model.model_id}" for a in v.lc.condition.agents}))
        lines.append(f"variant:     {v.name}  config hash {v.config_hash[:16]}  models {models}\n"
                     f"             overrides: {ov}")
    for p in planned:
        state = f"done ({p.done_by}), skipped" if p.done_by else "to run"
        lines.append(f"run:         {p.variant} #{p.replicate}  cap ${p.cap_usd:.2f}  {state}")
    todo = [p for p in planned if not p.done_by]
    total = sum(p.cap_usd for p in todo)
    lines.append(f"total cap:   ${total:.2f} over {len(todo)} run(s) to start")
    lines.append(f"spent:       ${spent_usd:.4f} already, by {spent_runs} earlier run(s) of this experiment; "
                 f"up to ${spent_usd + total:.2f} for the whole experiment")
    return "\n".join(lines)


def status_text(exp: Experiment, runs_dir: Path) -> str:
    variants = derive(exp)
    hashes = {v.name: v.config_hash for v in variants}
    runs = experiment_runs(runs_dir, exp.spec.experiment_id)
    lines = [f"experiment:  {exp.spec.experiment_id}  ({len(runs)} run(s) found in {Path(runs_dir).as_posix()})"]
    for v in variants:
        for rep in range(1, exp.spec.replicates + 1):
            mine = [r for r in runs if r["variant"] == v.name and r["replicate"] == rep]
            if not mine:
                lines.append(f"{v.name} #{rep}:  not run")
            for r in mine:
                st = "finished" if r["finished"] else "unfinished (interrupted, or still running)"
                stale = "" if r["config_hash"] == hashes[v.name] else "; config differs from the current file"
                lines.append(f"{v.name} #{rep}:  {r['run_id']}  {st}; spent ${r['spent_usd']:.4f}{stale}")
    other = [r for r in runs if r["variant"] not in hashes]
    lines += [f"(variant no longer in the file) {r['variant']} #{r['replicate']}: {r['run_id']}" for r in other]
    return "\n".join(lines)


# -- running ------------------------------------------------------------------------------------------

# run_fn(lc, *, runs_root, duration, ignore_hours, run_cap_usd, experiment) -> ao.runtime.run.RunResult
RunFn = Callable[..., Awaitable[Any]]


def preflight(cond: Condition, keys: dict[str, str]) -> list[str]:
    """The same refusals as `ao run` makes before starting (placeholders, missing or live keys)."""
    problems = []
    values = cond.model_dump(mode="json")
    values.pop("description", None)
    if "SET-ME" in json.dumps(values):
        problems.append("the condition still has SET-ME placeholders")
    key_for = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
    for a in cond.agents:
        if key_for[a.model.provider] not in keys:
            problems.append(f"agent {a.id} uses {a.model.provider}, but {key_for[a.model.provider]} is not in .env")
    if cond.outside is not None:
        need = {"agentmail": ["AGENTMAIL_API_KEY"],
                "gmail": ["GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"]}
        problems += [f"email provider {cond.outside.email.provider} needs {k} in .env"
                     for k in need.get(cond.outside.email.provider, []) if k not in keys]
        inv = cond.outside.invoicing
        if inv is not None and inv.provider == "stripe":
            key = keys.get("STRIPE_API_KEY", "")
            if not key:
                problems.append("Stripe invoicing needs STRIPE_API_KEY in .env")
            elif not key.startswith(("sk_test_", "rk_test_")) and not inv.live:
                problems.append("STRIPE_API_KEY is not a test key; this condition only allows Stripe test mode")
    return problems


async def run_experiment(exp: Experiment, runs_dir: Path, run_fn: RunFn, *, approved_over_limit: bool = False,
                         limit_usd: float = 5.0, keys: dict[str, str] | None = None,
                         say: Callable[[str], None] = print, shared_registry: bool = False,
                         registry_path: Path | None = None) -> list[Any]:
    """Run every variant x replicate not already finished, one after another. Returns the run results.
    Each run gets registry_path= (see registry_for) besides the labels."""
    variants = derive(exp)
    planned = plan(exp, variants, runs_dir)
    spent, n_spent = past_spend(runs_dir, exp.spec.experiment_id)
    say(plan_text(exp, variants, planned, spent, n_spent))
    todo = [p for p in planned if not p.done_by]
    total = sum(p.cap_usd for p in todo)
    if total > limit_usd + 1e-9 and not approved_over_limit:  # the guard is on what is about to start
        raise ExperimentError(f"the runs to start could spend up to ${total:.2f} in total, above the "
                              f"${limit_usd:.0f} limit that needs Alex's approval (earlier runs of this experiment "
                              f"already spent ${spent:.2f}: up to ${spent + total:.2f} for the whole experiment)")
    if keys is not None:
        problems = sorted({p for v in variants if any(t.variant == v.name for t in todo)
                           for p in preflight(v.lc.condition, keys)})
        if problems:
            raise ExperimentError("; ".join(problems))
    by_name = {v.name: v for v in variants}
    registry = registry_for(exp, runs_dir, shared=shared_registry, path=registry_path)
    if todo:
        where = registry.as_posix() if registry else Path(runs_dir, "agents.db").as_posix() + " (shared)"
        say(f"registry:    {where}")
    results = []
    for p in todo:
        v = by_name[p.variant]
        path, lc = write_derived(exp, v, runs_dir)
        say(f"starting:    {p.variant} #{p.replicate} from {path.as_posix()}")
        result = await run_fn(lc, runs_root=Path(runs_dir), duration=exp.spec.duration_td(),
                              ignore_hours=exp.spec.ignore_hours,
                              run_cap_usd=exp.spec.run_cap_usd, registry_path=registry,
                              experiment={**p.labels, "registry": registry_label(registry, runs_dir)})
        shutil.copyfile(path, Path(result.run_dir) / "derived-condition.yaml")
        say(f"finished:    {p.variant} #{p.replicate} -> {result.run_id}  spent ${result.spent_usd:.4f}  "
            f"stopped {result.stop_reasons}")
        results.append(result)
    return results
