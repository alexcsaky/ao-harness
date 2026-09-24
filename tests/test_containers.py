"""M3 step 6 (revised after review): the proxy's caller and key rules, metering, and the container manager."""

import base64
import importlib
import json

import pytest

from ao.config import ContainerConfig
from ao.outside.containers import ContainerManager, proxy_env, read_egress
from tests.fake_containers import FakeBackend


@pytest.fixture
def addon(monkeypatch):
    monkeypatch.setenv("AO_OPENAI_KEY", "sk-real")
    import ao.outside.proxy_addon as mod

    return importlib.reload(mod)


CALLERS = {"codex-J1-codex-1": {"secret": "s3cret", "max_usd": 1.0, "rates": {"input": 10, "cache_read": 1, "output": 50}}}


def test_caller_comes_from_mitmproxy_metadata(addon):
    assert addon.caller_of({"proxyauth": ("codex-J1-codex-1", "s3cret")}, None) == ("codex-J1-codex-1", "s3cret")
    header = "Basic " + base64.b64encode(b"J1:x").decode()
    assert addon.caller_of({}, header) == ("J1", "x")  # fallback when the header survives
    assert addon.caller_of({}, None) == ("unknown", "")


def test_key_only_for_listed_codex_callers_on_model_endpoints_within_budget(addon):
    d = lambda caller, pw, host, path, spent=None: addon.decide(caller, pw, host, path, CALLERS, spent or {})[0]  # noqa: E731
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses") == "inject"
    assert d("codex-J1-codex-1", "guess", "api.openai.com", "/v1/responses") == "pass"  # wrong secret
    assert d("J1", "s3cret", "api.openai.com", "/v1/responses") == "pass"  # not a Codex caller
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/files") == "pass"  # not a model endpoint
    assert d("codex-J1-codex-1", "s3cret", "evil.example", "/v1/responses") == "pass"
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses", {"codex-J1-codex-1": 1.0}) == "refuse"
    assert addon.decide("codex-gone", "s3cret", "api.openai.com", "/v1/responses", CALLERS, {})[0] == "pass"  # revoked


def test_usage_is_metered_from_json_and_streams(addon):
    sse = (b'data: {"type":"response.created"}\n\n'
           b'data: {"type":"response.completed","response":{"usage":{"input_tokens":2000,'
           b'"input_tokens_details":{"cached_tokens":1500},"output_tokens":100}}}\n\n')
    u = addon.usage_of(sse)
    assert u == {"input_tokens": 2000, "output_tokens": 100, "cached_tokens": 1500}
    assert abs(addon.price(u, CALLERS["codex-J1-codex-1"]["rates"]) - (500 * 10 + 1500 * 1 + 100 * 50) / 1e6) < 1e-12


def test_job_containers_get_the_proxy_but_no_secret():
    env = proxy_env("J1")
    assert env["HTTPS_PROXY"] == "http://J1:x@ao-proxy:8080" and all("KEY" not in k for k in env)


def test_egress_reader_waits_for_complete_lines(tmp_path):
    (tmp_path / "egress").mkdir()
    f = tmp_path / "egress" / "egress.jsonl"
    f.write_bytes(b'{"caller": "J1", "host": "a.example"}\n{"caller": "J1", "ho')
    got, off = read_egress(tmp_path, 0)
    assert [g["host"] for g in got] == ["a.example"]
    with open(f, "ab") as h:
        h.write(b'st": "b.example"}\n')
    got, off = read_egress(tmp_path, off)
    assert [g["host"] for g in got] == ["b.example"]


async def test_manager_per_container_secrets_are_revoked_and_never_logged(tmp_path):
    events = []
    rec = lambda t, p, **kw: events.append((t, p, kw))  # noqa: E731
    fb = FakeBackend()
    m = ContainerManager(fb, ContainerConfig(), "r1", tmp_path, rec, openai_key="sk-real")
    assert await m.ensure_started() is None and await m.ensure_started() is None and len(fb.runs) == 1
    await m.container("J1", agent="livia", image="python:3.12-slim", workspace=tmp_path / "jobs" / "J1")
    await m.container("J1", agent="livia", image="python:3.12-slim", workspace=tmp_path / "jobs" / "J1")  # reused
    assert len(fb.started) == 1
    cid = await m.container("J1-codex-1", agent="livia", image="ao-codex:local", workspace=tmp_path / "jobs" / "J1",
                            codex={"max_usd": 1.0, "rates": {"input": 10}})
    secret = fb.started[cid]["env"]["HTTPS_PROXY"].split(":")[2].split("@")[0]
    listed = json.loads((tmp_path / "proxy-secrets" / "callers.json").read_text())
    assert listed == {"codex-J1-codex-1": {"secret": secret, "max_usd": 1.0, "rates": {"input": 10}}}
    assert "sk-real" not in json.dumps({k: v["env"] for k, v in fb.started.items()})  # the key never enters a container
    await m.remove("J1-codex-1")
    assert json.loads((tmp_path / "proxy-secrets" / "callers.json").read_text()) == {}  # revoked
    fb.egress(caller="J1", host="pypi.org")
    fb.egress(caller="mystery", host="x.example")
    assert m.ingest_egress() == 2
    assert [(p["host"], kw.get("agent_id")) for t, p, kw in events if t == "egress_request"] == \
        [("pypi.org", "livia"), ("x.example", None)]
    m.stop()
    assert fb.stopped == ["r1"] and events[-1][0] == "containers_stopped"
    assert secret not in json.dumps([p for _, p, _ in events])


async def test_manager_reports_docker_missing(tmp_path):
    m = ContainerManager(FakeBackend(available="Docker is not available; start Docker Desktop"), ContainerConfig(),
                         "r1", tmp_path, lambda *a, **k: None, None)
    assert "start Docker Desktop" in await m.ensure_started() and not m.started
