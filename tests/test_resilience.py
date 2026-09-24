"""One agent's malformed response or harness error must not stop the team (review finding 1)."""

from ao.models.fake import FakeModelClient, oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader, verify
from tests.fakes import team_run


def idle(req, n):
    return text_response("idle")


async def test_malformed_response_ends_only_that_wake(tmp_path):
    bad = {"id": "r", "status": "completed", "model": "x", "usage": {"input_tokens": 1000, "output_tokens": 10},
           "output": [{"type": "function_call", "name": "memory_view", "arguments": "{}"}]}  # no call_id

    def cato(req, n):
        return bad if n == 0 else oa_text_response("fine now")

    livia = lambda req, n: tool_response("memory_view", {}, f"v{n}") if n % 2 == 0 else text_response("ok")  # noqa: E731
    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": idle, "cato": cato},
                                  minutes=120)
    assert set(result.stop_reasons.values()) == {"deadline"}  # nobody aborted
    r = EventReader(result.run_dir)
    calls = [e for e in r.events(types=["model_call"]) if e.agent_id == "cato"]
    assert calls[0].payload["stop"] == "unparseable" and calls[0].payload["cost"]["usd"] > 0  # recorded and priced
    assert any(e.payload["kind"] == "unparseable_response" for e in r.events(types=["incident"]))
    assert len([e for e in r.events(types=["wake_started"]) if e.agent_id == "livia"]) >= 4  # team kept going
    settled = sum(e.payload["usd"] for e in r.events(types=["budget_settle"]) if e.agent_id == "cato")
    assert settled >= calls[0].payload["cost"]["usd"]
    r.close()
    assert verify(result.run_dir).ok
    assert reconstruct(result.run_dir, write_transcript=False).ok


async def test_harness_exception_in_a_wake_is_contained(tmp_path):
    class Boom(FakeModelClient):
        async def call(self, request):
            if len(self.requests) == 0:
                self.requests.append(request)
                raise ZeroDivisionError("harness bug")
            return await super().call(request)

    result, _, _ = await team_run(tmp_path, {"livia": idle, "marcus": Boom(idle), "caesar": idle,
                                             "cato": lambda r, n: oa_text_response("ok")}, minutes=40)
    assert set(result.stop_reasons.values()) == {"deadline"}
    r = EventReader(result.run_dir)
    assert any(e.payload["kind"] == "wake_crashed" for e in r.events(types=["incident"]))
    assert len([e for e in r.events(types=["wake_started"]) if e.agent_id == "marcus"]) == 2  # 10:00 and 10:30
    r.close()
