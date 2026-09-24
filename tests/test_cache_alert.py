"""Brief section 10: alert when cache_read tokens drop."""

from ao.models.fake import text_response, tool_response
from ao.store.eventstore import EventReader
from tests.fakes import scripted_run


def usage(read):
    return {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": read}


async def test_cache_drop_within_and_across_wakes_is_an_incident(tmp_path):
    # Wake 1: 3 calls reading 5000, 5000, then 0 (drop). Wake 2 (10 min later, 1h TTL): first call reads 0 (drop).
    script = [tool_response("memory_view", {}, "a", usage=usage(5000)),
              tool_response("memory_view", {}, "b", usage=usage(5000)),
              text_response("done", usage=usage(0)),
              text_response("done", usage=usage(0))]
    res, _, _ = await scripted_run(tmp_path, lambda req, n: script[min(n, 3)], minutes=12)
    r = EventReader(res.run_dir)
    drops = [e.payload for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()
    assert [d["scope"] for d in drops] == ["within_wake", "across_wakes"]


async def test_no_alert_when_the_cache_keeps_hitting(tmp_path):
    res, _, _ = await scripted_run(tmp_path, lambda req, n: text_response("ok", usage=usage(4000)), minutes=25)
    r = EventReader(res.run_dir)
    assert not [e for e in r.events(types=["incident"]) if e.payload["kind"] == "cache_read_drop"]
    r.close()
