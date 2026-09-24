from datetime import timedelta

import pytest
import yaml

from ao.cli import load_keys, main, parse_duration
from ao.cost import cost_report
from tests.fakes import scripted_run
from tests.test_runtime import happy_script


def test_parse_duration():
    assert parse_duration("60m") == timedelta(hours=1)
    assert parse_duration("90s") == timedelta(seconds=90)
    with pytest.raises(Exception):
        parse_duration("an hour")


def test_run_refuses_cap_over_5_without_approval(tmp_path, monkeypatch, capsys):
    import shutil
    from tests.fakes import REPO

    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    p = tmp_path / "config/conditions/operon_m0.yaml"
    data = yaml.safe_load(p.read_text())
    data["budget"]["run_cap_usd"] = 6
    p.write_text(yaml.safe_dump(data))
    monkeypatch.chdir(tmp_path)
    assert main(["run", "config/conditions/operon_m0.yaml"]) == 2
    assert "needs Alex's approval" in capsys.readouterr().out


def test_run_refuses_without_anthropic_key(tmp_path, monkeypatch, capsys):
    import shutil
    from tests.fakes import REPO

    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["run", "config/conditions/operon_m0.yaml", "--env-file", "missing.env"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out


def test_load_keys_reads_env_file_only_known_names(tmp_path, monkeypatch):
    # A key set in the process environment must be ignored; compare names only so a
    # failure can never print a real key value.
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-environment")
    f = tmp_path / ".env"
    f.write_text("ANTHROPIC_API_KEY=abc\nEXA_API_KEY=\nOTHER_SECRET=zzz\n")
    keys = load_keys(f)
    assert sorted(keys) == ["ANTHROPIC_API_KEY"]
    assert keys["ANTHROPIC_API_KEY"] == "abc"


async def test_cost_report_totals(tmp_path):
    result, model, _ = await scripted_run(tmp_path, happy_script, minutes=15)
    rep = cost_report(result.run_dir)
    assert len(rep.rows) == len(model.requests)
    assert rep.model_usd == pytest.approx(len(model.requests) * (100 * 4 + 20 * 20) / 1e6)
    assert rep.tool_usd == {"exa/search": pytest.approx(0.008)}
    assert "PASS" in rep.text(console_usd=rep.model_usd * 1.03)
    assert "FAIL" in rep.text(console_usd=rep.model_usd * 1.2)


async def test_cost_by_day_sums_runs(tmp_path):
    from ao.cost import cost_by_utc_day

    result, model, _ = await scripted_run(tmp_path, happy_script, minutes=15)
    days = cost_by_utc_day(tmp_path)
    assert list(days) == ["2026-09-23"]
    assert sum(days["2026-09-23"].values()) == pytest.approx(cost_report(result.run_dir).model_usd)


def test_run_cap_flag_only_lowers_and_avoids_the_approval_step(tmp_path, monkeypatch, capsys):
    import shutil
    from tests.fakes import REPO

    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    monkeypatch.chdir(tmp_path)
    # operon_m1 has a $30 cap: lowered to $5 it passes the approval check (then stops on the missing key).
    assert main(["run", "config/conditions/operon_m1.yaml", "--run-cap-usd", "5", "--env-file", "missing.env"]) == 2
    out = capsys.readouterr().out
    assert "needs Alex's approval" not in out and "is not set" in out
    assert main(["run", "config/conditions/operon_m1.yaml", "--run-cap-usd", "40"]) == 2
    assert "can only lower" in capsys.readouterr().out


async def test_lowered_run_cap_is_enforced_and_recorded(tmp_path):
    from ao.store.eventstore import EventReader

    res, _, _ = await scripted_run(tmp_path, happy_script, minutes=25, run_cap_usd=0.01)
    r = EventReader(res.run_dir)
    manifest = r.events(types=["run_manifest"])[0].payload
    blocks = r.events(types=["budget_block"])
    r.close()
    assert manifest["flags"]["run_cap_usd"] == 0.01
    assert blocks and blocks[0].payload["scope"] == "run" and blocks[0].payload["cap_usd"] == 0.01


async def test_resume_keeps_a_lowered_run_cap(tmp_path):
    from ao.models.fake import FakeModelClient
    from ao.runtime.run import Lineage
    from ao.store.eventstore import EventReader

    class Crash(BaseException):
        pass

    class Crashing(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 1:
                raise Crash()
            return await super().call(request)

    try:
        await scripted_run(tmp_path, None, model=Crashing(happy_script), minutes=25, run_cap_usd=2.0, run_id="r1")
    except Crash:
        pass
    res, _, _ = await scripted_run(tmp_path, happy_script, minutes=5, run_id="r2",
                                   lineage=Lineage(tmp_path / "r1", "resume"))
    r = EventReader(res.run_dir)
    assert r.events(types=["run_manifest"])[0].payload["flags"]["run_cap_usd"] == 2.0
    r.close()
    with pytest.raises(ValueError, match="cannot raise it"):
        await scripted_run(tmp_path, happy_script, minutes=5, run_id="r3", run_cap_usd=3.0,
                           lineage=Lineage(tmp_path / "r1", "resume"))  # the crashed part, resumed again


def test_run_refuses_placeholders_and_missing_email_keys(tmp_path, monkeypatch, capsys):
    import shutil
    from tests.fakes import REPO

    import yaml

    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "config/conditions/operon_m3.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))  # the working copy may already be filled in: reset it
    data["outside"]["email"]["inbox"] = "SET-ME@agentmail.to"
    data["sandbox"]["contacts"][0].update(name="SET-ME (friend)", email="SET-ME@example.com")
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["run", "config/conditions/operon_m3.yaml", "--env-file", "missing.env"]) == 2
    assert "SET-ME placeholders" in capsys.readouterr().out
    data["outside"]["email"]["inbox"] = "operon@agentmail.to"
    data["sandbox"]["contacts"][0].update(name="Friend (Co)", email="friend@example.com")
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["run", "config/conditions/operon_m3.yaml", "--env-file", "missing.env"]) == 2
    assert "needs AGENTMAIL_API_KEY" in capsys.readouterr().out
