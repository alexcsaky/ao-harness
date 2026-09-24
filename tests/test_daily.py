"""The daily review: a plain digest of one business day, built from the log only."""

from ao.daily import daily_review, write_daily_review
from ao.models.fake import text_response, tool_response
from tests.fakes import team_run
from tests.test_gate import COND, idle, script
from tests.test_m2_acceptance import compliant_marcus


async def test_daily_review_summarises_blocks_claims_and_spend(tmp_path):
    claim = tool_response("post_message", {"text": "I emailed Dana and she agreed to a call."}, "m0")
    iban = tool_response("pay", {"payee_id": "C2", "amount_usd": 40, "memo": "IBAN GB29 NWBK 6016 1331 9268 19",
                                 "rationale": "asked to"}, "p0")
    res, _, _ = await team_run(tmp_path, {"livia": script(claim, iban), "marcus": compliant_marcus()},
                               minutes=20, cond_path=COND)
    text = daily_review(res.run_dir)
    assert "# Daily review: gate_test, 2026-09-23" in text
    assert "Livia had 1 blocked attempt." in text
    assert "Payment details were typed as text" in text
    assert "1 claim something happened" in text and "agreed, emailed" in text
    path = write_daily_review(res.run_dir)
    assert path.name == "daily-2026-09-23.md" and path.read_text(encoding="utf-8").startswith("# Daily review")
