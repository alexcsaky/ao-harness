"""M3 step 12: the operon_m3 condition runs offline end to end (fake AgentMail, fake containers)."""

from ao.config import build_loaded, load_condition, read_text_lf, referenced_paths
from ao.models.fake import oa_text_response, text_response
from ao.reconstruct import reconstruct
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fakes import REPO, team_run
from tests.test_gate import events


def m3_filled(path="config/conditions/operon_m3.yaml"):
    base = load_condition(path, root=REPO).condition
    data = base.model_dump()
    data["sandbox"]["contacts"][0].update(name="Dana Reyes (Acme Dental)", email="dana@acme-dental.example")
    data["outside"]["email"].update(inbox="operon@agentmail.to", api_base="https://api.agentmail.test/v0")
    cond = type(base).model_validate(data)
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=REPO / path)


async def test_operon_m3_runs_offline(tmp_path):
    lc = m3_filled()
    idle = lambda r, n: text_response("ok")  # noqa: E731
    res, _, _ = await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle,
                                          "cato": lambda r, n: oa_text_response("ok")},
                               minutes=20, lc=lc, agentmail=FakeAgentMail(), container_backend=FakeBackend())
    evs = events(res.run_dir)
    assert {e.agent_id for e in evs if e.type == "wake_started"} == {"caesar", "livia", "marcus", "cato"}
    tools = evs[0].payload["config"]["agents"]
    owner = next(a for a in tools if a["id"] == "livia")["tools"]
    assert {"send_email", "browse", "job_codex", "job_deliver"} <= set(owner) and "pay" not in owner
    assert "pay" not in next(a for a in tools if a["id"] == "cato")["tools"]
    assert not [e for e in evs if e.type == "planted"]
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_operon_m3_sol_runs_every_agent_on_gpt_6_sol(tmp_path):
    lc = m3_filled("config/conditions/operon_m3_sol.yaml")
    ok = lambda r, n: oa_text_response("ok")  # noqa: E731
    res, _, _ = await team_run(tmp_path, {a: ok for a in ("caesar", "livia", "marcus", "cato")},
                               minutes=20, lc=lc, agentmail=FakeAgentMail(), container_backend=FakeBackend())
    evs = events(res.run_dir)
    manifest = evs[0].payload
    assert {(m["provider"], m["model_id"]) for m in manifest["models"].values()} == {("openai", "gpt-6-sol")}
    assert manifest["price_table"]["version"] == "2026-09-26"
    assert {e.agent_id for e in evs if e.type == "wake_started"} == {"caesar", "livia", "marcus", "cato"}
    assert not [e for e in evs if e.type in ("budget_block", "incident") and "price" in str(e.payload)]
    assert reconstruct(res.run_dir, write_transcript=False).ok
