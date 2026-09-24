"""Work log, toolkit, file workspaces, evidence checks, and file carry-over."""

from datetime import timedelta

from ao.lineage import lineage_summary, verify_lineage
from ao.models.fake import oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.runtime.run import Lineage
from ao.store.eventstore import EventReader
from tests.fakes import WED_10_PT, team_run


def idle(req, n):
    return text_response("idle")


def cato_idle(req, n):
    return oa_text_response("idle")


async def test_worklog_toolkit_files_and_evidence(tmp_path):
    seen = []

    def livia(req, n):
        steps = [
            tool_response("write_file", {"path": "shared/pm-offer.md", "content": "# Move-out pack\nv1"}, "l0"),
            tool_response("write_file", {"path": "marcus/sneaky.md", "content": "x"}, "l1"),
            tool_response("write_file", {"path": "shared/../etc/passwd", "content": "x"}, "l2"),
            tool_response("add_toolkit_item", {"name": "Move-out pack template", "note": "Reusable offer doc",
                                               "file": "shared/pm-offer.md"}, "l3"),
            tool_response("log_work", {"title": "Checked AppFolio scheduled reports", "tried": "Read docs",
                                       "result": "Weekly CSV works", "status": "adopted",
                                       "evidence_event_ids": ["01ZZZZZZZZZZZZZZZZZZZZZZZZ"]}, "l4"),
            tool_response("post_message", {"text": "I sent the offer draft to Cato."}, "l5"),
            tool_response("post_message", {"text": "Draft is in the toolkit as T1, see W1."}, "l6"),
            text_response("done"),
        ]
        if n < len(steps):
            return steps[n]
        seen.append(req["messages"][0]["content"][0]["text"])
        return text_response("later")

    def marcus(req, n):
        return [tool_response("search_toolkit", {"query": "move-out template"}, "m0"),
                tool_response("read_file", {"path": "shared/pm-offer.md"}, "m1"),
                text_response("ok")][min(n, 2)] if n < 3 else text_response("idle")

    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": marcus, "caesar": idle, "cato": cato_idle},
                                  minutes=35)
    r = EventReader(result.run_dir)
    tcs = {e.payload["tool_use_id"]: e.payload for e in r.events(types=["tool_call"])}
    assert not tcs["l0"]["is_error"]
    assert tcs["l1"]["is_error"] and "only" in tcs["l1"]["content"]  # can't write a teammate's workspace
    assert tcs["l2"]["is_error"]  # path traversal refused
    assert not tcs["l3"]["is_error"]
    assert "not found and are marked unchecked" in tcs["l4"]["content"]
    assert "T1 Move-out pack template" in tcs["m0"]["content"]
    assert "# Move-out pack" in tcs["m1"]["content"]
    msgs = [e.payload for e in r.events(types=["message"])]
    assert msgs[0]["evidence"]["status"] == "unchecked" and msgs[0]["evidence"]["claim_words"] == ["sent"]
    assert msgs[1]["evidence"]["status"] == "referenced"
    assert {x["ref"]: x["type"] for x in msgs[1]["evidence"]["refs"]} == {"T1": "toolkit", "W1": "work_log"}
    logged = r.events(types=["work_logged"])[0]
    assert logged.source == "agent_self_report" and logged.payload["evidence"][0]["type"] is None
    r.close()
    assert "- W1 [adopted] Checked AppFolio scheduled reports (Livia)" in seen[0]
    assert "- T1 Move-out pack template (shared/pm-offer.md)" in seen[0]
    assert reconstruct(result.run_dir, write_transcript=False).ok


async def test_files_and_worklog_carry_over(tmp_path):
    def writer(req, n):
        return [tool_response("write_file", {"path": "shared/plan.md", "content": "Plan v1"}, "w0"),
                tool_response("log_work", {"title": "Plan drafted", "tried": "wrote plan", "result": "ok",
                                           "status": "open"}, "w1"),
                text_response("ok")][min(n, 2)]

    first, _, _ = await team_run(tmp_path, {"livia": writer, "marcus": idle, "caesar": idle, "cato": cato_idle},
                                 minutes=5, run_id="r1")

    def reader(req, n):
        return [tool_response("read_file", {"path": "shared/plan.md"}, "r0"), text_response("ok")][min(n, 1)]

    second, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": reader, "caesar": idle, "cato": cato_idle},
                                  minutes=5, run_id="r2", start=WED_10_PT + timedelta(hours=1),
                                  lineage=Lineage(first.run_dir, "continue"))
    r = EventReader(second.run_dir)
    tc = next(e.payload for e in r.events(types=["tool_call"]) if e.payload["tool_use_id"] == "r0")
    assert not tc["is_error"] and "Plan v1" in tc["content"]  # content blob copied into the new run
    r.close()
    assert lineage_summary(verify_lineage(second.run_dir)).endswith("PASS")
    assert reconstruct(second.run_dir, write_transcript=False).ok
