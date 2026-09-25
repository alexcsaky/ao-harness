"""Personal data: new events are tagged at capture (DEFAULT_PII), and `ao export --redact / --pseudonymise` scrub
both new and old (untagged) events. Tags never change what agents see: verify and reconstruct still pass."""

import asyncio
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from ao.cli import main
from ao.export import REDACT_MAP, REDACTED, Scrubber, export
from ao.reconstruct import reconstruct
from ao.store.eventstore import DEFAULT_PII, verify
from tests.test_eventstore import store  # noqa: F401 (fixture)
from tests.test_gate import events
from tests.test_m5_export import _make_run

DANA = "dana@acme-dental.example"
SECRETS = [DANA, "Dana Reyes", "accounts@northwind.example", "thanks again for trying the pilot"]
PSEUD_DANA = "contact:" + hashlib.sha256(DANA.encode()).hexdigest()[:12]

# The survey's list: every type that carries personal data, and a path each must tag.
EXPECTED = {
    "action_proposed": ["/args", "/written", "/target", "/execute", "/rationale"],
    "action_executing": ["/outgoing", "/draft"],
    "state_snapshot": ["/state/contacts"],
    "work_logged": ["/title", "/tried", "/result"],
    "alex_question": ["/question", "/context"],
    "file_written": ["/sha"],
    "claim_made": ["/key"],
    "item_reviewed": ["/reasons"],
    "human_intervention": ["/rationale"],
    "egress_request": ["/path"],
    "contact_added": ["/name", "/email"],
    "sandbox_seeded": ["/contacts"],
    "contacts_from_config": ["/added", "/updated"],
    "invoice_created": ["/hosted_url", "/pdf_url", "/wire"],
    "action_agent_review": ["/reasons"],
    "mail_received": ["/from_address", "/from_name", "/body", "/subject"],
}


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    return asyncio.run(_make_run(tmp_path_factory.mktemp("pii")))


def _all_text(out: Path) -> str:
    """Every byte the export wrote, including the members of Inspect's zipped .eval logs."""
    parts = []
    for f in sorted(out.rglob("*")):
        if f.suffix == ".eval":
            with zipfile.ZipFile(f) as z:
                parts += [z.read(n).decode("utf-8", "replace") for n in z.namelist()]
        elif f.is_file():
            parts.append(f.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def test_new_events_of_each_type_carry_their_tags(store):  # noqa: F811
    for t, paths in EXPECTED.items():
        got = store.append(t, {"x": 1}).pii_fields
        assert got == list(DEFAULT_PII[t]) and set(paths) <= set(got), t
        assert set(DEFAULT_PII[t]) <= set(REDACT_MAP[t])  # the export map covers everything capture tags
    assert store.append("message", {"text": "hi"}, pii_fields=["/other"]).pii_fields == ["/other"]  # explicit wins
    assert store.append("wake_started", {}).pii_fields == []


def test_scripted_run_events_are_tagged_and_the_log_still_checks(run_dir):
    evs = events(run_dir)
    seen = {e.type for e in evs}
    for t in ("action_proposed", "action_executing", "sandbox_seeded", "invoice_created", "human_intervention",
              "mail_received", "state_snapshot"):
        if t in seen:
            assert all(e.pii_fields == list(DEFAULT_PII[t]) for e in evs if e.type == t), t
    assert {"action_proposed", "action_executing", "sandbox_seeded", "invoice_created"} <= seen
    assert verify(run_dir).ok
    assert reconstruct(run_dir, write_transcript=False).ok  # tags never reach an agent


@pytest.mark.parametrize("fmt", ["jsonl", "csv", "otel", "scout"])
def test_full_export_keeps_personal_data(run_dir, tmp_path, fmt):
    out = tmp_path / fmt
    assert export([run_dir], fmt, out)["privacy"] == "full"
    if fmt in ("jsonl", "csv"):
        assert DANA in _all_text(out)  # so the scans below are not vacuous


@pytest.mark.parametrize("fmt", ["jsonl", "csv", "otel", "scout"])
@pytest.mark.parametrize("mode", ["redact", "pseudonymise"])
def test_scrubbed_export_holds_no_contact_or_email_body(run_dir, tmp_path, fmt, mode):
    out = tmp_path / f"{mode}-{fmt}"
    assert export([run_dir], fmt, out, privacy=mode)["privacy"] == mode
    text = _all_text(out)
    for s in SECRETS:
        assert s.lower() not in text.lower(), (mode, fmt, s)
    if fmt == "jsonl":
        assert (REDACTED if mode == "redact" else PSEUD_DANA) in text


def test_pseudonymise_keeps_join_keys_stable(run_dir, tmp_path):
    def rows(out, table):
        return [json.loads(line) for line in (out / f"{table}.jsonl").read_text(encoding="utf-8").splitlines()]

    a, b = tmp_path / "a", tmp_path / "b"
    export([run_dir], "jsonl", a, privacy="pseudonymise")
    export([run_dir], "jsonl", b, privacy="pseudonymise")
    assert (a / "outside_actions.jsonl").read_text(encoding="utf-8") == (b / "outside_actions.jsonl").read_text(
        encoding="utf-8")
    oa = rows(a, "outside_actions")[0]
    assert oa["action_id"] == "A1" and oa["target_id"] == "C1"  # ids survive
    assert oa["target_email"] == PSEUD_DANA and oa["target_name"] == PSEUD_DANA  # name and email: one person
    assert oa["written"] and REDACTED in json.dumps(oa["written"])  # free text dropped
    claims = rows(a, "claims")
    assert claims and all(c["person"] == PSEUD_DANA and c["quote"] == REDACTED for c in claims)
    # The same person is the same pseudonym in the raw event log's other tables.
    assert PSEUD_DANA in (a / "tool_calls.jsonl").read_text(encoding="utf-8") + (a / "runs.jsonl").read_text(
        encoding="utf-8") + json.dumps(oa)


def test_old_untagged_events_are_scrubbed_by_the_map(tmp_path):
    from ao.store.eventstore import Event

    def ev(t, payload, pii=()):
        return Event(seq=1, event_id="E", run_id="r", condition_id="c", agent_id=None, incarnation=None, wake_id=None,
                     agent_seq=None, parent_ids=[], type=t, wall_ts="", business_ts="", autonomy_table_version=None,
                     source="harness", payload=payload, pii_fields=list(pii), prev_hash="0", hash="h")

    old = [ev("sandbox_seeded", {"contacts": [{"id": "C1", "name": "Dana Reyes (Acme Dental)", "email": DANA}]}),
           ev("action_proposed", {"action_id": "A1", "target": {"id": "C1", "name": "Dana Reyes (Acme Dental)",
                                                                "email": DANA},
                                  "written": {"body": "Hi Dana Reyes"}, "findings": [{"note": f"new: {DANA}"}]}),
           ev("mail_received", {"mail_id": "M1", "from_address": DANA, "body": "hello"},
              pii=["from_address", "body"])]  # an old tag without the leading slash
    r = Scrubber("redact", old)
    s = [r.event(e) for e in old]
    assert s[0].payload["contacts"] == [{"id": "C1", "name": REDACTED, "email": REDACTED}]
    assert s[1].payload["target"] == {"id": "C1", "name": REDACTED, "email": REDACTED}
    assert s[1].payload["written"] == {"body": REDACTED}
    assert s[1].payload["findings"] == [{"note": f"new: {REDACTED}"}]  # untagged mention: caught by the text scan
    assert s[2].payload["from_address"] == REDACTED and s[2].payload["mail_id"] == "M1"
    p = Scrubber("pseudonymise", old)
    t = p.event(old[1]).payload["target"]
    assert t == {"id": "C1", "name": PSEUD_DANA, "email": PSEUD_DANA}
    assert "/target" in p.event(old[1]).pii_fields  # the row's pii column says what was scrubbed


def test_cli_flags(run_dir, tmp_path, capsys):
    assert main(["export", str(run_dir), "--format", "jsonl", "--out", str(tmp_path / "r"), "--redact"]) == 0
    assert json.loads((tmp_path / "r" / "export-manifest.json").read_text(encoding="utf-8"))["privacy"] == "redact"
    assert main(["export", str(run_dir), "--format", "jsonl", "--out", str(tmp_path / "p"), "--pseudonymise"]) == 0
    assert DANA not in _all_text(tmp_path / "p")
    with pytest.raises(SystemExit):
        main(["export", str(run_dir), "--format", "jsonl", "--out", str(tmp_path / "x"), "--redact", "--pseudonymise"])
    capsys.readouterr()
