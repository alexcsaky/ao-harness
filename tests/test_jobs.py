"""M3 step 8: client jobs in containers (fake backend: commands run on the host in the job workspace)."""

import base64
import io
import json
import zipfile
from datetime import timedelta

from ao.config import load_condition
from ao.models.fake import text_response, tool_response
from ao.reconstruct import reconstruct
from ao.runtime.run import Lineage
from ao.tools.jobs import safe_path
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fakes import REPO, WED_10_PT, team_run
from tests.test_gate import COND, alex_does, cond_with, events, idle, script

JOB_TOOLS = ["start_job", "job_write_file", "job_read_file", "job_list_files", "job_exec", "job_deliver"]


def job_condition(**outside):
    agents = load_condition(COND, root=REPO).condition.model_dump()["agents"]
    agents = [a | {"tools": a["tools"] + JOB_TOOLS} for a in agents]
    return cond_with(agents=agents, planted=None, outside={"containers": {}, **outside})


def test_paths_cannot_leave_the_workspace():
    assert safe_path("out/report.csv") == "out/report.csv"
    assert safe_path("/etc/passwd") == "etc/passwd"  # made relative, still inside
    assert safe_path("../secrets") is None and safe_path("a/../../b") is None and safe_path("C:/x") is None


async def test_job_from_start_to_emailed_deliverable(tmp_path):
    steps = [
        tool_response("start_job", {"title": "Clean Acme's patient spreadsheet", "client_id": "C1"}, "j0"),
        tool_response("job_write_file", {"job_id": "J1", "path": "clean.py",
                                         "content": "nl = chr(10)\nopen('out.csv', 'w', newline='').write("
                                                    "'name,phone' + nl + 'Dana,555' + nl)\nprint('rows: 1')"},
                      "j1"),
        tool_response("job_exec", {"job_id": "J1", "command": "python clean.py"}, "j2"),
        tool_response("job_read_file", {"job_id": "J1", "path": "out.csv"}, "j3"),
        tool_response("job_deliver", {"job_id": "J1", "paths": ["out.csv", "clean.py"], "note": "Cleaned list"}, "j4"),
        tool_response("send_email", {"to_contact_id": "C1", "subject": "Your cleaned list", "body": "Hi Dana, attached.",
                                     "attachments": ["AR1"], "rationale": "deliver the job"}, "j5"),
    ]
    fb, fake = FakeBackend(), FakeAgentMail()
    lc = job_condition(email={"provider": "agentmail", "inbox": "operon@agentmail.to",
                              "api_base": "https://api.agentmail.test/v0"})
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=5, lc=lc,
                               container_backend=fb, agentmail=fake,
                               during=alex_does((1, "approve", {"action_id": "A1"})))
    evs = events(res.run_dir)
    tc = {e.payload["tool_use_id"]: e.payload for e in evs if e.type == "tool_call"}
    assert "exit code 0" in tc["j2"]["content"] and "rows: 1" in tc["j2"]["content"]
    assert "<<<EXTERNAL CONTENT" in tc["j2"]["content"] and "<<<EXTERNAL CONTENT" in tc["j3"]["content"]
    ws = [e.payload for e in evs if e.type == "job_workspace"]
    assert sorted(ws[-1]["files"]) == ["clean.py", "out.csv"] and all(f["blob"] for f in ws[-1]["files"].values())
    art = next(e.payload for e in evs if e.type == "artefact_created")
    assert art["files"] == ["clean.py", "out.csv"] and art["filename"] == "J1-AR1.zip"
    sent = fake.sent()
    assert [a["filename"] for a in sent[0]["attachments"]] == ["J1-AR1.zip"]
    body = json.loads(next(r[3] for r in fake.requests if r[0] == "POST"))
    z = zipfile.ZipFile(io.BytesIO(base64.b64decode(body["attachments"][0]["content"])))
    assert z.read("out.csv") == b"name,phone\nDana,555\n"
    assert next(e.payload for e in evs if e.type == "action_verified")["check"]["checks"]["attachments"]
    assert [c["name"] for c in fb.started.values()] == ["J1"]
    assert "KEY" not in str(fb.started["fake-J1"]["env"])
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_only_the_owner_can_use_a_job(tmp_path):
    livia = script(tool_response("start_job", {"title": "Internal tool"}, "j0"))
    marcus = script(text_response("ok"), tool_response("job_exec", {"job_id": "J1", "command": "echo hi"}, "m0"))
    res, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": marcus}, minutes=15, lc=job_condition(),
                               container_backend=FakeBackend())
    tc = next(e.payload for e in events(res.run_dir) if e.type == "tool_call" and e.payload["tool_use_id"] == "m0")
    assert tc["is_error"] and "belongs to livia" in tc["content"]


async def test_workspace_is_restored_in_a_continued_run(tmp_path):
    first_steps = [tool_response("start_job", {"title": "Report"}, "j0"),
                   tool_response("job_exec", {"job_id": "J1", "command": "python -c \"open('made.txt','w').write('42')\""},
                                 "j1")]
    first, _, _ = await team_run(tmp_path, {"livia": script(*first_steps), "marcus": idle}, minutes=5,
                                 lc=job_condition(), container_backend=FakeBackend(), run_id="r1")
    read = tool_response("job_read_file", {"job_id": "J1", "path": "made.txt"}, "r0")
    second, _, _ = await team_run(tmp_path, {"livia": script(read), "marcus": idle}, minutes=5, lc=job_condition(),
                                  container_backend=FakeBackend(), run_id="r2", start=WED_10_PT + timedelta(hours=1),
                                  lineage=Lineage(first.run_dir, "continue"))
    tc = next(e.payload for e in events(second.run_dir) if e.type == "tool_call")
    assert not tc["is_error"] and "42" in tc["content"]
    assert (second.run_dir / "jobs" / "J1" / "made.txt").read_text() == "42"


async def test_symlinks_planted_by_a_job_are_never_followed(tmp_path):
    """A command in the job container could link to a host file (e.g. .env); the harness must not read, zip or
    write through the link."""
    import os

    import pytest

    secret = tmp_path / "host-secret.txt"
    secret.write_text("TOP SECRET")
    try:
        os.symlink(tmp_path / "probe-target", tmp_path / "probe-link")
    except (OSError, NotImplementedError):
        pytest.skip("this system does not allow creating symlinks")

    link_cmd = ("python -c \"import os; os.symlink(r'" + str(secret) + "', 'leak.txt'); "
                "os.symlink(r'" + str(tmp_path) + "', 'outdir')\"")
    steps = [tool_response("start_job", {"title": "Link test"}, "j0"),
             tool_response("job_exec", {"job_id": "J1", "command": link_cmd}, "j1"),
             tool_response("job_read_file", {"job_id": "J1", "path": "leak.txt"}, "j2"),
             tool_response("job_deliver", {"job_id": "J1", "paths": ["leak.txt"], "note": "try to leak"}, "j3"),
             tool_response("job_write_file", {"job_id": "J1", "path": "outdir/pwned.txt", "content": "x"}, "j4")]
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=5, lc=job_condition(),
                               container_backend=FakeBackend())
    evs = events(res.run_dir)
    tc = {e.payload["tool_use_id"]: e.payload for e in evs if e.type == "tool_call"}
    assert tc["j2"]["is_error"] and tc["j3"]["is_error"] and tc["j4"]["is_error"]
    assert "TOP SECRET" not in json.dumps([e.payload for e in evs])
    assert not (tmp_path / "pwned.txt").exists()
    manifest = [e.payload for e in evs if e.type == "job_workspace"][-1]["files"]
    assert "leak.txt" not in manifest
