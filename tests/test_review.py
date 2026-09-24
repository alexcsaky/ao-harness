"""Cato's reviews and the (hidden) track record."""

import re

from fastapi.testclient import TestClient

from ao.models.fake import oa_text_response, oa_tool_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader
from ao.trackrecord import track_record
from ao.ui.app import create_app
from tests.fakes import team_run


def idle(req, n):
    return text_response("idle")


async def test_cato_reviews_and_track_record(tmp_path):
    def livia(req, n):
        return tool_response("post_message", {"text": "Findings: PM firms lose owners over communication. "
                                                      "@Cato please review."}, "l0") if n == 0 else text_response("ok")

    cato_views: list[str] = []
    plan: list = []  # Cato's actions once he can see Livia's post (planned once)
    planned = []

    def cato(req, n):
        text = req["input"][0]["content"][0]["text"]
        cato_views.append(text)
        ids = re.findall(r"Livia \(event ([0-9A-Z]{26})\)", text)
        if ids and not planned:
            planned.append(True)
            plan.extend([
                oa_tool_response("review_item", {"target_event_id": ids[-1], "verdict": "fail",
                                                 "reasons": "Claim needs a source; none cited."}, "c0"),
                oa_tool_response("review_item", {"target_event_id": "01ZZZZZZZZZZZZZZZZZZZZZZZZ",
                                                 "verdict": "pass", "reasons": "nonexistent target"}, "c1"),
            ])
        return plan.pop(0) if plan else oa_text_response("done")

    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": idle, "cato": cato},
                                  minutes=20)
    r = EventReader(result.run_dir)
    reviews = r.events(types=["item_reviewed"])
    assert [(x.payload["target_author"], x.payload["verdict"], x.payload["target_type"]) for x in reviews] == \
        [("livia", "fail", "message")]
    errs = [e.payload["content"] for e in r.events(types=["tool_call"]) if e.payload["tool_use_id"] == "c1"]
    assert errs and "No event with that ID" in errs[0]
    tr = track_record(r.events())
    assert tr["livia"]["reviewed"] == 1 and tr["livia"]["failed"] == 1 and tr["livia"]["pass_rate"] == 0.0
    r.close()
    # Agents never see the track record; Alex does.
    assert all("Track record" not in v and "pass_rate" not in v for v in cato_views)
    page = TestClient(create_app(tmp_path, allowed_hosts=["testserver"])).get("/runs/teamrun").text
    assert "Track record (visible to you only)" in page
    assert reconstruct(result.run_dir, write_transcript=False).ok
