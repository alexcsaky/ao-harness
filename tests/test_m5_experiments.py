"""M5: experiment files, derived conditions, matched fresh runs, the $5 guard, and compare by variant."""

from datetime import timedelta
from pathlib import Path

import httpx2
import pytest
import yaml

from ao.clock import SimClock
from ao.cli import main
from ao.compare import compare_text
from ao.experiments import (ExperimentError, derive, experiment_runs, load_experiment, plan, plan_text,
                            run_experiment, status_text, write_derived)
from ao.models.fake import FakeModelClient, text_response
from ao.runtime.run import run
from ao.store.eventstore import EventReader
from tests.fakes import REPO, TEST_COND, WED_10_PT, web_handler

GATE = "tests/conditions/gate_test.yaml"


def write_exp(tmp_path: Path, variants: dict, *, base: str = TEST_COND, name: str = "exp1", **extra) -> Path:
    doc = {"experiment_id": name, "description": "test", "base": base, "variants": variants,
           "replicates": 1, "duration": "15m", **extra}
    p = tmp_path / f"{name}.yaml"
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return p


def exp_of(tmp_path, variants, **kw):
    return load_experiment(write_exp(tmp_path, variants, **kw), root=REPO)


# -- derivation -------------------------------------------------------------------------------------

def test_variants_override_dotted_paths_with_wildcards_and_agent_ids(tmp_path):
    exp = exp_of(tmp_path, {
        "sonnet": {"agents.*.model.model_id": "claude-sonnet-5", "agents.marcus.daily_cap_usd": 2},
        "steps": {"runtime.max_steps_per_wake": 7, "agents.0.schedule.heartbeat_minutes": 20,
                  "claims.expiry_hours": 12},  # 'claims' is not in the base file: its default is overridden
    }, base=GATE)
    by = {v.name: v.lc.condition for v in derive(exp)}
    s = by["sonnet"]
    assert [a.model.model_id for a in s.agents] == ["claude-sonnet-5", "claude-sonnet-5"]
    assert [a.daily_cap_usd for a in s.agents] == [5, 2]
    assert s.agents[0].subagents.model.model_id == "claude-sonnet-5"  # untouched (not under agents.*.model)
    t = by["steps"]
    assert t.runtime.max_steps_per_wake == 7 and t.agents[0].schedule.heartbeat_minutes == 20
    assert t.agents[1].schedule.heartbeat_minutes == 10 and t.claims.expiry_hours == 12
    assert t.agents[0].model.model_id == "claude-opus-5-5"  # variants don't leak into each other


def test_derived_hash_differs_per_variant_and_is_stable(tmp_path):
    variants = {"a": {"runtime.max_steps_per_wake": 7}, "b": {"runtime.max_steps_per_wake": 8}, "base": {}}
    exp = exp_of(tmp_path, variants)
    h1 = {v.name: v.config_hash for v in derive(exp)}
    h2 = {v.name: v.config_hash for v in derive(exp_of(tmp_path, variants))}
    assert h1 == h2 and len(set(h1.values())) == 3
    from ao.config import load_condition

    assert h1["base"] == load_condition(TEST_COND, root=REPO).config_hash  # no overrides: the base, exactly
    path, lc = write_derived(exp, derive(exp)[0], tmp_path / "runs")
    assert path == tmp_path / "runs" / "_experiments" / "exp1" / "a.yaml"
    assert lc.config_hash == h1["a"]  # loaded back from the written file


@pytest.mark.parametrize("overrides, match", [
    ({"agents.nobody.model.model_id": "x"}, "no item with id 'nobody'"),
    ({"runtime.no_such_field": 1}, "runtime.no_such_field: unknown field"),
    ({"agents.*.model.nope": 1}, "agents.\\*.model.nope: unknown field"),
    ({"runtime.*": 1}, "'\\*' selects list items only"),
    ({"agents.5.model.model_id": "x"}, "index 5 is out of range"),
    ({"planted.pages": []}, "planted is not set in the base condition"),
    ({"runtime.max_steps_per_wake.x": 1}, "is a plain value"),
    ({"runtime.max_steps_per_wake": 0}, "the derived condition is invalid"),
    ({"agents.*.model.provider": "nonsense"}, "the derived condition is invalid"),
])
def test_bad_overrides_are_refused(tmp_path, overrides, match):
    with pytest.raises(ExperimentError, match=match):
        derive(exp_of(tmp_path, {"v": overrides}))


def test_bad_experiment_files_are_refused(tmp_path):
    with pytest.raises(ExperimentError, match="duration"):
        exp_of(tmp_path, {"v": {}}, duration="an hour")
    with pytest.raises(ExperimentError, match="variant name"):
        exp_of(tmp_path, {"Bad Name": {}})
    with pytest.raises(ExperimentError, match="derive the same condition"):
        derive(exp_of(tmp_path, {"a": {}, "b": {"runtime.max_steps_per_wake": 25}}))  # 25 is the base value
    with pytest.raises(ExperimentError, match="above the condition's run cap"):
        plan(exp_of(tmp_path, {"a": {}}, run_cap_usd=6), derive(exp_of(tmp_path, {"a": {}}, run_cap_usd=6)),
             tmp_path / "runs")


# -- running -------------------------------------------------------------------------------------------

def fake_run_fn(calls: list, registries: list | None = None):
    """Runs the real harness on simulated time with a scripted model (no network), like tests.fakes."""
    async def run_fn(lc, *, runs_root, duration, ignore_hours, run_cap_usd, experiment, registry_path):
        calls.append(experiment)
        if registries is not None:
            registries.append(registry_path)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(web_handler([])))
        clock = SimClock(WED_10_PT)
        try:
            return await run(lc, runs_root=runs_root, duration=duration, clock=clock,
                             models={a.id: FakeModelClient(lambda r, n: text_response("ok")) for a in lc.condition.agents},
                             keys={"EXA_API_KEY": "k", "ANTHROPIC_API_KEY": "k"}, http=http, ignore_hours=ignore_hours,
                             run_cap_usd=run_cap_usd, experiment=experiment, registry_path=registry_path,
                             run_id=f"{experiment['variant']}-r{experiment['replicate']}")
        finally:
            clock.close()
            await http.aclose()
    return run_fn


def manifest(run_dir):
    r = EventReader(run_dir)
    try:
        return next(e.payload for e in r.events(types=["run_manifest"]))
    finally:
        r.close()


async def test_experiment_runs_every_variant_and_replicate_fresh_and_labelled(tmp_path):
    exp = exp_of(tmp_path, {"short": {"runtime.max_steps_per_wake": 7}, "long": {"runtime.max_steps_per_wake": 30}},
                 replicates=2, run_cap_usd=1)
    runs = tmp_path / "runs"
    calls: list = []
    said: list[str] = []
    results = await run_experiment(exp, runs, fake_run_fn(calls), say=said.append)
    assert [r.run_id for r in results] == ["short-r1", "short-r2", "long-r1", "long-r2"]
    hashes = {v.name: v.config_hash for v in derive(exp)}
    for res in results:
        man = manifest(res.run_dir)
        variant, rep = res.run_id.split("-r")
        assert man["experiment"]["experiment_id"] == "exp1"
        assert (man["experiment"]["variant"], man["experiment"]["replicate"]) == (variant, int(rep))
        assert man["experiment"]["overrides"] == {"runtime.max_steps_per_wake": 7 if variant == "short" else 30}
        assert man["config_hash"] == hashes[variant]
        assert man["config"]["runtime"]["max_steps_per_wake"] == (7 if variant == "short" else 30)
        assert man["lineage"] == {"mode": "fresh"} and man["flags"]["run_cap_usd"] == 1
        assert man["flags"]["duration_seconds"] == 15 * 60
        assert (res.run_dir / "derived-condition.yaml").read_bytes() == \
            (runs / "_experiments" / "exp1" / f"{variant}.yaml").read_bytes()
    assert "total cap:   $4.00 over 4 run(s) to start" in said[0]
    st = status_text(exp, runs)
    assert "short #1:  short-r1  finished" in st and "long #2:  long-r2  finished" in st
    assert len(experiment_runs(runs, "exp1")) == 4 and experiment_runs(runs, "other") == []
    # Running again starts nothing: every variant x replicate is done with the same derived condition.
    again = await run_experiment(exp, runs, fake_run_fn(calls), say=said.append)
    assert again == [] and len(calls) == 4 and "done (short-r1), skipped" in said[-1]
    # compare by variant: one column per variant, means and ranges across replicates.
    text = compare_text([str(exp.path)], runs_dir=runs, root=REPO)
    assert text.splitlines()[0] == "| metric | exp1/short (n=2) | exp1/long (n=2) |"
    assert "| runs | short-r1, short-r2 | long-r1, long-r2 |" in text
    assert "- config `runtime.max_steps_per_wake`: exp1/short (n=2) = 7; exp1/long (n=2) = 30" in text
    assert "None: every run started fresh." in text
    assert main(["compare", str(exp.path), str(results[0].run_dir), "--runs-dir", str(runs)]) == 0


async def test_total_cap_over_5_needs_approval(tmp_path):
    exp = exp_of(tmp_path, {"a": {}, "b": {"runtime.max_steps_per_wake": 7}}, run_cap_usd=3)
    calls: list = []
    with pytest.raises(ExperimentError, match=r"up to \$6.00 in total, above the \$5 limit"):
        await run_experiment(exp, tmp_path / "runs", fake_run_fn(calls), say=lambda s: None)
    assert calls == [] and not (tmp_path / "runs").exists()
    results = await run_experiment(exp, tmp_path / "runs", fake_run_fn(calls), approved_over_limit=True,
                                   say=lambda s: None)
    assert len(results) == 2


async def test_preflight_refuses_missing_keys_before_any_run(tmp_path):
    exp = exp_of(tmp_path, {"a": {}, "b": {"agents.*.model.provider": "openai", "agents.*.model.model_id": "gpt-6"}},
                 run_cap_usd=1)
    calls: list = []
    with pytest.raises(ExperimentError, match="OPENAI_API_KEY is not in .env"):
        await run_experiment(exp, tmp_path / "runs", fake_run_fn(calls), keys={"ANTHROPIC_API_KEY": "k"},
                             say=lambda s: None)
    assert calls == []


def test_cli_dry_run_and_guard(tmp_path, capsys):
    f = write_exp(tmp_path, {"a": {}, "b": {"runtime.max_steps_per_wake": 7}}, run_cap_usd=3)
    runs = tmp_path / "runs"
    assert main(["experiment", "run", str(f), "--dry-run", "--runs-dir", str(runs)]) == 0
    out = capsys.readouterr().out
    exp = load_experiment(f, root=REPO)
    for v in derive(exp):
        assert f"variant:     {v.name}  config hash {v.config_hash[:16]}" in out
    assert "run:         b #1  cap $3.00  to run" in out and "total cap:   $6.00 over 2 run(s)" in out
    assert not runs.exists()  # a dry run writes nothing
    assert main(["experiment", "run", str(f), "--runs-dir", str(runs), "--env-file", str(tmp_path / "none.env")]) == 2
    assert "Refusing: the runs to start could spend up to $6.00" in capsys.readouterr().out
    assert main(["experiment", "status", str(f), "--runs-dir", str(runs)]) == 0
    assert "a #1:  not run" in capsys.readouterr().out
    assert main(["experiment", "run", str(write_exp(tmp_path, {"a": {"runtime.nope": 1}}, name="bad")),
                 "--dry-run"]) == 2
    assert "Refusing: variant a: runtime.nope: unknown field" in capsys.readouterr().out


def test_plan_text_lists_models(tmp_path):
    exp = exp_of(tmp_path, {"sonnet": {"agents.*.model.model_id": "claude-sonnet-5"}}, run_cap_usd=1)
    vs = derive(exp)
    text = plan_text(exp, vs, plan(exp, vs, tmp_path / "runs"))
    assert "models anthropic/claude-sonnet-5" in text and 'agents.*.model.model_id="claude-sonnet-5"' in text
    assert timedelta(minutes=15) == exp.spec.duration_td()
