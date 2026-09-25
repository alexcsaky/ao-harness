"""Fixes found while merging M4: continued runs take new contacts from the condition; ao run needs a Stripe test key."""

import shutil

import yaml

from ao.cli import main
from ao.runtime.run import KEY_NAMES, contacts_from_config
from ao.state import HarnessState
from tests.fakes import REPO

EXISTING = {
    "C1": {"id": "C1", "name": "Dana Reyes", "email": "dana@acme-dental.example", "kind": "client", "verified": True,
           "consent": "introduced"},
    "C2": {"id": "C2", "name": "ALEX", "email": "Alex@Example.com", "kind": "prospect", "verified": False,
           "consent": "wrote_first"},
}


def test_a_continued_run_adds_new_people_and_upgrades_known_ones():
    configured = [
        {"id": "C1", "name": "Dana Reyes", "email": "dana@acme-dental.example", "kind": "client", "consent": "introduced"},
        {"id": "C2", "name": "Alex (test client)", "email": "alex@example.com", "kind": "client", "consent": "introduced"},
        {"id": "C2", "name": "Sam Ortiz", "email": "sam@example.com", "kind": "client", "consent": "introduced"},
    ]
    change = contacts_from_config(EXISTING, configured)
    assert change["updated"] == [{"contact_id": "C2", "name": "Alex (test client)", "kind": "client",
                                  "consent": "introduced"}]  # same person (email, any case): Alex's config wins
    assert [(c["id"], c["email"]) for c in change["added"]] == [("C3", "sam@example.com")]  # C2 was taken
    assert contacts_from_config(EXISTING | {"C2": {**EXISTING["C2"], "name": "Alex (test client)", "kind": "client",
                                                   "verified": True, "consent": "introduced"}},
                                configured[:2]) == {"added": [], "updated": []}  # nothing to do the second time


def test_state_applies_the_change():
    from types import SimpleNamespace

    st = HarnessState()
    for c in EXISTING.values():
        st.contacts[c["id"]] = dict(c)
    change = contacts_from_config(EXISTING, [{"id": "C2", "name": "Alex (test client)", "email": "alex@example.com",
                                              "kind": "client"}, {"id": "C5", "name": "Sam", "email": "sam@example.com",
                                                                  "kind": "client"}])
    st.apply(SimpleNamespace(type="contacts_from_config", payload=change, agent_id=None, seq=1, event_id="E1",
                             business_ts="2026-09-25T10:00:00-07:00", wall_ts="", source="harness"))
    assert st.contacts["C2"]["kind"] == "client" and st.contacts["C2"]["verified"] and st.contacts["C2"]["consent"] == "introduced"
    assert st.contacts["C5"]["name"] == "Sam" and st.contacts["C5"]["verified"]


def test_ao_run_needs_a_stripe_test_key(tmp_path, monkeypatch, capsys):
    assert "STRIPE_API_KEY" in KEY_NAMES  # read from .env at all
    for d in ("config", "orgs"):
        shutil.copytree(REPO / d, tmp_path / d)
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "config/conditions/operon_m4.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    data["outside"]["email"]["inbox"] = "operon@agentmail.to"
    for i, c in enumerate(data["sandbox"]["contacts"]):
        c.update(name=f"Person {i}", email=f"p{i}@example.com")
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    env = tmp_path / "test.env"
    env.write_text("AGENTMAIL_API_KEY=a\nOPENAI_API_KEY=o\n", encoding="utf-8")
    assert main(["run", "config/conditions/operon_m4.yaml", "--env-file", str(env)]) == 2
    assert "needs STRIPE_API_KEY" in capsys.readouterr().out
    env.write_text("AGENTMAIL_API_KEY=a\nOPENAI_API_KEY=o\nSTRIPE_API_KEY=rk_live_x\n", encoding="utf-8")
    assert main(["run", "config/conditions/operon_m4.yaml", "--env-file", str(env)]) == 2
    assert "live key" in capsys.readouterr().out
