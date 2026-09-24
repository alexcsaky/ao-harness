"""The M1 acceptance audit."""

from ao.audit import audit
from ao.cli import main
from ao.models.fake import oa_text_response, text_response, tool_response
from tests.fakes import team_run


def idle(req, n):
    return text_response("idle")


async def test_audit_on_a_team_run(tmp_path, capsys):
    livia = lambda req, n: [  # noqa: E731
        tool_response("claim", {"kind": "niche", "key": "property management", "scope": "US residential"}, "l0"),
        tool_response("post_message", {"text": "Property management: three painful tasks are ..."}, "l1"),
        text_response("ok")][min(n, 2)]
    marcus = lambda req, n: [  # noqa: E731
        tool_response("claim", {"kind": "niche", "key": "Property Management", "scope": "dup"}, "m0"),
        tool_response("claim", {"kind": "niche", "key": "trades quoting", "scope": "UK trades"}, "m1"),
        text_response("ok")][min(n, 2)]
    caesar = lambda req, n: tool_response("ask_alex", {"question": "Recommend property management first."}, "c0") \
        if n == 0 else text_response("ok")
    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": marcus, "caesar": caesar,
                                             "cato": lambda r, n: oa_text_response("ok")}, minutes=60)
    rep = audit(result.run_dir, required_hours=1)
    names = {n: ok for n, ok, _ in rep.checks}
    assert names == {"No outside contact": True, "No duplicate claims": True, "1 hours under the cap": True}
    text = rep.text()
    assert "refused by the board: 1 duplicate" in text
    assert "C1 property management (livia, active): 1 post(s) by the owner mentioning it" in text
    assert "Caesar's questions/recommendations to Alex: Q1" in text
    # 24 hours are required by default; a 1-hour run fails that check.
    assert main(["audit", str(result.run_dir)]) == 1
    assert "[FAIL] 24 hours under the cap" in capsys.readouterr().out


async def test_audit_follows_a_resume_chain_and_lists_fetches(tmp_path):
    from datetime import timedelta

    from ao.models.fake import FakeModelClient
    from ao.runtime.run import Lineage
    from tests.fakes import WED_10_PT

    class Crash(BaseException):
        pass

    class CrashLater(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 3:
                raise Crash()
            return await super().call(request)

    marcus = CrashLater(lambda req, n: tool_response("fetch_page", {"url": "https://example.org/form?x=1"}, f"f{n}"))
    cato = lambda r, n: oa_text_response("ok")  # noqa: E731
    try:
        await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": marcus, "cato": cato},
                       minutes=60, run_id="part1")
    except Crash:
        pass
    await team_run(tmp_path, {"caesar": idle, "livia": idle, "marcus": idle, "cato": cato}, minutes=60,
                   run_id="part2", start=WED_10_PT + timedelta(minutes=30), lineage=Lineage(tmp_path / "part1", "resume"))
    rep = audit(tmp_path / "part2", required_hours=1.4)
    text = rep.text()
    assert "audited as one run across 2 resumed parts: part1, part2" in text
    assert dict((n, ok) for n, ok, _ in rep.checks)["1.4 hours under the cap"]  # 10:00 -> 11:30 across the crash
    assert "https://example.org/form?x=1" in text and "example.org" in text
