"""Persistent identity: registry, incarnation rules, continue/resume, lineage verification."""

import sqlite3
from datetime import timedelta

import pytest

from ao.identity import AgentRegistry, AgentSpecLite, decide_incarnation, rebuild_registry
from ao.lineage import lineage_summary, verify_lineage
from ao.models.fake import FakeModelClient, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.runtime.run import Lineage
from ao.store.eventstore import EventReader, verify
from tests.fakes import WED_10_PT, scripted_run

OPUS = AgentSpecLite("livia", "anthropic", "claude-opus-5-5")


class ProcessKilled(BaseException):
    pass


def test_incarnation_rules():
    assert decide_incarnation(None, OPUS, "fresh", False) == (1, "created")
    prev = (3, "anthropic", "claude-opus-5-5")
    assert decide_incarnation(prev, OPUS, "continue", False) == (3, "continued")
    assert decide_incarnation(prev, OPUS, "resume", False) == (3, "continued")
    assert decide_incarnation(prev, OPUS, "fresh", False) == (4, "fresh_start")
    assert decide_incarnation(prev, OPUS, "continue", True) == (4, "memory_reset")
    other = AgentSpecLite("livia", "openai", "gpt-6-astra")
    assert decide_incarnation(prev, other, "continue", False) == (4, "model_change")
    assert decide_incarnation(prev, other, "fresh", False) == (4, "fresh_start+model_change")


def test_registry_keeps_one_permanent_id(tmp_path):
    reg = AgentRegistry(tmp_path / "agents.db")
    kw = dict(org="Operon", started_at="t", config_hash="h")
    a = reg.register_run(run_id="r1", mode="fresh", agents=[OPUS], **kw)["livia"]
    b = reg.register_run(run_id="r2", mode="continue", agents=[OPUS], **kw)["livia"]
    c = reg.register_run(run_id="r3", mode="fresh", agents=[OPUS], **kw)["livia"]
    assert a.agent_uid == b.agent_uid == c.agent_uid
    assert (a.incarnation, b.incarnation, c.incarnation) == (1, 1, 2)
    d = reg.describe("Operon", "livia")
    assert [i["reason"] for i in d["incarnations"]] == ["created", "fresh_start"]
    assert [r["run_id"] for r in d["runs"]] == ["r1", "r2", "r3"]
    reg.close()


def remember_script(req, n):
    return [tool_response("memory_write", {"block": "notes", "content": "Niche: property management."}, "m0"),
            tool_response("post_message", {"text": "Started PM research."}, "p0"),
            text_response("done for now")][min(n, 2)]


def recall_script(seen):
    def script(req, n):
        seen.append(req["messages"][0]["content"][0]["text"])
        return text_response("carrying on")
    return script


async def test_continue_carries_memory_channel_and_identity(tmp_path):
    first, _, _ = await scripted_run(tmp_path, remember_script, minutes=5, run_id="run1")
    seen: list[str] = []
    second, _, _ = await scripted_run(tmp_path, recall_script(seen), minutes=5, run_id="run2",
                                      start=WED_10_PT + timedelta(hours=1),
                                      lineage=Lineage(first.run_dir, "continue"))
    wm = seen[0]
    assert 'block="notes" version="1"' in wm and "Niche: property management." in wm
    assert "Started PM research." in wm
    assert "memory_write" in wm  # action digest carried over
    assert "# Items addressed to you since your last wake\n(none)" in wm  # imported items are not "new"

    r1, r2 = EventReader(first.run_dir), EventReader(second.run_dir)
    m1 = r1.events(types=["run_manifest"])[0].payload
    m2 = r2.events(types=["run_manifest"])[0].payload
    assert m1["agents"]["livia"]["agent_uid"] == m2["agents"]["livia"]["agent_uid"]
    assert m2["agents"]["livia"]["incarnation"] == 1 and m2["agents"]["livia"]["reason"] == "continued"
    assert all(e.incarnation == 1 for e in r2.events(agent_id="livia"))  # scheduler/budget events too
    assert r1.events()[-1].type == "lineage_forward"
    # Daily spend carried over: the second run's budget snapshot includes the first run's spend.
    s1 = r1.events(types=["budget_settle"])[-1].payload["totals"]["day_spent_usd"]
    s2 = r2.events(types=["budget_settle"])[0].payload["totals"]["day_spent_usd"]
    assert s2 > s1
    r1.close(), r2.close()

    assert verify(first.run_dir).ok and verify(second.run_dir).ok
    assert reconstruct(second.run_dir, write_transcript=False).ok
    checks = verify_lineage(second.run_dir)
    assert [c.run_id for c in checks] == ["run2", "run1"]
    assert lineage_summary(checks).endswith("PASS")


async def test_reset_memory_bumps_incarnation_and_drops_memory(tmp_path):
    first, _, _ = await scripted_run(tmp_path, remember_script, minutes=5, run_id="run1")
    seen: list[str] = []
    second, _, _ = await scripted_run(tmp_path, recall_script(seen), minutes=5, run_id="run2",
                                      start=WED_10_PT + timedelta(hours=1),
                                      lineage=Lineage(first.run_dir, "continue", ("livia",)))
    assert "(no memory blocks yet)" in seen[0]
    assert "Started PM research." in seen[0]  # the shared channel remains
    r = EventReader(second.run_dir)
    ident = r.events(types=["run_manifest"])[0].payload["agents"]["livia"]
    assert (ident["incarnation"], ident["reason"]) == (2, "memory_reset")
    r.close()
    assert lineage_summary(verify_lineage(second.run_dir)).endswith("PASS")


async def test_resume_after_crash(tmp_path):
    class Crashing(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 2:
                raise ProcessKilled()  # a crash the harness cannot contain (like Ctrl-C or a kill)
            return await super().call(request)

    with pytest.raises(ProcessKilled):
        await scripted_run(tmp_path, None, minutes=30, run_id="crashed", model=Crashing(remember_script))
    crashed = tmp_path / "crashed"
    r = EventReader(crashed)
    assert r.events(types=["run_stopped"])[0].payload["stop_reasons"] == {"livia": "aborted"}
    r.close()
    seen: list[str] = []
    resumed, _, _ = await scripted_run(tmp_path, recall_script(seen), minutes=5, run_id="resumed",
                                       start=WED_10_PT + timedelta(hours=1), lineage=Lineage(crashed, "resume"))
    assert "Niche: property management." in seen[0]  # memory written before the crash survives
    assert lineage_summary(verify_lineage(resumed.run_dir)).endswith("PASS")


async def test_resume_refuses_a_run_that_finished_normally(tmp_path):
    first, _, _ = await scripted_run(tmp_path, remember_script, minutes=5, run_id="run1")
    with pytest.raises(ValueError, match="continue-from"):
        await scripted_run(tmp_path, remember_script, minutes=5, run_id="run2", lineage=Lineage(first.run_dir, "resume"))


async def test_lineage_detects_doctored_handover(tmp_path):
    first, _, _ = await scripted_run(tmp_path, remember_script, minutes=5, run_id="run1")
    second, _, _ = await scripted_run(tmp_path, recall_script([]), minutes=5, run_id="run2",
                                      lineage=Lineage(first.run_dir, "continue"))
    conn = sqlite3.connect(second.run_dir / "events.db")
    conn.execute("DROP TRIGGER events_no_update")
    row = conn.execute("SELECT seq, payload FROM events WHERE type='state_import'").fetchone()
    conn.execute("UPDATE events SET payload=? WHERE seq=?",
                 (row[1].replace("Niche: property management.", "Niche: something else."), row[0]))
    conn.commit()
    conn.close()
    text = lineage_summary(verify_lineage(second.run_dir))
    assert text.endswith("FAIL") and "MISMATCH" in text


async def test_registry_rebuild_reproduces_permanent_ids(tmp_path):
    first, _, _ = await scripted_run(tmp_path, remember_script, minutes=5, run_id="run1")
    await scripted_run(tmp_path, recall_script([]), minutes=5, run_id="run2",
                       start=WED_10_PT + timedelta(hours=1), lineage=Lineage(first.run_dir, "continue"))
    before = AgentRegistry(tmp_path / "agents.db").describe("Operon", "livia")
    assert rebuild_registry(tmp_path, tmp_path / "rebuilt.db") == 2
    after = AgentRegistry(tmp_path / "rebuilt.db").describe("Operon", "livia")
    assert before["agent_uid"] == after["agent_uid"]
    assert [r["run_id"] for r in after["runs"]] == ["run1", "run2"]
