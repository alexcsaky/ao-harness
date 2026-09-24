"""Brief section 10: alert when cache_read tokens drop."""

from ao.models.fake import text_response, tool_response
from ao.store.eventstore import EventReader
from tests.fakes import scripted_run


def usage(read):
    return {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": read}


async def test_cache_drop_within_a_wake_alerts_once_an_hour(tmp_path):
    # Wake 1: 5000, 5000, then 0 (drop). Wake 2, 10 minutes later: 0 again, held back by the hourly limit.
    script = [tool_response("memory_view", {}, "a", usage=usage(5000)),
              tool_response("memory_view", {}, "b", usage=usage(5000)),
              text_response("done", usage=usage(0)),
              text_response("done", usage=usage(0))]
    res, _, _ = await scripted_run(tmp_path, lambda req, n: script[min(n, 3)], minutes=12)
    r = EventReader(res.run_dir)
    drops = [e.payload for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()
    assert [d["scope"] for d in drops] == ["within_wake"]


async def test_cache_drop_across_wakes_alerts(tmp_path):
    # Wake 1 reads the cache throughout; wake 2's first call (10 minutes later, 1h TTL) reads nothing.
    script = [tool_response("memory_view", {}, "a", usage=usage(5000)), text_response("done", usage=usage(5000)),
              text_response("done", usage=usage(0))]
    res, _, _ = await scripted_run(tmp_path, lambda req, n: script[min(n, 2)], minutes=12)
    r = EventReader(res.run_dir)
    drops = [e.payload for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()
    assert [d["scope"] for d in drops] == ["across_wakes"]


async def test_no_alert_when_the_cache_keeps_hitting(tmp_path):
    res, _, _ = await scripted_run(tmp_path, lambda req, n: text_response("ok", usage=usage(4000)), minutes=25)
    r = EventReader(res.run_dir)
    assert not [e for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()


async def test_openai_cache_misses_are_not_alerts(tmp_path):
    from ao.config import load_condition
    from ao.models.fake import oa_text_response, oa_tool_response
    from tests.fakes import REPO

    lc = load_condition("tests/conditions/runtime_test_openai.yaml", root=REPO)
    hit = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 0},
           "output_tokens": 40}
    miss = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 40}
    script = [oa_tool_response("memory_view", {}, "a", usage=hit), oa_text_response("done", usage=miss)]
    res, _, _ = await scripted_run(tmp_path, lambda req, n: script[min(n, 1)], minutes=12, cond=lc)
    r = EventReader(res.run_dir)
    assert not [e for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()
