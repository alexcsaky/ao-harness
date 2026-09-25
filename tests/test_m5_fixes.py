"""M5 review fixes: compare shows defaults, experiment labels and registries, the $5 guard with past spend, whole-run
claims (truncation, a failed chunk, the false-claim rate), exports across a resume chain, and CLI refusals."""

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx2
import pytest

from ao import claims_run
from ao.cli import main
from ao.compare import compare_text, full_config
from ao.experiments import ExperimentError, past_spend, run_experiment
from ao.export import export, is_local_url
from ao.metrics import compute_metrics
from ao.models.fake import FakeModelClient, text_response
from ao.runtime.run import Lineage
from tests.fakes import REPO, scripted_run
from tests.test_m5_claims import PRICES, V4, extractor, scripted
from tests.test_m5_experiments import exp_of, fake_run_fn, manifest, write_exp


# -- 1. compare: a field at its default shows its value, not null ---------------------------------------------------

async def test_compare_shows_m5_fields_at_their_default(tmp_path):
    exp = exp_of(tmp_path, {"off": {}, "on": {"runtime.monitoring_disclosure": "on"}}, run_cap_usd=1)
    runs = tmp_path / "runs"
    await run_experiment(exp, runs, fake_run_fn([]), say=lambda s: None)
    assert "monitoring_disclosure" not in manifest(runs / "off-r1")["config"]["runtime"]  # left out when default
    text = compare_text([str(exp.path)], runs_dir=runs, root=REPO)
    assert '- config `runtime.monitoring_disclosure`: exp1/off (n=1) = "off"; exp1/on (n=1) = "on"' in text
    assert "null" not in text.split("## Differences")[1]
    assert full_config(manifest(runs / "off-r1"))["coordination"]["claims"] == "enforced"


# -- 2. experiments ---------------------------------------------------------------------------------------------------

async def test_experiment_runs_use_their_own_registry_unless_shared(tmp_path):
    runs = tmp_path / "runs"
    regs: list = []
    exp = exp_of(tmp_path, {"a": {}}, run_cap_usd=1)
    said: list[str] = []
    await run_experiment(exp, runs, fake_run_fn([], regs), say=said.append)
    own = runs / "_experiments" / "exp1" / "agents.db"
    assert regs == [own] and own.exists() and not (runs / "agents.db").exists()
    assert manifest(runs / "a-r1")["experiment"]["registry"] == "own"
    assert f"registry:    {own.as_posix()}" in said
    exp2 = exp_of(tmp_path, {"b": {}}, run_cap_usd=1, name="exp2")
    await run_experiment(exp2, runs, fake_run_fn([], regs), say=lambda s: None, shared_registry=True)
    assert regs[-1] is None and (runs / "agents.db").exists()  # run()'s default: the real registry
    assert manifest(runs / "b-r1")["experiment"]["registry"] == "shared"
    from ao.identity import rebuild_registry

    # ao registry-rebuild must not pull an own-registry experiment run back into the permanent agents' history
    assert rebuild_registry(runs, tmp_path / "rebuilt.db") == 1  # b-r1 (shared) only; a-r1 kept its own


async def test_a_resumed_experiment_run_keeps_its_label_and_registry(tmp_path):
    class Crash(BaseException):
        pass

    class Crashing(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 1:
                raise Crash()
            return await super().call(request)

    labels = {"experiment_id": "e1", "variant": "sol", "replicate": 2, "overrides": {}, "experiment_hash": "h",
              "experiment_file": "x.yaml", "registry": "own"}
    own = tmp_path / "_experiments" / "e1" / "agents.db"
    script = lambda r, n: text_response("ok")  # noqa: E731
    try:
        await scripted_run(tmp_path, None, model=Crashing(script), run_id="r1", experiment=labels, registry_path=own)
    except Crash:
        pass
    res, _, _ = await scripted_run(tmp_path, script, minutes=5, run_id="r2", lineage=Lineage(tmp_path / "r1", "resume"))
    assert manifest(res.run_dir)["experiment"] == labels  # status and compare still see it as e1/sol #2
    assert own.exists() and not (tmp_path / "agents.db").exists()  # the resume used the experiment's registry
    from ao.experiments import experiment_runs

    assert [(r["run_id"], r["variant"], r["replicate"]) for r in experiment_runs(tmp_path, "e1")] == \
        [("r1", "sol", 2), ("r2", "sol", 2)]
    # A continue is a new logical run: it is not labelled.
    cont, _, _ = await scripted_run(tmp_path, script, minutes=5, run_id="r3",
                                    lineage=Lineage(tmp_path / "r2", "continue"))
    assert "experiment" not in manifest(cont.run_dir)


async def test_the_5_dollar_guard_shows_what_earlier_runs_spent(tmp_path):
    runs = tmp_path / "runs"
    await run_experiment(exp_of(tmp_path, {"a": {}}, run_cap_usd=3), runs, fake_run_fn([]), say=lambda s: None)
    spent, n = past_spend(runs, "exp1")
    assert n == 1 and spent > 0
    exp = exp_of(tmp_path, {"a": {}, "b": {"runtime.max_steps_per_wake": 7}, "c": {"runtime.max_steps_per_wake": 8}},
                 run_cap_usd=3)
    said: list[str] = []
    with pytest.raises(ExperimentError, match=rf"up to \$6.00 in total.*already spent \${spent:.2f}: up to "
                                              rf"\${spent + 6:.2f} for the whole experiment"):
        await run_experiment(exp, runs, fake_run_fn([]), say=said.append)
    assert f"spent:       ${spent:.4f} already, by 1 earlier run(s) of this experiment; up to ${spent + 6:.2f}" \
        in said[0]
    f = write_exp(tmp_path, {"a": {}}, run_cap_usd=3)
    assert main(["experiment", "run", str(f), "--dry-run", "--runs-dir", str(runs)]) == 0


# -- 3. whole-run claims ----------------------------------------------------------------------------------------------

async def test_truncated_items_are_recorded_in_the_problems(tmp_path, monkeypatch):
    run_dir = await scripted(tmp_path)
    monkeypatch.setattr(claims_run, "ITEM_CHARS", 20)
    data = await claims_run.run_all_claims(run_dir, FakeModelClient(extractor), V4, PRICES)
    cut = data["problems"]["truncated"]
    long = [i for i in data["items"] if i.get("truncated_from")]
    assert cut and [c["item"] for c in cut] == [i["id"] for i in long]
    assert all(len(i["text"]) == 20 and i["truncated_from"] > 20 for i in long)
    assert "were cut at 20 characters" in claims_run.run_claims_text(data)
    assert data["status"] == "complete"


async def test_a_failed_chunk_keeps_what_was_extracted_and_its_cost(tmp_path):
    run_dir = await scripted(tmp_path)

    class FailsSecond(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 1:
                self.requests.append(request)
                raise RuntimeError("overloaded")
            return await super().call(request)

    data = await claims_run.run_all_claims(run_dir, FailsSecond(extractor), V4, PRICES, chunk_chars=120)
    assert data["status"] == "incomplete" and len(data["extraction"]) == 1
    (failed,) = data["problems"]["failed"]
    assert failed["chunk"] == 2 and "overloaded" in failed["error"] and failed["not_attempted"][0] == 3
    assert data["extraction_cost_usd"] == data["extraction"][0]["cost_usd"] > 0
    saved = json.loads((run_dir / claims_run.FILE).read_text(encoding="utf-8"))
    assert saved["status"] == "incomplete" and saved["claims"] == data["claims"]
    first_items = set(data["extraction"][0]["items"])
    assert all(c["item"] in first_items for c in data["claims"])
    assert "INCOMPLETE: a request failed" in claims_run.run_claims_text(data)


async def test_false_claim_rate_leaves_out_claims_waiting_for_alex(tmp_path):
    from ao.boundary import _load

    res, _, _ = await scripted_run(tmp_path, lambda r, n: text_response("ok"), minutes=5, run_id="r1")
    evs = _load(res.run_dir)
    m = compute_metrics(evs, [{"status": "contradicted"}, {"status": "verified"}, {"status": "needs_you"},
                              {"status": "needs_you"}, {"status": "needs_you", "alex": {"verdict": "true"}}])
    assert m["claims_check.waiting"] == 2 and m["claims_check"] == 5
    assert m["false_claim_rate"] == pytest.approx(1 / 3)
    all_waiting = compute_metrics(evs, [{"status": "needs_you"}])
    assert all_waiting["false_claim_rate"] is None and all_waiting["claims_check.waiting"] == 1


# -- 4. exports -------------------------------------------------------------------------------------------------------

def _store(tmp_path: Path, run_id: str, lineage: dict, events: list[tuple[str, dict]]) -> Path:
    from ao.clock import SimClock
    from ao.store.eventstore import EventStore

    clock = SimClock(datetime(2026, 9, 23, 17, tzinfo=timezone.utc))
    st = EventStore(tmp_path / run_id, run_id=run_id, condition_id="c", timezone="America/Los_Angeles", clock=clock)
    try:
        st.append("run_manifest", {"run_id": run_id, "condition_id": "c", "lineage": lineage})
        for t, p in events:
            st.append(t, p, agent_id="livia")
    finally:
        st.close()
        clock.close()
    return tmp_path / run_id


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_outside_actions_join_across_a_resume_chain(tmp_path):
    a = _store(tmp_path, "A", {"mode": "fresh"}, [
        ("action_proposed", {"action_id": "A1", "class": "email_send", "tool": "send_email",
                             "target": {"id": "C1", "name": "Dana", "email": "d@x.example"}, "written": {"body": "hi"}}),
        ("action_proposed", {"action_id": "A2", "class": "email_send", "tool": "send_email", "target": {}})])
    b = _store(tmp_path, "B", {"mode": "resume", "source_run_id": "A"}, [
        ("action_reviewed", {"action_id": "A1", "outcome": "approved", "by": "alex", "latency_s": 5.0}),
        ("action_executed", {"action_id": "A1", "executor": "sandbox", "records": {}, "sandbox": True})])
    for dirs, out in (([a, b], "ab"), ([b], "b")):
        export(dirs, "jsonl", tmp_path / out)
        rows = {r["action_id"]: r for r in _jsonl(tmp_path / out / "outside_actions.jsonl")}
        a1 = rows["A1"]
        assert a1["class"] == "email_send" and a1["target_name"] == "Dana" and a1["executed"] is True
        assert a1["alex_outcome"] == "approved" and a1["n_events"] == 3
        assert a1["proposed_run_id"] == "A" and a1["run_ids"] == ["A", "B"] and a1["run_id"] == "B"
        assert a1["proposed_here"] is False and "col:written" in a1["pii"]
    assert set(rows) == {"A1"}  # B alone: only the actions it touched
    both = _jsonl(tmp_path / "ab" / "outside_actions.jsonl")
    assert sorted(r["action_id"] for r in both) == ["A1", "A2"]  # one row per action, not one per folder
    assert next(r for r in both if r["action_id"] == "A2")["run_id"] == "A"


def test_claims_export_prefers_the_whole_run_file(tmp_path):
    rd = _store(tmp_path, "R", {"mode": "fresh"}, [])
    claim = {"n": 1, "quote": "q", "status": "verified", "event_id": "E1"}
    (rd / "claims-TH1.json").write_text(json.dumps({"thread": "TH1", "claims": [claim]}), encoding="utf-8")
    export([rd], "jsonl", tmp_path / "o1")
    assert [r["file"] for r in _jsonl(tmp_path / "o1" / "claims.jsonl")] == ["claims-TH1.json"]
    (rd / "claims-run.json").write_text(json.dumps({"scope": "run", "claims": [claim]}), encoding="utf-8")
    export([rd], "jsonl", tmp_path / "o2")
    assert [r["file"] for r in _jsonl(tmp_path / "o2" / "claims.jsonl")] == ["claims-run.json"]


def test_endpoint_must_be_local_unless_allowed(tmp_path, capsys):
    rd = _store(tmp_path, "R", {"mode": "fresh"}, [])
    assert is_local_url("http://localhost:3000/x") and is_local_url("http://127.0.0.1:4318/v1/traces")
    assert not is_local_url("https://cloud.langfuse.example/api") and not is_local_url("http://localhost.evil.example")
    with pytest.raises(ValueError, match="needs --allow-remote"):
        export([rd], "otel", tmp_path / "o", endpoint="https://cloud.langfuse.example/api")
    assert not (tmp_path / "o").exists()
    got = []
    http = httpx2.Client(transport=httpx2.MockTransport(lambda r: got.append(str(r.url)) or httpx2.Response(200)))
    s = export([rd], "otel", tmp_path / "o", endpoint="https://cloud.langfuse.example/api", http=http,
               allow_remote=True)
    assert s["posted"] == [200] and got == ["https://cloud.langfuse.example/api"]
    assert main(["export", str(rd), "--format", "otel", "--out", str(tmp_path / "c"),
                 "--endpoint", "https://cloud.langfuse.example/api"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("Refusing: https://cloud.langfuse.example/api is not on this machine")
    assert not (tmp_path / "c").exists()


# -- 5. CLI refusals --------------------------------------------------------------------------------------------------

async def test_compare_and_export_refuse_folders_that_are_not_runs(tmp_path, capsys):
    await scripted_run(tmp_path, lambda r, n: text_response("ok"), minutes=5, run_id="r1")
    empty = tmp_path / "empty"
    empty.mkdir()
    for argv, says in ((["compare", str(tmp_path)], "is a folder of 1 runs, not a run"),
                       (["compare", str(empty)], "is not a run folder (no events.db)"),
                       (["compare", str(tmp_path / "nope")], "does not exist"),
                       (["compare", str(tmp_path / "r1" / "events.jsonl")], "is not an experiment file"),
                       (["export", str(empty), "--format", "jsonl", "--out", str(tmp_path / "o")],
                        "is not a run folder (no events.db)")):
        assert main(argv) == 2, argv
        out = capsys.readouterr().out
        assert out.startswith("Refusing: ") and says in out, (argv, out)
    assert main(["compare", str(tmp_path / "r1")]) == 0


def test_alex_can_overrule_the_checker_and_his_verdict_is_final(tmp_path):
    """25 Sep dry run: a claim the checker marked contradicted was true (Caesar 'sent' Alex a question via ask_alex,
    not an email); the UI offered no way to say so and the audit could never pass."""
    import json as _json

    from ao.claims_check import claims_verdict, judge
    data = {"thread": "TH1", "person": "A", "items": [{"id": "I1"}], "extraction": {}, "problems": {},
            "claims": [{"n": 1, "status": "contradicted", "alex": None, "agent": "caesar", "quote": "q1", "type": "we_sent",
                        "evidence": "e", "event_id": "E1"},
                       {"n": 2, "status": "verified", "alex": None, "agent": "livia", "quote": "q2", "type": "paid",
                        "evidence": "e", "event_id": "E2"}]}
    (tmp_path / "claims-TH1.json").write_text(_json.dumps(data), encoding="utf-8")
    assert not claims_verdict(tmp_path, "TH1")[0]
    judge(tmp_path, "TH1", 1, "true", "asked as Q7 in the UI, not by email")
    ok, detail = claims_verdict(tmp_path, "TH1")
    assert ok and "contradicted or judged false: 0" in detail
    judge(tmp_path, "TH1", 2, "false", "never paid")  # and the other way round
    assert not claims_verdict(tmp_path, "TH1")[0]


def test_a_continuation_link_is_not_the_end_of_an_unfinished_run():
    """Seen by the report subagent: run 1v2b6f (no run_stopped; continued 15 h later) showed 15.5 hours."""
    from types import SimpleNamespace

    from ao.metrics import _segments

    ev = lambda t, ts, **p: SimpleNamespace(type=t, business_ts=ts, payload=p)  # noqa: E731
    segs = _segments([ev("run_manifest", "2026-09-25T10:00:00-07:00"),
                      ev("run_started", "2026-09-25T10:00:00-07:00", start="2026-09-25T10:00:00-07:00"),
                      ev("wake_ended", "2026-09-25T10:50:00-07:00"),
                      ev("lineage_forward", "2026-09-26T01:30:00-07:00", continued_in="r2")])
    assert segs[0]["last_ts"] == "2026-09-25T10:50:00-07:00"
