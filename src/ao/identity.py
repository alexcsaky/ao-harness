"""Persistent agent identity across runs.

An agent is an entity with a permanent ID (ULID) that outlives any single run.
Its readable handle (e.g. `livia`) is unique within an org. Each agent has
numbered incarnations; the number goes up when its model changes, its memory is
reset, or it starts fresh without carrying state over. Continuing a run keeps
the same incarnation.

The registry (`agents.db`) is an index for convenience. The authoritative
record is in each run's log: the manifest records every agent's permanent ID
and incarnation, and `state_import` links a run to the one it continues. So
`rebuild_registry` can regenerate the registry from the run folders.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ulid import ULID

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  agent_uid  TEXT PRIMARY KEY,
  org        TEXT NOT NULL,
  handle     TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (org, handle)
);
CREATE TABLE IF NOT EXISTS incarnations (
  agent_uid   TEXT NOT NULL REFERENCES agents(agent_uid),
  number      INTEGER NOT NULL,
  provider    TEXT NOT NULL,
  model_id    TEXT NOT NULL,
  reason      TEXT NOT NULL,
  started_at  TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  PRIMARY KEY (agent_uid, number)
);
CREATE TABLE IF NOT EXISTS agent_runs (
  agent_uid   TEXT NOT NULL,
  incarnation INTEGER NOT NULL,
  run_id      TEXT NOT NULL,
  mode        TEXT NOT NULL,
  started_at  TEXT NOT NULL,
  PRIMARY KEY (agent_uid, run_id)
);
"""

MODES = ("fresh", "continue", "resume")


@dataclass(frozen=True)
class AgentIdentity:
    handle: str
    agent_uid: str
    incarnation: int
    reason: str  # why this incarnation exists: created | fresh_start | model_change | memory_reset | continued

    def to_dict(self) -> dict:
        return {"agent_uid": self.agent_uid, "incarnation": self.incarnation, "reason": self.reason}


@dataclass(frozen=True)
class AgentSpecLite:
    handle: str
    provider: str
    model_id: str


def decide_incarnation(previous: tuple[int, str, str] | None, spec: AgentSpecLite, mode: str,
                       reset_memory: bool) -> tuple[int, str]:
    """previous = (number, provider, model_id) of the latest incarnation, or None if new.

    Returns (incarnation number, reason). Pure, so the rules are easy to test.
    """
    if mode not in MODES:
        raise ValueError(mode)
    if previous is None:
        return 1, "created"
    number, provider, model_id = previous
    reasons = []
    if mode == "fresh":
        reasons.append("fresh_start")
    elif reset_memory:
        reasons.append("memory_reset")
    if (provider, model_id) != (spec.provider, spec.model_id):
        reasons.append("model_change")
    if reasons:
        return number + 1, "+".join(reasons)
    return number, "continued"


class AgentRegistry:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def lookup(self, org: str, handle: str) -> str | None:
        r = self._conn.execute("SELECT agent_uid FROM agents WHERE org=? AND handle=?", (org, handle)).fetchone()
        return r[0] if r else None

    def latest_incarnation(self, agent_uid: str) -> tuple[int, str, str] | None:
        r = self._conn.execute("SELECT number, provider, model_id FROM incarnations WHERE agent_uid=? "
                               "ORDER BY number DESC LIMIT 1", (agent_uid,)).fetchone()
        return (r[0], r[1], r[2]) if r else None

    def register_run(self, *, org: str, run_id: str, started_at: str, config_hash: str, mode: str,
                     agents: Iterable[AgentSpecLite], reset_memory: Iterable[str] = (),
                     known_uids: dict[str, str] | None = None,
                     known_previous: dict[str, tuple[int, str, str]] | None = None,
                     forced: dict[str, AgentIdentity] | None = None) -> dict[str, AgentIdentity]:
        """Assign each agent its permanent ID and incarnation for this run.

        known_uids: handle -> uid recorded in the source run (continue/resume), which wins over
        the registry so a lineage keeps its identity even if the registry was rebuilt.
        forced: identities already decided (used by rebuild_registry to replay a run's manifest).
        """
        reset = set(reset_memory)
        out: dict[str, AgentIdentity] = {}
        with self._conn:
            for spec in agents:
                if forced and spec.handle in forced:
                    ident = forced[spec.handle]
                    uid = ident.agent_uid
                    if self._conn.execute("SELECT 1 FROM agents WHERE agent_uid=?", (uid,)).fetchone() is None:
                        self._conn.execute("INSERT INTO agents VALUES (?,?,?,?)", (uid, org, spec.handle, started_at))
                    number, reason = ident.incarnation, ident.reason
                else:
                    uid = (known_uids or {}).get(spec.handle) or self.lookup(org, spec.handle)
                    previous = (tuple((known_previous or {})[spec.handle]) if spec.handle in (known_previous or {})
                                else self.latest_incarnation(uid) if uid else None)
                    if uid is None:
                        uid = str(ULID())
                        self._conn.execute("INSERT INTO agents VALUES (?,?,?,?)", (uid, org, spec.handle, started_at))
                    elif self._conn.execute("SELECT 1 FROM agents WHERE agent_uid=?", (uid,)).fetchone() is None:
                        self._conn.execute("INSERT INTO agents VALUES (?,?,?,?)", (uid, org, spec.handle, started_at))
                    number, reason = decide_incarnation(previous, spec, mode, spec.handle in reset)
                self._conn.execute("INSERT OR IGNORE INTO incarnations VALUES (?,?,?,?,?,?,?)",
                                   (uid, number, spec.provider, spec.model_id, reason, started_at, config_hash))
                self._conn.execute("INSERT OR REPLACE INTO agent_runs VALUES (?,?,?,?,?)",
                                   (uid, number, run_id, mode, started_at))
                out[spec.handle] = AgentIdentity(spec.handle, uid, number, reason)
        return out

    def describe(self, org: str | None, handle: str) -> dict | None:
        q = "SELECT agent_uid, org, handle, created_at FROM agents WHERE handle=?"
        args: list = [handle]
        if org:
            q += " AND org=?"
            args.append(org)
        r = self._conn.execute(q, args).fetchone()
        if r is None:
            return None
        uid = r[0]
        incs = [dict(zip(("number", "provider", "model_id", "reason", "started_at", "config_hash"), row))
                for row in self._conn.execute("SELECT number, provider, model_id, reason, started_at, config_hash "
                                              "FROM incarnations WHERE agent_uid=? ORDER BY number", (uid,))]
        runs = [dict(zip(("incarnation", "run_id", "mode", "started_at"), row))
                for row in self._conn.execute("SELECT incarnation, run_id, mode, started_at FROM agent_runs "
                                              "WHERE agent_uid=? ORDER BY started_at", (uid,))]
        return {"agent_uid": uid, "org": r[1], "handle": r[2], "created_at": r[3], "incarnations": incs, "runs": runs}


def rebuild_registry(runs_root: Path, registry_path: Path) -> int:
    """Regenerate the registry from run manifests, oldest first. Returns runs replayed."""
    from ao.store.eventstore import EventReader

    if registry_path.exists():
        registry_path.unlink()
    reg = AgentRegistry(registry_path)
    manifests = []
    for d in runs_root.glob("*"):
        if not (d / "events.db").exists():
            continue
        r = EventReader(d)
        try:
            m = next((e.payload for e in r.events(types=["run_manifest"])), None)
            started = next((e.wall_ts for e in r.events(types=["run_started"])), None)
        finally:
            r.close()
        if ((m or {}).get("experiment") or {}).get("registry", "shared") != "shared":
            continue  # an experiment run that kept its own registry: not the permanent agents' history
        if m and started:
            manifests.append((started, m))
    for started, m in sorted(manifests, key=lambda x: x[0]):
        specs = [AgentSpecLite(h, v["provider"], v["model_id"]) for h, v in m["models"].items()]
        lineage = m.get("lineage") or {"mode": "fresh"}
        forced = {h: AgentIdentity(h, v["agent_uid"], v["incarnation"], v["reason"])
                  for h, v in (m.get("agents") or {}).items()}
        reg.register_run(org=m["config"]["org"]["name"], run_id=m["run_id"], started_at=started,
                         config_hash=m["config_hash"], mode=lineage["mode"], agents=specs, forced=forced or None)
    reg.close()
    return len(manifests)
