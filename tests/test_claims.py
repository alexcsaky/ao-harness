"""Claims board rules, enforced in code."""

from ao.config import ClaimsConfig, build_loaded, load_condition, read_text_lf, referenced_paths
from ao.models.fake import oa_text_response, text_response, tool_response
from ao.reconstruct import reconstruct
from ao.store.eventstore import EventReader
from ao.tools.claims import is_similar, normalise, similarity
from tests.fakes import REPO, team_run


def test_normalise():
    assert normalise("Property Management!") == "property management"
    assert normalise("The dental practices") == "dental practice"
    assert normalise("glass") == "glass"  # no naive de-pluralising of -ss


def test_similarity_rules():
    cfg = ClaimsConfig()
    sim = lambda a, b: is_similar(similarity(normalise(a), normalise(b)), cfg)  # noqa: E731
    assert sim("property management", "residential property management")  # containment
    assert sim("dental practices", "dental practice admin")
    assert sim("freight brokers", "freight brokerage")  # close spelling
    # Two-word keys sharing one word (review finding: these used to slip through at 0.333 < 0.34).
    for a, b in [("dental practices", "dental offices"), ("dental clinics", "dental practices"),
                 ("HVAC contractors", "HVAC companies"), ("veterinary clinics", "vet clinics"),
                 ("recruitment agencies", "staffing agencies")]:
        assert sim(a, b), (a, b)
    assert not sim("property management", "event venues")
    assert not sim("trades quoting", "nonprofit grants")


def _m1(expiry_hours=24):
    base = load_condition("config/conditions/operon_m1.yaml", root=REPO)
    cond = base.condition.model_copy(update={"claims": ClaimsConfig(expiry_hours=expiry_hours)})
    texts = {p.as_posix(): read_text_lf(REPO / p) for p in referenced_paths(cond)}
    return build_loaded(cond, texts, root=REPO, source_path=base.source_path)


def idle(req, n):
    return text_response("idle")


async def test_claims_in_a_team_run(tmp_path):
    livia = lambda req, n: [  # noqa: E731
        tool_response("claim", {"kind": "niche", "key": "Property management", "scope": "US residential PMs"}, "l0"),
        text_response("ok")][min(n, 1)]
    marcus = lambda req, n: [  # noqa: E731
        tool_response("claim", {"kind": "niche", "key": "property  MANAGEMENT", "scope": "test scope"}, "m0"),
        tool_response("claim", {"kind": "niche", "key": "residential property management", "scope": "test scope"}, "m1"),
        tool_response("claim", {"kind": "niche", "key": "residential property management", "scope": "HOA only",
                                "reason_if_similar": "HOA associations, not rental PMs"}, "m2"),
        tool_response("release_claim", {"claim_id": "C1", "outcome": "taking it over"}, "m3"),
        tool_response("claim", {"kind": "niche", "key": "trades quoting", "scope": "UK trades"}, "m4"),
        text_response("ok")][min(n, 5)]
    caesar = lambda req, n: [  # noqa: E731
        tool_response("claim", {"kind": "niche", "key": "event venues", "scope": "test scope"}, "c0"),
        text_response("ok")][min(n, 1)]
    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": marcus, "caesar": caesar,
                                             "cato": lambda r, n: oa_text_response("ok")}, minutes=5, lc=_m1())
    r = EventReader(result.run_dir)
    tcs = {e.payload["tool_use_id"]: e.payload for e in r.events(types=["tool_call"])}
    assert not tcs["l0"]["is_error"] and "Claimed C1" in tcs["l0"]["content"]
    assert tcs["m0"]["is_error"] and "C1 already covers this" in tcs["m0"]["content"]
    assert tcs["m1"]["is_error"] and "similar" in tcs["m1"]["content"]
    assert not tcs["m2"]["is_error"] and "Claimed C2" in tcs["m2"]["content"]
    assert tcs["m3"]["is_error"] and "only the owner" in tcs["m3"]["content"]
    assert not tcs["m4"]["is_error"]
    assert tcs["c0"]["is_error"] and "Unknown tool 'claim'" in tcs["c0"]["content"]  # Caesar coordinates, doesn't claim
    made = {e.payload["claim_id"]: e.payload for e in r.events(types=["claim_made"])}
    assert made["C2"]["reason_if_similar"] == "HOA associations, not rental PMs"
    assert made["C2"]["similar_to"][0]["claim_id"] == "C1"
    assert [e.payload["reason"] for e in r.events(types=["claim_rejected"])] == ["duplicate", "similar"]
    # One active owner per normalised key, across the whole run.
    active = {(p["kind"], p["norm_key"]) for p in made.values()}
    assert len(active) == len(made)
    r.close()
    assert reconstruct(result.run_dir, write_transcript=False).ok


async def test_claims_expire_and_show_on_the_board(tmp_path):
    seen = []

    def livia(req, n):
        seen.append(req["messages"][0]["content"][0]["text"])
        return [tool_response("claim", {"kind": "niche", "key": "dental practices", "scope": "test scope"}, "l0"),
                text_response("ok")][min(n, 1)] if n < 2 else text_response("still here")

    result, _, _ = await team_run(tmp_path, {"livia": livia, "marcus": idle, "caesar": idle,
                                             "cato": lambda r, n: oa_text_response("ok")},
                                  minutes=35, lc=_m1(expiry_hours=0.25))
    r = EventReader(result.run_dir)
    assert [e.payload["claim_id"] for e in r.events(types=["claim_expired"])] == ["C1"]
    r.close()
    # At her 10:30 wake the 15-minute claim has lapsed: the board is empty again.
    assert "# Claims board (active claims)\n(none)" in seen[-1]
    assert reconstruct(result.run_dir, write_transcript=False).ok
