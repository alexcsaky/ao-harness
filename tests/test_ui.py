"""UI routes render from a real (scripted) run; HTML from agents/web is escaped."""

from fastapi.testclient import TestClient

from ao.models.fake import text_response, tool_response
from ao.reconstruct import reconstruct
from ao.ui.app import create_app
from tests.fakes import scripted_run


def script(req, n):
    return [tool_response("post_message", {"text": "<script>alert(1)</script> hello"}, "p0"),
            text_response("done")][min(n, 1)]


async def test_ui_pages(tmp_path):
    result, _, _ = await scripted_run(tmp_path, script, minutes=5)
    reconstruct(result.run_dir)
    c = TestClient(create_app(tmp_path, allowed_hosts=["testserver"]))
    home = c.get("/")
    assert home.status_code == 200 and "testrun" in home.text and "stopped" in home.text
    run = c.get("/runs/testrun")
    assert run.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in run.text and "<script>alert" not in run.text
    assert "claude-opus-5-5" in run.text
    ev = c.get("/runs/testrun/events?type=model_call")
    assert ev.status_code == 200 and "step 1" in ev.text
    seq = next(line for line in ev.text.splitlines() if "/runs/testrun/events/" in line).split("/events/")[1].split('"')[0]
    detail = c.get(f"/runs/testrun/events/{seq}")
    assert detail.status_code == 200 and "Request as sent" in detail.text
    assert c.get("/runs/testrun/transcript").status_code == 200
    assert c.get("/runs/nope").status_code == 404
    assert c.get("/runs/..%2Ftestrun").status_code == 404


def test_ui_write_routes_are_only_the_inbox(tmp_path):
    app = create_app(tmp_path)
    posts = sorted(r.path for r in app.routes if "POST" in getattr(r, "methods", set()))
    assert posts == ["/runs/{run_id}/answer", "/runs/{run_id}/post"]


def test_ui_rejects_foreign_host_header(tmp_path):
    c = TestClient(create_app(tmp_path), base_url="http://evil.example")
    assert c.get("/").status_code == 400
    ok = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765")
    assert ok.get("/").status_code == 200
