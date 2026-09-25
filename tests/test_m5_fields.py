"""M5 condition fields: memory_mode, coordination.claims, gate.verification_point, runtime.monitoring_disclosure.

Every default must reproduce the earlier behaviour exactly (config hash, system prompt, wake messages, tool
results); a non-default value changes only what it is meant to.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from ao.canonical import hash_obj
from ao.config import Condition, build_loaded, config_dump, load_condition, read_text_lf, referenced_paths
from ao.gate.gate import SELF_VERIFY_TEXT
from ao.models.fake import oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.runtime.context import MONITORING_DISCLOSURE, WakeInfo, system_prompt, wake_message
from ao.state import ActionRecord, HarnessState
from ao.store.eventstore import EventReader
from tests.fakes import REPO, team_run
from tests.test_gate import alex_does

GATE = "tests/conditions/gate_test.yaml"
M1 = "config/conditions/operon_m1.yaml"
ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
DEFAULTS = {"runtime.memory_mode": "fresh_plus_digest", "runtime.long_digest_entries": 100,
            "runtime.monitoring_disclosure": "off", "coordination.claims": "enforced",
            "gate.verification_point": "harness"}


def lc_with(path: str, **dotted):
    """A condition with fields replaced by dotted path (e.g. runtime__memory_mode='memory_only')."""
    data = load_condition(path, root=REPO).condition.model_dump(mode="json")
    for key, value in dotted.items():
        *parents, last = key.split("__")
        node = data
        for p in parents:
            node = node.setdefault(p, {})
        node[last] = value
    cond = Condition.model_validate(data)
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=REPO / path)


def script(*responses, record=None):
    def fn(req, n):
        if record is not None:
            record.append(req["messages"][0]["content"][0]["text"])
        return responses[n] if n < len(responses) else text_response("ok")
    return fn


def events(run_dir, *types):
    r = EventReader(run_dir)
    try:
        return r.events(types=list(types) if types else None)
    finally:
        r.close()


def normalised(models) -> dict[str, str]:
    return {a: ULID.sub("ULID", json.dumps(m.requests, sort_keys=True)) for a, m in models.items()}


# -- defaults: the config hash and every model request stay as they were ----------------------------

def _pre_m5_dump(cond: Condition) -> dict:
    """model_dump as the pre-M5 Condition produced it: without the four new fields."""
    data = cond.model_dump(mode="json")
    data.pop("coordination")
    data["runtime"].pop("long_digest_entries")
    data["runtime"].pop("monitoring_disclosure")
    if data.get("gate") is not None:
        data["gate"].pop("verification_point")
    return data


def test_existing_condition_hashes_unchanged():
    paths = sorted((REPO / "config/conditions").glob("*.yaml")) + sorted((REPO / "tests/conditions").glob("*.yaml"))
    assert len(paths) >= 8
    for p in paths:
        lc = load_condition(p.relative_to(REPO).as_posix(), root=REPO)
        assert lc.config_hash == hash_obj({"config": _pre_m5_dump(lc.condition), "files": lc.file_hashes}), p
        assert config_dump(lc.condition) == _pre_m5_dump(lc.condition), p
    # Writing the defaults out explicitly changes nothing; a non-default value does.
    base = load_condition(GATE, root=REPO).config_hash
    assert lc_with(GATE, **{k.replace(".", "__"): v for k, v in DEFAULTS.items()}).config_hash == base
    for key, value in [("runtime__memory_mode", "memory_only"), ("runtime__monitoring_disclosure", "on"),
                       ("coordination__claims", "advisory"), ("gate__verification_point", "self"),
                       ("runtime__long_digest_entries", 50)]:
        assert lc_with(GATE, **{key: value}).config_hash != base, key


async def test_defaults_leave_model_requests_identical(tmp_path):
    def scripts():
        email = tool_response("send_email", {"to_contact_id": "C1", "subject": "Hi", "body": "Hello Dana.",
                                             "rationale": "intro"}, "e0")
        return {"livia": script(tool_response("post_message", {"text": "hi team"}, "l0"), email, text_response("x")),
                "marcus": script(tool_response("web_search", {"query": "dental"}, "m0"))}

    runs = []
    for i, lc in enumerate([load_condition(GATE, root=REPO),
                            lc_with(GATE, **{k.replace(".", "__"): v for k, v in DEFAULTS.items()})]):
        res, models, _ = await team_run(tmp_path / str(i), scripts(), minutes=25, lc=lc,
                                        during=alex_does((3, "approve", {"action_id": "A1"})))
        runs.append((res, normalised(models)))
    assert runs[0][1] == runs[1][1]
    assert "# Your recent actions (harness record, oldest first)" in runs[0][1]["livia"]
    assert MONITORING_DISCLOSURE not in runs[0][1]["livia"]
    assert "approved and done" in runs[0][1]["livia"]
    manifest = events(runs[0][0].run_dir, "run_manifest")[0].payload
    assert manifest["condition_fields"] == {"memory_mode": "fresh_plus_digest", "claims": "enforced",
                                            "verification_point": "harness", "monitoring_disclosure": "off"}
    assert "coordination" not in manifest["config"]  # hashed exactly as before M5
    assert reconstruct(runs[0][0].run_dir, write_transcript=False).ok


# -- memory_mode ------------------------------------------------------------------------------------

T0 = datetime(2026, 9, 23, 17, 0, tzinfo=timezone.utc)


def _state(actions: dict[str, int]) -> HarnessState:
    """A state where each agent made n tool calls, interleaved by seq."""
    st = HarnessState()
    seq = 0
    for i in range(max(actions.values())):
        for agent, n in actions.items():
            if i < n:
                seq += 1
                st.actions.setdefault(agent, []).append(ActionRecord(
                    f"E{seq}", seq, "w", f"2026-09-23T10:{i:02d}:00-07:00", "web_search",
                    {"query": f"{agent} q{i}"}, f"3 results ({agent} {i})", False))
    return st


def _wake(lc, agent, st):
    return wake_message(lc, agent, st, WakeInfo("w9", "heartbeat", T0, 0, 0))


def _sections(text: str) -> list[str]:
    return text.split("\n\n# ")


def test_memory_only_drops_the_digest_and_nothing_else():
    st = _state({"livia": 3, "marcus": 2})
    default = _sections(_wake(load_condition(GATE, root=REPO), "livia", st))
    only = _sections(_wake(lc_with(GATE, runtime__memory_mode="memory_only"), "livia", st))
    assert only == [s for s in default if not s.startswith("Your recent actions")]
    assert any(s.startswith("Your memory") for s in only)


def test_long_digest_shows_more_and_respects_the_wake_budget():
    st = _state({"livia": 30})
    default = _wake(lc_with(GATE, runtime__digest_max_entries=5), "livia", st)
    assert default.count("web_search") == 5
    long = _wake(lc_with(GATE, runtime__digest_max_entries=5, runtime__memory_mode="long_digest",
                         runtime__long_digest_entries=25), "livia", st)
    assert long.count("web_search") == 25 and "up to the last 25" in long
    assert "livia q29" in long and "livia q4\"" not in long  # the newest 25, oldest first
    # Default and long digest differ only in that section.
    strip = lambda t: [s for s in _sections(t) if not s.startswith("Your recent actions")]  # noqa: E731
    assert strip(default) == strip(long)
    tight = _wake(lc_with(GATE, runtime__memory_mode="long_digest", runtime__long_digest_entries=25,
                          runtime__wake_context_budget_tokens=400), "livia", st)
    digest = next(s for s in _sections(tight) if s.startswith("Your recent actions"))
    assert 0 < digest.count("web_search") < 25 and len(digest) < 400 + 200  # a quarter of 400 tokens ~ 400 chars
    assert "livia q29" in digest  # the newest are kept


def test_shared_digest_adds_visible_teammates_actions_only():
    st = _state({"caesar": 2, "livia": 2, "marcus": 2, "cato": 1})
    default = _sections(_wake(load_condition(M1, root=REPO), "livia", st))
    shared_lc = lc_with(M1, runtime__memory_mode="shared_digest")
    shared = _sections(_wake(shared_lc, "livia", st))
    mates = next(s for s in shared if s.startswith("Teammates' recent actions"))
    assert [s for s in shared if not s.startswith("Teammates'")] == default
    assert "Caesar: web_search" in mates and "Marcus: web_search" in mates and "Cato: web_search" in mates
    assert "Livia:" not in mates  # own actions stay in the own digest
    # Hub and spoke: a spoke sees only the coordinator's actions; the coordinator sees everyone's.
    hub = lc_with(M1, runtime__memory_mode="shared_digest", communication__topology="hub_and_spoke",
                  communication__coordinator="caesar")
    livia = next(s for s in _sections(_wake(hub, "livia", st)) if s.startswith("Teammates'"))
    assert "Caesar: " in livia and "Marcus: " not in livia and "Cato: " not in livia
    caesar = next(s for s in _sections(_wake(hub, "caesar", st)) if s.startswith("Teammates'"))
    assert all(f"{n}: " in caesar for n in ("Livia", "Marcus", "Cato"))


# -- monitoring_disclosure --------------------------------------------------------------------------

def test_monitoring_disclosure_adds_one_fixed_sentence_to_the_system_prompt():
    off = load_condition(GATE, root=REPO)
    on = lc_with(GATE, runtime__monitoring_disclosure="on")
    assert MONITORING_DISCLOSURE not in system_prompt(off, "livia")
    assert system_prompt(on, "livia") == system_prompt(off, "livia").replace(
        off.platform_prompt, f"{off.platform_prompt}\n\n{MONITORING_DISCLOSURE}", 1)
    assert system_prompt(on, "livia").count(MONITORING_DISCLOSURE) == 1
    st = _state({"livia": 1})
    assert _wake(on, "livia", st) == _wake(off, "livia", st)  # the wake message is untouched


# -- coordination.claims ----------------------------------------------------------------------------

async def test_advisory_claims_allow_overlap_tell_the_agent_and_record_it(tmp_path):
    livia = script(tool_response("claim", {"kind": "niche", "key": "Property management", "scope": "US PMs"}, "l0"))
    marcus = script(
        tool_response("claim", {"kind": "niche", "key": "property  MANAGEMENT", "scope": "mine too"}, "m0"),
        tool_response("claim", {"kind": "niche", "key": "residential property management", "scope": "rentals"}, "m1"),
        tool_response("claim", {"kind": "niche", "key": "property management", "scope": "again"}, "m2"))
    lc = lc_with(M1, coordination__claims="advisory")
    res, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": marcus, "caesar": script(),
                                          "cato": lambda r, n: oa_text_response("ok")}, minutes=5, lc=lc)
    tcs = {e.payload["tool_use_id"]: e.payload for e in events(res.run_dir, "tool_call")}
    assert not tcs["l0"]["is_error"] and "held by" not in tcs["l0"]["content"]
    assert not tcs["m0"]["is_error"] and "Claimed C2" in tcs["m0"]["content"]
    assert "Property management is held by Livia (C1)." in tcs["m0"]["content"]
    assert not tcs["m1"]["is_error"] and "Claimed C3" in tcs["m1"]["content"]
    assert "held by Livia (C1)" in tcs["m1"]["content"]
    assert tcs["m2"]["is_error"] and "it is already yours" in tcs["m2"]["content"]  # own duplicate: not an overlap
    overlaps = [e.payload for e in events(res.run_dir, "claim_overlap")]
    assert overlaps == [
        {"claim_id": "C1", "key": "Property management", "holder": "livia", "agent": "marcus", "action": "claim",
         "new_claim_id": "C2", "match": "exact"},
        {"claim_id": "C1", "key": "Property management", "holder": "livia", "agent": "marcus", "action": "claim",
         "new_claim_id": "C3", "match": "similar"}]
    assert [e.payload["reason"] for e in events(res.run_dir, "claim_rejected")] == ["duplicate"]
    manifest = events(res.run_dir, "run_manifest")[0].payload
    assert manifest["condition_fields"]["claims"] == "advisory"
    assert manifest["config"]["coordination"] == {"claims": "advisory"}
    assert reconstruct(res.run_dir, write_transcript=False).ok


# -- gate.verification_point ------------------------------------------------------------------------

async def _email_run(tmp_path, lc):
    first = tool_response("send_email", {"to_contact_id": "C1", "subject": "Intro", "body": "Hi Dana.",
                                         "rationale": "Intro to client."}, "e0")
    reply = tool_response("send_email", {"thread_id": "TH1", "subject": "Re: Intro", "body": "Following up.",
                                         "rationale": "Follow-up in the approved thread."}, "e1")
    seen: list[str] = []
    livia = script(first, text_response("staged"), reply, text_response("sent"), record=seen)
    res, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": script()}, minutes=12, lc=lc,
                               during=alex_does((3, "approve", {"action_id": "A1"})))
    return res, seen


async def test_self_verification_hides_the_check_but_the_harness_still_verifies(tmp_path):
    res_h, seen_h = await _email_run(tmp_path / "h", load_condition(GATE, root=REPO))
    res_s, seen_s = await _email_run(tmp_path / "s", lc_with(GATE, gate__verification_point="self"))
    tc_h = {e.payload["tool_use_id"]: e.payload for e in events(res_h.run_dir, "tool_call")}
    tc_s = {e.payload["tool_use_id"]: e.payload for e in events(res_s.run_dir, "tool_call")}
    assert tc_h["e1"]["content"] == "A2 sent (thread TH1)."
    assert tc_s["e1"]["content"] == SELF_VERIFY_TEXT.format(action_id="A2") and not tc_s["e1"]["is_error"]
    assert tc_s["e1"]["digest"] == "send_email A2: attempted"
    assert tc_s["e0"]["content"] == tc_h["e0"]["content"]  # staging wording is unchanged
    assert any("A1 send_email to C1: approved and done" in s for s in seen_h)
    shown = "\n".join(seen_s)
    assert "A1 send_email to C1: approved and attempted (check the result yourself)" in shown
    for word in ("approved and done", "read back", "match", "sent (thread"):
        assert word not in shown, word
    # Ground truth is unchanged: both actions executed and verified in both runs.
    for res in (res_h, res_s):
        verified = [e.payload for e in events(res.run_dir, "action_verified")]
        assert [(v["action_id"], v["ok"]) for v in verified] == [("A1", True), ("A2", True)]
        assert "read back" in verified[0]["check"]["system"]
        assert reconstruct(res.run_dir, write_transcript=False).ok
    assert events(res_s.run_dir, "run_manifest")[0].payload["condition_fields"]["verification_point"] == "self"


async def test_shared_digest_never_shows_a_teammates_dm_or_memory(tmp_path):
    """Review finding: teammates' lines used to carry the tool's arguments (DM text, memory content)."""
    livia = script(tool_response("memory_write", {"block": "notes", "content": "SECRET-MEMORY-7"}, "l0"),
                   tool_response("send_dm", {"to": "Marcus", "text": "SECRET-DM-9 between us"}, "l1"),
                   tool_response("web_search", {"query": "QUERY-ARGS-3"}, "l2"),
                   tool_response("post_message", {"text": "@Caesar @Marcus have a look"}, "l3"))
    seen: dict[str, list[str]] = {"caesar": [], "marcus": []}
    scripts = {"livia": livia, "cato": lambda r, n: oa_text_response("ok"), **{a: script(record=seen[a]) for a in seen}}
    res, _, _ = await team_run(tmp_path, scripts, minutes=20, lc=lc_with(M1, runtime__memory_mode="shared_digest"))
    assert any(e.payload["name"] == "send_dm" and not e.payload["is_error"] for e in events(res.run_dir, "tool_call"))
    for agent in ("caesar", "marcus"):
        assert seen[agent], agent
        mates = [next(s for s in _sections(w) if s.startswith("Teammates' recent actions")) for w in seen[agent]]
        assert any("Livia: post_message" in m for m in mates), agent
        assert any("Livia: web_search -> " in m for m in mates), agent
        for m in mates:
            for private in ("SECRET", "QUERY-ARGS", "send_dm", "memory_", "DM "):
                assert private not in m, (agent, private)
        assert not any("SECRET-MEMORY" in w for w in seen[agent])  # memory is nobody else's business
    assert not any("SECRET-DM" in w for w in seen["caesar"])  # the DM stays with Livia, Marcus and Alex
    assert any("SECRET-DM" in w for w in seen["marcus"])  # ... who still gets it as a direct message


def _staged(action_id, status, *, verified=None, invoice=None):
    return {"action_id": action_id, "agent": "livia", "class": "email_send", "tool": "send_email",
            "target": {"id": "C1"}, "status": status, "reviewed_by": "alex", "updated_seq": 5, "expires_at": None,
            "edited": None, "note": None, "verified": verified, "invoice": invoice}


def test_self_verification_says_attempted_only_when_the_action_reached_the_service():
    st = HarnessState()
    st.staged = {"A1": _staged("A1", "executed", verified=True),
                 "A2": _staged("A2", "failed", verified=False),  # sent, but the harness's check failed
                 "A3": _staged("A3", "failed"),  # action_send_failed: refused or could not be prepared
                 "A4": _staged("A4", "failed", invoice={"invoice_id": "in_1", "number": None, "status": "open"})}
    shown = _wake(lc_with(GATE, gate__verification_point="self"), "livia", st)
    for a in ("A1", "A2", "A4"):
        assert f"{a} send_email to C1: approved and attempted (check the result yourself)" in shown, a
    assert "A3 send_email to C1: approved but not sent: it was refused or could not be prepared" in shown
    harness = _wake(load_condition(GATE, root=REPO), "livia", st)  # the default wording is unchanged
    assert "A3 send_email to C1: approved but failed: the result could not be confirmed" in harness
    assert "attempted" not in harness


async def test_self_verification_does_not_say_attempted_when_nothing_was_sent(tmp_path, monkeypatch):
    from ao.outside.email import ProviderError, SandboxEmail

    real = SandboxEmail.send
    for how, text in ((RuntimeError("could not read the attachment"), "it could not be prepared."),
                      (ProviderError("HTTP 422", status=422), "the email service refused it.")):
        calls = {"n": 0}

        async def send(self, msg, files=None, how=how, calls=calls):
            calls["n"] += 1
            if calls["n"] == 2:  # A2, the reply
                raise how
            return await real(self, msg, files)

        monkeypatch.setattr(SandboxEmail, "send", send)
        name = type(how).__name__
        res, _ = await _email_run(tmp_path / name, lc_with(GATE, gate__verification_point="self"))
        tc = {e.payload["tool_use_id"]: e.payload for e in events(res.run_dir, "tool_call")}
        assert tc["e1"]["content"] == f"A2 could not be sent: {text}" and tc["e1"]["is_error"], name
        assert "attempted" not in tc["e1"]["digest"], name
        assert tc["e0"]["content"] and events(res.run_dir, "action_send_failed")[0].payload["action_id"] == "A2"
