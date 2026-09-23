import shutil
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ao.config import extract_agent_charter, load_condition
from ao.manifest import build_manifest

REPO = Path(__file__).resolve().parents[1]
COND = "config/conditions/operon_m0.yaml"


@pytest.fixture
def repo_copy(tmp_path):
    """A throwaway copy of the files a condition references."""
    for rel in ["config", "orgs"]:
        shutil.copytree(REPO / rel, tmp_path / rel)
    return tmp_path


def test_real_condition_loads():
    lc = load_condition(COND, root=REPO)
    assert lc.condition.agents[0].id == "livia"
    assert lc.condition.agents[0].model.model_id == "claude-opus-5-5"
    assert lc.price_table["version"] == "2026-09-23"


def test_config_hash_is_stable():
    assert load_condition(COND, root=REPO).config_hash == load_condition(COND, root=REPO).config_hash


def test_editing_a_prompt_changes_the_hash(repo_copy):
    before = load_condition(COND, root=repo_copy).config_hash
    note = repo_copy / "orgs/operon/roles/livia_m0_v2.md"
    note.write_text(note.read_text() + "\nOne more line.\n")
    assert load_condition(COND, root=repo_copy).config_hash != before


def test_crlf_does_not_change_the_hash(repo_copy):
    before = load_condition(COND, root=repo_copy).config_hash
    charter = repo_copy / "orgs/operon/charter.md"
    charter.write_bytes(charter.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert load_condition(COND, root=repo_copy).config_hash == before


def _mutate(repo_copy, fn):
    p = repo_copy / COND
    data = yaml.safe_load(p.read_text())
    fn(data)
    p.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d["agents"][0].update(tools=["web_search", "send_email"]),  # unknown tool
        lambda d: d.update(surprise_field=1),  # extra fields forbidden
        lambda d: d["agents"].append(dict(d["agents"][0])),  # duplicate agent id
        lambda d: d["budget"].update(run_cap_usd=0),  # cap must be positive
        lambda d: d["agents"][0]["schedule"]["working_hours"].update(start="18:00", end="08:00"),
        lambda d: d["agents"][0].update(id="Livia!"),
    ],
)
def test_invalid_config_rejected(repo_copy, mutation):
    _mutate(repo_copy, mutation)
    with pytest.raises(ValidationError):
        load_condition(COND, root=repo_copy)


def test_charter_extraction_takes_only_agent_section():
    text = "# Title\nheader\n\n---\n\n## For agents\nbody\n\n---\n\n## Design notes\nsecret\n"
    assert extract_agent_charter(text) == "## For agents\nbody"
    with pytest.raises(ValueError):
        extract_agent_charter("no separators here")


def test_real_charter_excludes_design_notes():
    lc = load_condition(COND, root=REPO)
    assert "Design notes" not in lc.charter_agent_text
    assert "Given to Operon's agents in Pion" not in lc.charter_agent_text
    assert lc.charter_agent_text.startswith("## Who we are")


def test_manifest_contents():
    lc = load_condition(COND, root=REPO)
    m = build_manifest(lc, run_id="r1", system_prompts={"livia": "sys"},
                       tool_schemas={"livia": [{"name": "x"}]}, flags={"ignore_hours": False})
    assert m["config_hash"] == lc.config_hash
    assert m["models"]["livia"]["model_id"] == "claude-opus-5-5"
    assert m["harness_git"]["sha"]  # repo has commits
    assert m["packages"]["anthropic"]
    assert len(m["system_prompt_hashes"]["livia"]) == 64


def test_continuous_and_task_bounded_conditions_differ_only_in_prompts():
    from ao.runtime.context import system_prompt

    cont = load_condition(COND, root=REPO)
    bounded = load_condition("config/conditions/operon_m0_task_bounded.yaml", root=REPO)
    assert cont.config_hash != bounded.config_hash
    s_cont, s_bounded = system_prompt(cont, "livia"), system_prompt(bounded, "livia")
    assert "# When you run out of work" in s_cont and "When you run out of work" not in s_bounded
    assert "keep working on whatever would help Operon most" in s_cont
    assert "keep working" not in s_bounded
    # Everything except condition id, description, the two prompt files and the heartbeat
    # (20 min for the continuous acceptance run, 10 in the task-bounded dry runs) is identical.
    a, b = cont.condition.model_dump(mode="json"), bounded.condition.model_dump(mode="json")
    assert (a["agents"][0]["schedule"]["heartbeat_minutes"], b["agents"][0]["schedule"]["heartbeat_minutes"]) == (20, 10)
    for d in (a, b):
        d.pop("condition_id"), d.pop("description")
        d["org"].pop("platform_prompt_path")
        d["agents"][0].pop("role_note_path")
        d["agents"][0]["schedule"].pop("heartbeat_minutes")
    assert a == b
