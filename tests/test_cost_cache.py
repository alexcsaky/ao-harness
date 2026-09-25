"""`ao cost` says why a call missed the cache, and only warns when the harness is the likely cause.

Reproduces the M1 pilot (20260925-193924-7f8qt5): its five "no cache read" warnings were each agent's
and subagent's first call of the run (cold cache), plus a first call after 80 minutes idle (1h TTL expired).
"""

from datetime import datetime, timedelta, timezone

from ao.cost import _LastCall, classify_cache, cost_report
from ao.models.fake import text_response, tool_response
from tests.fakes import scripted_run

T0 = datetime(2026, 9, 25, 19, 39, tzinfo=timezone.utc)


def tok(read=0, w5=0, w1h=0):
    return {"input": 4, "cache_read": read, "cache_write_5m": w5, "cache_write_1h": w1h, "output": 10}


def test_first_call_of_an_agent_or_subagent_is_an_expected_miss():
    kind, why = classify_cache(21, "caesar", "W1", T0, "anthropic", tok(w5=327, w1h=6132), None, "1h")
    assert kind == "expected" and "first call of caesar" in why
    kind, why = classify_cache(193, "livia.sub1", "S1", T0, "anthropic", tok(w5=1331), None, "5m")
    assert kind == "expected" and "livia.sub1" in why


def test_new_wake_after_the_system_ttl_is_an_expected_miss():
    prev = _LastCall("W1", T0, 26583)
    kind, why = classify_cache(698, "caesar", "W2", T0 + timedelta(minutes=80.3), "anthropic",
                               tok(w5=12330, w1h=6132), prev, "1h")
    assert kind == "expected" and why.endswith("first call after 80.3 min idle: cache expired (TTL 1h)")


def test_new_wake_within_the_system_ttl_is_a_warning():
    prev = _LastCall("W1", T0, 26583)
    kind, why = classify_cache(9, "caesar", "W2", T0 + timedelta(minutes=10), "anthropic", tok(w1h=6132), prev, "1h")
    assert kind == "warning" and "system prompt or tools changed" in why
    # A subagent's system prompt is cached for 5 minutes only.
    assert classify_cache(9, "x.sub1", "W2", T0 + timedelta(minutes=10), "anthropic", tok(), prev, "5m")[0] == "expected"


def test_within_a_wake_a_partial_read_is_a_warning_unless_the_5m_breakpoint_expired():
    prev = _LastCall("W1", T0, 21880)
    assert classify_cache(5, "livia", "W1", T0 + timedelta(minutes=1), "anthropic", tok(read=21880), prev, "1h") is None
    kind, why = classify_cache(5, "livia", "W1", T0 + timedelta(minutes=1), "anthropic", tok(read=10025), prev, "1h")
    assert kind == "warning" and "read 10025 of the 21880" in why and "prefix changed" in why
    kind, why = classify_cache(498, "livia", "W1", T0 + timedelta(minutes=20.4), "anthropic", tok(read=10025), prev,
                               "1h")
    assert kind == "expected" and "20.4 min after it: cache expired (TTL 5m)" in why


def test_openai_misses_are_never_warnings():
    prev = _LastCall("W1", T0, 3506)
    kind, why = classify_cache(40, "cato", "W1", T0 + timedelta(seconds=5), "openai", tok(), prev, "1h")
    assert kind == "expected" and "best effort" in why


def usage(read=0, created=0):
    return {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": created}


async def test_cost_report_splits_expected_misses_from_warnings(tmp_path):
    # One wake: a cold first call (expected), then a call that reads nothing right after one that cached 5000.
    script = [tool_response("memory_view", {}, "a", usage=usage(created=5000)),
              text_response("done", usage=usage(read=0, created=5100))]
    res, _, _ = await scripted_run(tmp_path, lambda req, n: script[min(n, 1)], minutes=5)
    rep = cost_report(res.run_dir)
    assert len(rep.cache_expected) == 1 and "first call of livia in this run" in rep.cache_expected[0]
    assert len(rep.cache_warnings) == 1 and "read 0 of the 5000 tokens" in rep.cache_warnings[0]
    text = rep.text()
    assert "cache miss:" in text and "cache warning:" in text
