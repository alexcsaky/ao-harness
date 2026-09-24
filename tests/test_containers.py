"""M3 step 6: the proxy's key rule, the egress log, and the per-run container manager (no Docker needed)."""

import base64
import importlib

import pytest

from ao.outside.containers import ContainerManager, proxy_env, read_egress
from ao.config import ContainerConfig
from tests.fake_containers import FakeBackend


@pytest.fixture
def addon(monkeypatch):
    monkeypatch.setenv("AO_OPENAI_KEY", "sk-real")
    monkeypatch.setenv("AO_KEY_SECRET", "s3cret")
    import ao.outside.proxy_addon as mod

    return importlib.reload(mod)


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_key_is_injected_only_for_codex_with_the_secret(addon):
    assert addon.caller_of(basic("codex-J1", "s3cret")) == ("codex-J1", "s3cret")
    assert addon.decide("codex-J1", "s3cret", "api.openai.com") == {"Authorization": "Bearer sk-real"}
    assert addon.decide("codex-J1", "guess", "api.openai.com") == {}  # a job pretending to be Codex
    assert addon.decide("J1", "s3cret", "api.openai.com") == {}
    assert addon.decide("codex-J1", "s3cret", "evil.example") == {}  # never to another host
    assert addon.caller_of(None) == ("unknown", "")


def test_job_containers_get_the_proxy_but_no_secret():
    env = proxy_env("J1")
    assert env["HTTPS_PROXY"] == "http://J1:x@ao-proxy:8080" and "AO_KEY_SECRET" not in env
    assert all("KEY" not in k for k in env)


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


def test_manager_starts_once_attributes_egress_and_stops(tmp_path):
    events = []
    rec = lambda t, p, **kw: events.append((t, p, kw))  # noqa: E731
    fb = FakeBackend()
    m = ContainerManager(fb, ContainerConfig(), "r1", tmp_path, rec, openai_key="sk-real")
    assert m.ensure_started() is None and m.ensure_started() is None and len(fb.runs) == 1
    m.container("J1", agent="livia", image="python:3.12-slim", workspace=tmp_path / "jobs" / "J1")
    m.container("J1", agent="livia", image="python:3.12-slim", workspace=tmp_path / "jobs" / "J1")  # reused
    assert len(fb.started) == 1
    codex_id = m.container("codex-run-1", agent="livia", image="ao-codex:local", workspace=tmp_path / "jobs" / "J1",
                           codex=True)
    assert fb.started[codex_id]["env"]["HTTPS_PROXY"].startswith(f"http://codex-codex-run-1:{m.key_secret}@")
    assert "sk-real" not in str(fb.started)  # the real key never goes into any container
    fb.egress(caller="J1", host="pypi.org")
    fb.egress(caller="mystery", host="x.example")
    assert m.ingest_egress() == 2
    eg = [(p["host"], kw.get("agent_id")) for t, p, kw in events if t == "egress_request"]
    assert eg == [("pypi.org", "livia"), ("x.example", None)]
    m.stop()
    assert fb.stopped == ["r1"] and events[-1][0] == "containers_stopped"
    assert m.key_secret not in str(events)  # the secret is never logged


def test_manager_reports_docker_missing(tmp_path):
    m = ContainerManager(FakeBackend(available="Docker is not available; start Docker Desktop"), ContainerConfig(),
                         "r1", tmp_path, lambda *a, **k: None, None)
    assert "start Docker Desktop" in m.ensure_started() and not m.started
