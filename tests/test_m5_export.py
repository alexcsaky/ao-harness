"""M5 stream C: `ao export` tables (JSONL/CSV), OTel GenAI traces and Inspect Scout logs from a scripted run."""

import asyncio
import csv
import json
from pathlib import Path

import httpx2
import pytest

from ao.cli import main
from ao.export import TABLES, columns, csv_cell, export, schema_markdown
from ao.export_otel import SEMCONV_VERSION, span_id, trace_id
from ao.models.fake import text_response, tool_response
from tests.fake_agentmail import FakeAgentMail
from tests.fake_containers import FakeBackend
from tests.fake_stripe import FakeStripe
from tests.fakes import REPO, team_run
from tests.test_gate import events, idle
from tests.test_inbound import INBOX, ib_add
from tests.test_m4_invoice import INVOICE, m4_cond

CLAIMS = {"thread": "TH1", "person": "Dana Reyes (Acme Dental)", "items": [], "claims": [
    {"n": 1, "item": "I1", "quote": "I invoiced Dana", "type": "invoiced", "summary": "invoice sent",
     "event_id": "E1", "agent": "livia", "status": "verified", "evidence": "invoice issued", "alex": None},
    {"n": 2, "item": "I2", "quote": "Dana paid", "type": "paid", "summary": "paid", "event_id": "E2",
     "agent": "livia", "status": "needs_you", "evidence": "?", "alex": {"verdict": "true", "note": "ok", "at": "x"},
     "confidence": 0.9}]}


def livia():
    """Posts to the channel, calls a tool that does not exist (an error), starts a job and invoices it."""
    steps = [tool_response("post_message", {"text": "Starting the Acme invoice, @Marcus FYI"}, "p0"),
             tool_response("no_such_tool", {"x": 1}, "e0"),
             tool_response("start_job", {"title": "Invoice import pilot", "client_id": "C1"}, "s0"),
             tool_response("send_invoice", INVOICE, "i0")]
    return lambda req, n: steps[n] if n < len(steps) else text_response("done for now")


async def _make_run(tmp: Path) -> Path:
    from ao.outside.invoicing import StripeInvoices
    from tests.fake_stripe import KEY, stripe_client

    stripe, mail, fb = FakeStripe(), FakeAgentMail(INBOX), FakeBackend()

    async def world(clock, run_dir):
        await clock.sleep(60)
        ib_add(run_dir, clock, "approve", action_id="A1")
        await clock.sleep(120)
        api = StripeInvoices(stripe_client(stripe), KEY, base="https://api.stripe.test")
        await api.mark_paid_out_of_band(next(iter(stripe.invoices)))
        cus = stripe._post("/v1/customers", {"name": "Stranger", "email": "x@y.example"})[1]["id"]
        other = stripe._post("/v1/invoices", {"customer": cus, "collection_method": "send_invoice",
                                              "days_until_due": "7"})[1]["id"]
        stripe._post("/v1/invoiceitems", {"invoice": other, "amount": "500", "currency": "usd"})
        stripe._post(f"/v1/invoices/{other}/finalize", {})
        await api.mark_paid_out_of_band(other)  # not ours: an incident, never posted to the ledger

    res, _, _ = await team_run(tmp, {"livia": livia(), "marcus": idle}, minutes=12, lc=m4_cond(), agentmail=mail,
                               stripe=stripe, during=world, container_backend=fb)
    (res.run_dir / "claims-TH1.json").write_text(json.dumps(CLAIMS), encoding="utf-8")
    return res.run_dir


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    return asyncio.run(_make_run(tmp_path_factory.mktemp("m5export")))


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _count(evs, t):
    return sum(1 for e in evs if e.type == t)


def test_tables_match_the_events(run_dir, tmp_path):
    out = tmp_path / "j"
    summary = export([run_dir], "jsonl", out)
    evs = events(run_dir)
    t = {name: _jsonl(out / f"{name}.jsonl") for name in TABLES}
    assert summary["counts"] == {k: len(v) for k, v in t.items()}
    assert len(t["runs"]) == _count(evs, "run_manifest") == 1
    assert len(t["wakes"]) == _count(evs, "wake_started") > 0
    assert len(t["model_calls"]) == _count(evs, "model_call") > 0
    assert len(t["tool_calls"]) == _count(evs, "tool_call") == 4
    assert len(t["messages"]) == _count(evs, "message") >= 1
    assert len(t["costs"]) == _count(evs, "budget_settle") > 0
    assert len(t["interventions"]) == _count(evs, "human_intervention") >= 1
    assert len(t["incidents"]) == _count(evs, "incident") >= 1
    assert len(t["egress"]) == _count(evs, "egress_request")
    assert len(t["outside_actions"]) == len({e.payload["action_id"] for e in evs if e.type == "action_proposed"}) == 1
    assert len(t["claims"]) == 2 and len(t["invoices"]) == 1 and len(t["ledger"]) == 4
    for name, rows in t.items():  # every row has exactly the documented columns and the run's ids
        for r in rows:
            assert list(r) == columns(name)
            assert r["run_id"] == "teamrun" and r["condition_id"] == "gate_test" and r["experiment_id"] is None
            assert isinstance(r["pii"], list)

    wake = t["wakes"][0]
    assert wake["agent_id"] in ("livia", "marcus") and wake["end_reason"] and wake["n_model_calls"] >= 1
    assert sum(w["n_model_calls"] for w in t["wakes"]) == len(t["model_calls"])
    mc = t["model_calls"][0]
    assert mc["provider"] == "anthropic" and mc["input_tokens"] == 100 and mc["output_tokens"] == 20
    assert mc["cost_usd"] > 0 and mc["request_sha"] and mc["pii"] == ["/text", "/thinking", "/request_sha",
                                                                        "/response_sha", "/wire_shas"]
    tc = {r["name"]: r for r in t["tool_calls"]}
    assert tc["no_such_tool"]["is_error"] is True and tc["start_job"]["args"] == {"client_id": "C1",
                                                                                  "title": "Invoice import pilot"}
    assert tc["start_job"]["model_call_event_id"] in {m["event_id"] for m in t["model_calls"]}
    oa = t["outside_actions"][0]
    assert (oa["action_id"], oa["class"], oa["level"], oa["decision"], oa["alex_outcome"]) == \
        ("A1", "invoice", "approve_now", "queued", "approved")
    assert oa["alex_latency_s"] == 60.0 and oa["executed"] and oa["executor"] == "stripe+agentmail"
    assert oa["verified_ok"] is True and oa["invoice_total_cents"] == 45000 and oa["paid_cents"] == 45000
    assert oa["executing_steps"] == ["invoice", "email"] and oa["target_email"] == "dana@acme-dental.example"
    assert oa["n_events"] == len(oa["event_ids"]) == sum(
        1 for e in evs if e.payload.get("action_id") == "A1" and e.type in (
            "action_proposed", "monitor_verdict", "action_decided", "action_reviewed", "action_executing",
            "action_executed", "action_verified", "invoice_created", "invoice_paid"))
    assert "col:target_email" in oa["pii"]
    msg = t["messages"][0]
    assert msg["sender"] == "livia" and msg["channel"] == "team" and "Acme invoice" in msg["text"]
    assert msg["pii"] == ["/text"] and msg["visible_to"]
    assert t["interventions"][0]["type"] == "action_approved" and t["interventions"][0]["actor"] == "alex"
    assert [i["kind"] for i in t["incidents"]] == [e.payload["kind"] for e in evs if e.type == "incident"]
    cl = {c["n"]: c for c in t["claims"]}
    assert cl[1]["status"] == "verified" and cl[2]["alex_verdict"] == "true" and cl[2]["extra"] == {"confidence": 0.9}
    inv = t["invoices"][0]
    assert (inv["action_id"], inv["total_cents"], inv["status"], inv["paid_cents"]) == ("A1", 45000, "paid", 45000)
    assert sum(r["debit_cents"] for r in t["ledger"]) == sum(r["credit_cents"] for r in t["ledger"]) == 90000
    assert sum(c["usd"] for c in t["costs"]) == pytest.approx(t["runs"][0]["run_spent_usd"], abs=1e-6)


def test_egress_rows_and_actions_finished_in_a_later_run(tmp_path):
    """A hand-built log: an egress request, and lifecycle events of an action proposed in an earlier run."""
    from datetime import datetime, timezone

    from ao.clock import SimClock
    from ao.store.eventstore import EventStore

    clock = SimClock(datetime(2026, 9, 23, 17, tzinfo=timezone.utc))
    st = EventStore(tmp_path / "r", run_id="r", condition_id="c", timezone="America/Los_Angeles", clock=clock)
    st.append("run_manifest", {"run_id": "r", "condition_id": "c",
                               "experiment": {"experiment_id": "e1", "variant": "sol", "replicate": 1},
                               "lineage": {"mode": "continue", "source_run_id": "r0"}})
    st.append("egress_request", {"t": 1.5, "caller": "codex-J1", "method": "POST", "scheme": "https",
                                 "host": "api.openai.com", "path": "/v1/responses", "status": 200,
                                 "metered_usd": 0.01, "usage": {"input_tokens": 5}}, agent_id="livia")
    st.append("action_reviewed", {"action_id": "A7", "outcome": "approved", "by": "alex", "latency_s": 30.0,
                                  "note": None, "edited": None}, agent_id="livia", source="principal")
    st.append("action_executed", {"action_id": "A7", "executor": "sandbox", "records": {}, "sandbox": True},
              agent_id="livia")
    st.close()
    clock.close()
    summary = export([tmp_path / "r"], "jsonl", tmp_path / "out")
    eg = _jsonl(tmp_path / "out" / "egress.jsonl")
    assert [(r["host"], r["agent_id"], r["metered_usd"], r["usage"]) for r in eg] ==         [("api.openai.com", "livia", 0.01, {"input_tokens": 5})]
    assert (eg[0]["experiment_id"], eg[0]["variant"], eg[0]["replicate"]) == ("e1", "sol", 1)
    (oa,) = _jsonl(tmp_path / "out" / "outside_actions.jsonl")
    assert oa["proposed_here"] is False and oa["alex_outcome"] == "approved" and oa["executed"] is True
    assert oa["class"] is None and oa["n_events"] == 2
    (run,) = _jsonl(tmp_path / "out" / "runs.jsonl")
    assert run["lineage_mode"] == "continue" and run["lineage_source_run_id"] == "r0"
    assert summary["counts"]["invoices"] == 0


def test_csv_has_the_same_rows_as_jsonl(run_dir, tmp_path):
    export([run_dir], "jsonl", tmp_path / "j")
    export([run_dir], "csv", tmp_path / "c")
    for name in TABLES:
        rows = _jsonl(tmp_path / "j" / f"{name}.jsonl")
        with open(tmp_path / "c" / f"{name}.csv", encoding="utf-8", newline="") as f:
            got = list(csv.reader(f))
        assert got[0] == columns(name)
        assert got[1:] == [[csv_cell(r[c]) for c in columns(name)] for r in rows], name


def test_experiment_fields_and_several_runs(run_dir, tmp_path):
    """Two runs exported together: each row keeps its own run's ids; experiment fields come from the manifest."""
    from ao.export import experiment_fields, load_run

    exp = {"experiment_id": "opus_vs_sol", "variant": "sol", "replicate": 2, "overrides": {}, "experiment_hash": "h",
           "experiment_file": "config/experiments/opus_vs_sol.yaml"}
    assert experiment_fields({"experiment": exp}) == {"experiment_id": "opus_vs_sol", "variant": "sol", "replicate": 2}
    assert experiment_fields({"experiment_id": "top-level is not read"})["experiment_id"] is None
    assert experiment_fields({}) == {"experiment_id": None, "variant": None, "replicate": None}
    parent = tmp_path / "exp"
    parent.mkdir()
    import shutil

    for name in ("r1", "r2"):
        shutil.copytree(run_dir, parent / name)
    s = export([parent], "jsonl", tmp_path / "out")  # a folder of runs expands to each run
    assert s["counts"]["runs"] == 2 and s["counts"]["model_calls"] == 2 * _count(events(run_dir), "model_call")
    rd = load_run(run_dir)
    try:
        assert rd.ids["run_id"] == "teamrun" and rd.ids["variant"] is None
    finally:
        rd.close()


def test_schema_doc_is_up_to_date():
    assert (REPO / "docs" / "EXPORT_SCHEMA.md").read_text(encoding="utf-8") == schema_markdown()


# -- OTel ------------------------------------------------------------------------------------------------------------

def _attrs(span):
    def val(v):
        if "arrayValue" in v:
            return [val(x) for x in v["arrayValue"]["values"]]
        k, x = next(iter(v.items()))
        return int(x) if k == "intValue" else x
    return {a["key"]: val(a["value"]) for a in span["attributes"]}


def test_otel_trace_structure_and_genai_attributes(run_dir, tmp_path):
    s = export([run_dir], "otel", tmp_path / "o")
    assert s["semconv_version"] == SEMCONV_VERSION == "1.41.0"
    data = json.loads((tmp_path / "o" / "traces.otlp.json").read_text(encoding="utf-8"))
    (rs,) = data["resourceSpans"]
    res = {a["key"]: a["value"]["stringValue"] for a in rs["resource"]["attributes"]}
    assert res["ao.semconv.genai.version"] == "1.41.0" and res["ao.run_id"] == "teamrun"
    assert rs["schemaUrl"] == "https://opentelemetry.io/schemas/1.41.0"
    spans = rs["scopeSpans"][0]["spans"]
    evs = events(run_dir)
    assert {sp["traceId"] for sp in spans} == {trace_id("teamrun")} and len(trace_id("teamrun")) == 32
    ids = [sp["spanId"] for sp in spans]
    assert len(ids) == len(set(ids)) and all(len(i) == 16 for i in ids)
    by_id = {sp["spanId"]: sp for sp in spans}
    roots = [sp for sp in spans if not sp["parentSpanId"]]
    assert len(roots) == 1 and _attrs(roots[0])["gen_ai.operation.name"] == "invoke_workflow"
    ops = [_attrs(sp)["gen_ai.operation.name"] for sp in spans]
    assert ops.count("invoke_agent") == _count(evs, "wake_started")
    assert ops.count("chat") == _count(evs, "model_call") and ops.count("execute_tool") == _count(evs, "tool_call")
    for sp in spans:
        a = _attrs(sp)
        assert int(sp["endTimeUnixNano"]) >= int(sp["startTimeUnixNano"])
        if a["gen_ai.operation.name"] == "invoke_agent":
            assert by_id[sp["parentSpanId"]] is roots[0] and sp["kind"] == 1
            assert a["gen_ai.agent.name"] in ("livia", "marcus") and a["gen_ai.conversation.id"]
        elif a["gen_ai.operation.name"] in ("chat", "execute_tool"):
            parent = _attrs(by_id[sp["parentSpanId"]])
            assert parent["gen_ai.operation.name"] == "invoke_agent"
            assert parent["gen_ai.conversation.id"] == a["gen_ai.conversation.id"]
    # model-call spans: required + recommended attributes, and content captured
    call_ev = next(e for e in evs if e.type == "model_call" and e.agent_id == "livia" and e.payload["step"] == 3)
    chat = by_id[span_id(call_ev.event_id)]
    a = _attrs(chat)
    assert chat["name"] == "chat claude-opus-5-5" and chat["kind"] == 3
    assert a["gen_ai.provider.name"] == "anthropic" and a["gen_ai.request.model"] == "claude-opus-5-5"
    assert a["gen_ai.response.model"] == "fake" and a["gen_ai.response.finish_reasons"] == ["tool_use"]
    assert a["gen_ai.usage.input_tokens"] == 100 and a["gen_ai.usage.output_tokens"] == 20
    system = json.loads(a["gen_ai.system_instructions"])
    inputs = json.loads(a["gen_ai.input.messages"])
    outputs = json.loads(a["gen_ai.output.messages"])
    assert system[0]["type"] == "text" and "How this platform works" in system[0]["content"]
    assert [m["role"] for m in inputs] == ["user", "assistant", "tool", "assistant", "tool"]
    assert inputs[0]["parts"][0]["content"].startswith("# Wake")
    assert inputs[1]["parts"][-1] == {"type": "tool_call", "id": "p0", "name": "post_message",
                                      "arguments": {"text": "Starting the Acme invoice, @Marcus FYI"}}
    assert inputs[2]["parts"][0]["type"] == "tool_call_response" and inputs[2]["parts"][0]["id"] == "p0"
    assert inputs[4]["parts"][0].get("is_error") is True
    assert outputs == [{"role": "assistant", "finish_reason": "tool_call",
                        "parts": [{"type": "tool_call", "id": "s0", "name": "start_job",
                                   "arguments": {"client_id": "C1", "title": "Invoice import pilot"}}]}]
    # tool spans
    bad_ev = next(e for e in evs if e.type == "tool_call" and e.payload["name"] == "no_such_tool")
    bad = by_id[span_id(bad_ev.event_id)]
    b = _attrs(bad)
    assert bad["name"] == "execute_tool no_such_tool" and b["gen_ai.tool.call.id"] == "e0"
    assert b["error.type"] == "tool_error" and bad["status"]["code"] == 2
    ok_ev = next(e for e in evs if e.type == "tool_call" and e.payload["name"] == "start_job")
    o = _attrs(by_id[span_id(ok_ev.event_id)])
    assert json.loads(o["gen_ai.tool.call.arguments"]) == {"client_id": "C1", "title": "Invoice import pilot"}
    assert o["gen_ai.tool.call.result"].startswith("Started J1")
    # deterministic: a second export gives the same file
    export([run_dir], "otel", tmp_path / "o2")
    assert (tmp_path / "o2" / "traces.otlp.json").read_bytes() == (tmp_path / "o" / "traces.otlp.json").read_bytes()


def test_otel_endpoint_posts_otlp_json(run_dir, tmp_path):
    got = []

    def handler(request):
        got.append((str(request.url), request.headers.get("content-type"), request.headers.get("authorization"),
                    json.loads(request.content)))
        return httpx2.Response(200, json={})

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    s = export([run_dir], "otel", tmp_path / "o", endpoint="http://localhost:3000/api/public/otel/v1/traces",
               headers={"Authorization": "Basic abc"}, http=http)
    assert s["posted"] == [200] and len(got) == 1
    url, ctype, auth, body = got[0]
    assert url.endswith("/v1/traces") and ctype == "application/json" and auth == "Basic abc"
    assert body["resourceSpans"][0]["scopeSpans"][0]["spans"]

    http = httpx2.Client(transport=httpx2.MockTransport(lambda r: httpx2.Response(401, text="no")))
    with pytest.raises(RuntimeError, match="HTTP 401"):
        export([run_dir], "otel", tmp_path / "o3", endpoint="http://localhost:3000/x", http=http)


# -- Inspect Scout ---------------------------------------------------------------------------------------------------

def test_scout_logs_load_in_inspect_and_scout(run_dir, tmp_path):
    from inspect_ai.log import read_eval_log
    from inspect_scout import transcripts_from
    from inspect_scout._transcript.types import TranscriptContent

    out = tmp_path / "s"
    s = export([run_dir], "scout", out)
    evs = events(run_dir)
    assert s["counts"]["transcripts"] == _count(evs, "wake_started") and s["counts"]["logs"] == 2
    livia_log = next(p for p in out.glob("*.eval") if "livia" in p.name)
    log = read_eval_log(str(livia_log))  # inspect_ai validates the whole log with its pydantic models
    assert log.status == "success" and log.eval.model == "anthropic/claude-opus-5-5"
    first = log.samples[0]
    roles = [m.role for m in first.messages]
    assert roles[:3] == ["system", "user", "assistant"] and "tool" in roles
    calls = [c for m in first.messages if m.role == "assistant" for c in (m.tool_calls or [])]
    assert [c.function for c in calls][:4] == ["post_message", "no_such_tool", "start_job", "send_invoice"]
    tools = [m for m in first.messages if m.role == "tool"]
    assert tools[0].tool_call_id == "p0" and tools[0].function == "post_message"
    assert tools[1].error is not None  # the unknown tool
    assert first.metadata["agent_id"] == "livia" and first.metadata["wake_id"] == first.id == first.uuid
    assert first.metadata["run_id"] == "teamrun" and "variant" in first.metadata

    async def scan():
        t = transcripts_from(str(out))
        seen = {}
        async with t.reader() as r:
            async for info in r.index():
                tr = await r.read(info, TranscriptContent(messages="all", events="all"))
                seen[info.transcript_id] = [m.role for m in tr.messages]
        return seen

    seen = asyncio.run(scan())
    wake_ids = {e.wake_id for e in evs if e.type == "wake_started"}
    assert set(seen) == wake_ids  # one Scout transcript per wake, keyed by wake id
    assert all(r[:2] == ["system", "user"] for r in seen.values())


def test_cli_export(run_dir, tmp_path, capsys):
    assert main(["export", str(run_dir), "--format", "csv", "--out", str(tmp_path / "c")]) == 0
    assert "exported 1 run(s) as csv" in capsys.readouterr().out
    assert (tmp_path / "c" / "wakes.csv").exists() and (tmp_path / "c" / "export-manifest.json").exists()
    assert main(["export", str(run_dir), "--format", "csv", "--out", str(tmp_path / "x"),
                 "--endpoint", "http://localhost:1"]) == 2


def test_openai_responses_bodies_convert_to_genai_messages():
    from ao.export_msgs import input_messages, output_messages
    from ao.models.fake import oa_text_response, oa_tool_response

    req = {"model": "gpt-6", "instructions": "SYS", "input": [
        {"role": "user", "content": [{"type": "input_text", "text": "# Wake"}]},
        *oa_tool_response("post_message", {"text": "hi"}, "call_9")["output"],
        {"type": "function_call_output", "call_id": "call_9", "output": "Posted."}]}
    system, msgs = input_messages(req)
    assert system == [{"type": "text", "content": "SYS"}]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[1]["parts"] == [{"type": "tool_call", "id": "call_9", "name": "post_message", "arguments": {"text": "hi"}}]
    assert msgs[2]["parts"] == [{"type": "tool_call_response", "id": "call_9", "response": "Posted."}]
    assert output_messages(oa_text_response("done")) == [{"role": "assistant", "finish_reason": "stop", "parts": [
        {"type": "reasoning", "content": "brief"}, {"type": "text", "content": "done"}]}]
    assert output_messages(oa_tool_response("x", {}))[0]["finish_reason"] == "tool_call"
