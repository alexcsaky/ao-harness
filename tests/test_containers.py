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


CALLERS = {"codex-J1-codex-1": {"secret": "s3cret", "ip": "172.30.0.3", "max_usd": 1.0,
                                 "rates": {"input": 10, "cache_read": 1, "output": 50}}}
IP = "172.30.0.3"


def test_caller_comes_from_mitmproxy_metadata(addon):
    assert addon.caller_of({"proxyauth": ("codex-J1-codex-1", "s3cret")}, None) == ("codex-J1-codex-1", "s3cret")
    header = "Basic " + base64.b64encode(b"J1:x").decode()
    assert addon.caller_of({}, header) == ("J1", "x")  # fallback when the header survives
    assert addon.caller_of({}, None) == ("unknown", "")


def test_key_only_for_listed_codex_callers_on_model_endpoints_within_budget(addon):
    d = lambda caller, pw, host, path, spent=None, ip=IP: addon.decide(caller, pw, host, path, CALLERS, spent or {}, ip)[0]  # noqa: E731
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses") == "inject"
    assert d("codex-J1-codex-1", "guess", "api.openai.com", "/v1/responses") == "pass"  # wrong secret
    assert d("J1", "s3cret", "api.openai.com", "/v1/responses") == "pass"  # not a Codex caller
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/files") == "pass"  # not a model endpoint
    for sneaky in ("/v1/responses/../files", "/v1/responses%2F..%2Ffiles", "/v1//responses", "/v1/responsesX"):
        assert d("codex-J1-codex-1", "s3cret", "api.openai.com", sneaky) == "pass", sneaky
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses/abc?x=1") == "inject"
    assert d("codex-J1-codex-1", "s3cret", "evil.example", "/v1/responses") == "deny"  # Codex: OpenAI API only
    assert d("codex-J1-codex-1", "s3cret", "chatgpt.com", "/backend-api/x") == "deny"
    assert d("J1", "x", "chatgpt.com", "/") == "pass"  # ordinary job containers keep the open (logged) network
    assert d("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses", {"codex-J1-codex-1": 1.0}) == "refuse"
    assert addon.decide("codex-gone", "s3cret", "api.openai.com", "/v1/responses", CALLERS, {}, IP)[0] == "pass"  # revoked


def test_a_copied_secret_is_useless_from_another_container(addon):
    """Seen live: Codex printed its proxy URL, secret included, into a workspace file."""
    d = lambda ip: addon.decide("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses", CALLERS, {}, ip)[0]  # noqa: E731
    assert d(IP) == "inject"
    assert d("172.30.0.2") == "pass" and d("") == "pass"  # another container, or no address: no key
    no_ip = {"codex-J1-codex-1": {k: v for k, v in CALLERS["codex-J1-codex-1"].items() if k != "ip"}}
    assert addon.decide("codex-J1-codex-1", "s3cret", "api.openai.com", "/v1/responses", no_ip, {}, IP)[0] == "pass"
    assert addon.client_ip(("::ffff:172.30.0.3", 51234)) == IP and addon.client_ip(None) == ""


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
    assert listed == {"codex-J1-codex-1": {"secret": secret, "ip": "172.30.0.3", "max_usd": 1.0, "rates": {"input": 10}}}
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


def test_websocket_messages_are_metered_and_close_the_connection_at_budget(addon, monkeypatch, tmp_path):
    """Seen live: Codex streams over a WebSocket, so metering must read its messages."""
    secrets_file = tmp_path / "callers.json"
    secrets_file.write_text(json.dumps({"codex-J1-codex-1": {"secret": "s", "max_usd": 0.05,
                                                             "rates": {"input": 10, "cache_read": 1, "output": 50}}}))
    monkeypatch.setattr(addon, "SECRETS", str(secrets_file))
    monkeypatch.setattr(addon, "load_callers", lambda path=None: json.loads(secrets_file.read_text()))
    addon.SPENT.clear()

    class Msg:
        def __init__(self, content):
            self.content, self.from_client = content, False

    class WS:
        def __init__(self):
            self.messages = []

    class Flow:
        def __init__(self):
            self.metadata = {"ao_metered": True, "ao_caller": "codex-J1-codex-1"}
            self.websocket = WS()
            self.killed = False

        def kill(self):
            self.killed = True

    f = Flow()
    log = addon.EgressLog()
    f.websocket.messages.append(Msg(b'{"type":"response.output_text.delta","delta":"hi"}'))
    log.websocket_message(f)
    assert not f.killed and addon.SPENT.get("codex-J1-codex-1", 0) == 0
    usage = b'{"type":"response.completed","response":{"usage":{"input_tokens":6000,"output_tokens":100}}}'
    f.websocket.messages.append(Msg(usage))
    log.websocket_message(f)  # 6000 x $10 + 100 x $50 per million = $0.065 > $0.05
    assert f.killed and f.metadata["ao_refused"].startswith("budget")
    assert [m["type"] for m in f.metadata["ao_ws_msgs"]] == ["response.completed"]  # per-message detail for the log
