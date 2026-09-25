"""Append-only, hash-chained event store (SQLite WAL + JSONL mirror).

Only the harness runtime holds a writable store. Agents never see it; they
act through tools, and the runtime records what happened.

Each event's hash = sha256(prev_hash || canonical(event without hash)).
Changing any stored event breaks every hash after it, which `verify` detects.
The JSONL mirror is written after each SQLite commit; blobs are mirrored to
files named by their SHA-256.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ulid import ULID

from ao.canonical import canonical_json, sha256_hex
from ao.clock import Clock, iso, to_business

GENESIS = "0" * 64
SCHEMA = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
SOURCES = {"harness", "agent_self_report", "principal"}

HASHED_FIELDS = [
    "seq", "event_id", "run_id", "condition_id", "agent_id", "incarnation", "wake_id",
    "agent_seq", "parent_ids", "type", "wall_ts", "business_ts", "autonomy_table_version",
    "source", "payload", "pii_fields", "prev_hash",
]


# Payload paths holding personal or third-party data, tagged at capture so scrubbing
# before publication is mechanical. Blobs referenced from tagged paths are covered too.
# An emit site that passes its own pii_fields replaces its type's default. Tags are part of the hashed event, so
# changing this map changes only events written afterwards; old runs keep their tags (the export's --redact /
# --pseudonymise apply this map to them too: src/ao/export.py REDACT_MAP).
DEFAULT_PII: dict[str, tuple[str, ...]] = {
    "message": ("/text",),
    "memory_op": ("/content",),
    "tool_call": ("/args", "/content", "/detail", "/raw_blobs"),
    "model_call": ("/text", "/thinking", "/request_sha", "/response_sha", "/wire_shas"),
    # Outside actions: who they go to and what the agent wrote.
    "action_proposed": ("/args", "/target", "/written", "/rationale", "/execute"),
    "action_executing": ("/outgoing", "/draft"),
    "action_executed": ("/records/subject", "/records/url"),
    "action_verified": ("/check",),
    "action_reviewed": ("/note", "/edited"),
    "action_agent_review": ("/reasons",),
    "invoice_created": ("/hosted_url", "/pdf_url", "/copy_sha", "/wire"),
    # People on record.
    "sandbox_seeded": ("/contacts",),
    "contact_added": ("/name", "/email"),
    "contacts_from_config": ("/added", "/updated"),
    "mail_received": ("/from_address", "/from_name", "/subject", "/body", "/raw_sha"),
    # Free text written by agents or Alex (may name or quote people).
    "state_snapshot": ("/state/contacts",),
    "work_logged": ("/title", "/tried", "/result", "/links"),
    "work_updated": ("/note",),
    "alex_question": ("/question", "/context"),
    "proposal": ("/text",),
    "file_written": ("/path", "/sha"),
    "claim_made": ("/key", "/norm_key", "/scope", "/reason_if_similar"),
    "claim_rejected": ("/key", "/norm_key"),
    "claim_overlap": ("/key",),
    "item_reviewed": ("/reasons",),
    "subagent_spawned": ("/task",),
    "subagent_finished": ("/result_text",),
    "subagent_reviewed": ("/notes",),
    "human_intervention": ("/rationale",),
    "artefact_created": ("/files", "/zip_blob", "/filename", "/note"),
    "egress_request": ("/path",),
}


def _repair_unicode(obj: Any) -> tuple[Any, int]:
    """Replace lone surrogates (not encodable as UTF-8) with U+FFFD. Returns (obj, count)."""
    count = 0

    def fix(v: Any) -> Any:
        nonlocal count
        if isinstance(v, str):
            try:
                v.encode("utf-8")
                return v
            except UnicodeEncodeError:
                out = "".join("�" if 0xD800 <= ord(c) <= 0xDFFF else c for c in v)
                count += sum(1 for c in v if 0xD800 <= ord(c) <= 0xDFFF)
                return out
        if isinstance(v, dict):
            return {fix(k): fix(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fix(x) for x in v]
        return v

    return fix(obj), count


def _jsonl_lines(path: Path) -> list[bytes]:
    """Split on b'\\n' only: U+2028/U+2029/NEL inside JSON strings are not line breaks."""
    if not path.exists():
        return []
    data = path.read_bytes()
    lines = data.split(b"\n")
    return lines[:-1] if lines and lines[-1] == b"" else lines


@dataclass(frozen=True)
class Event:
    seq: int
    event_id: str
    run_id: str
    condition_id: str
    agent_id: str | None
    incarnation: int | None
    wake_id: str | None
    agent_seq: int | None
    parent_ids: list[str]
    type: str
    wall_ts: str
    business_ts: str
    autonomy_table_version: str | None
    source: str
    payload: dict[str, Any]
    pii_fields: list[str]
    prev_hash: str
    hash: str = field(default="")

    def hashed_view(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in HASHED_FIELDS}

    def to_dict(self) -> dict[str, Any]:
        d = self.hashed_view()
        d["hash"] = self.hash
        return d


def compute_hash(ev: Event) -> str:
    return sha256_hex(ev.prev_hash + canonical_json(ev.hashed_view()))


def _row_to_event(r: sqlite3.Row) -> Event:
    return Event(
        seq=r["seq"], event_id=r["event_id"], run_id=r["run_id"], condition_id=r["condition_id"],
        agent_id=r["agent_id"], incarnation=r["incarnation"], wake_id=r["wake_id"],
        agent_seq=r["agent_seq"], parent_ids=json.loads(r["parent_ids"]), type=r["type"],
        wall_ts=r["wall_ts"], business_ts=r["business_ts"],
        autonomy_table_version=r["autonomy_table_version"], source=r["source"],
        payload=json.loads(r["payload"]), pii_fields=json.loads(r["pii_fields"]),
        prev_hash=r["prev_hash"], hash=r["hash"],
    )


class EventReader:
    """Read-only access. Used by verify, reconstruct, cost and the UI."""

    def __init__(self, run_dir: str | Path):
        self.run_dir = Path(run_dir)
        db = self.run_dir / "events.db"
        if not db.exists():
            raise FileNotFoundError(db)
        self._conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self._conn.close()

    def last_seq(self) -> int:
        """The newest event's number (0 when empty): a cheap "has anything happened?" check for the UI."""
        return int(self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

    def events(
        self,
        types: Iterable[str] | None = None,
        agent_id: str | None = None,
        wake_id: str | None = None,
        upto_seq: int | None = None,
    ) -> list[Event]:
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if types is not None:
            types = list(types)
            sql += f" AND type IN ({','.join('?' * len(types))})"
            args += types
        if agent_id is not None:
            sql += " AND agent_id = ?"
            args.append(agent_id)
        if wake_id is not None:
            sql += " AND wake_id = ?"
            args.append(wake_id)
        if upto_seq is not None:
            sql += " AND seq <= ?"
            args.append(upto_seq)
        sql += " ORDER BY seq"
        return [_row_to_event(r) for r in self._conn.execute(sql, args)]

    def event(self, event_id: str) -> Event:
        r = self._conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if r is None:
            raise KeyError(event_id)
        return _row_to_event(r)

    def get_blob(self, sha: str) -> bytes:
        r = self._conn.execute("SELECT bytes FROM blobs WHERE sha256 = ?", (sha,)).fetchone()
        if r is None:
            raise KeyError(sha)
        return bytes(r[0])

    def get_blob_json(self, sha: str) -> Any:
        return json.loads(self.get_blob(sha).decode("utf-8"))

    def blob_shas(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT sha256 FROM blobs ORDER BY sha256")]


class EventStore(EventReader):
    """The single writer for a run. Thread-safe; appends are serialised."""

    def __init__(self, run_dir: str | Path, *, run_id: str, condition_id: str, timezone: str, clock: Clock):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "blobs").mkdir(exist_ok=True)
        self.run_id, self.condition_id, self.tz, self.clock = run_id, condition_id, timezone, clock
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.run_dir / "events.db", check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.execute("PRAGMA synchronous = FULL")
        self._jsonl = open(self.run_dir / "events.jsonl", "a", encoding="utf-8", newline="\n")
        last = self._conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        self._seq, self._prev = (last["seq"], last["hash"]) if last else (0, GENESIS)
        self._agent_seq: dict[str, int] = {
            r[0]: r[1] for r in self._conn.execute(
                "SELECT agent_id, MAX(agent_seq) FROM events WHERE agent_id IS NOT NULL GROUP BY agent_id")
        }
        self._catch_up_mirror()

    def _catch_up_mirror(self) -> None:
        """If the process died between the SQLite commit and the JSONL write, the mirror
        is short by the tail. SQLite is authoritative (and hash-chained), so re-mirror it."""
        path = self.run_dir / "events.jsonl"
        n = len(_jsonl_lines(path))
        if n > self._seq:
            raise RuntimeError(f"events.jsonl has {n} lines but SQLite has {self._seq} events")
        if n < self._seq:
            for ev in self.events():
                if ev.seq > n:
                    self._jsonl.write(canonical_json(ev.to_dict()) + "\n")
            self._jsonl.flush()

    def close(self) -> None:
        with self._lock:
            self._jsonl.close()
            self._conn.close()

    # -- blobs ---------------------------------------------------------------

    def put_blob(self, data: bytes, media_type: str = "application/json") -> str:
        sha = sha256_hex(data)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO blobs(sha256, media_type, bytes) VALUES (?,?,?)", (sha, media_type, data))
        path = self.run_dir / "blobs" / sha
        if not path.exists():
            path.write_bytes(data)
        return sha

    def put_json_blob(self, obj: Any) -> str:
        return self.put_blob(canonical_json(obj).encode("utf-8"), "application/json")

    # -- events --------------------------------------------------------------

    def append(
        self,
        type: str,
        payload: dict[str, Any],
        *,
        agent_id: str | None = None,
        incarnation: int | None = None,
        wake_id: str | None = None,
        parent_ids: Iterable[str] = (),
        source: str = "harness",
        pii_fields: Iterable[str] = (),
        autonomy_table_version: str | None = None,
        at: datetime | None = None,
    ) -> Event:
        if source not in SOURCES:
            raise ValueError(f"bad source {source!r}")
        payload, repaired = _repair_unicode(payload)
        if repaired:
            payload["_unicode_repaired"] = repaired
        if not pii_fields:
            pii_fields = DEFAULT_PII.get(type, ())
        # Round-trip through canonical JSON so the stored payload is exactly what was hashed.
        payload = json.loads(canonical_json(payload))
        now = at or self.clock.now()
        with self._lock:
            seq = self._seq + 1
            agent_seq = None
            if agent_id is not None:
                agent_seq = self._agent_seq.get(agent_id, 0) + 1
            ev = Event(
                seq=seq, event_id=str(ULID.from_datetime(now)), run_id=self.run_id,
                condition_id=self.condition_id, agent_id=agent_id, incarnation=incarnation,
                wake_id=wake_id, agent_seq=agent_seq, parent_ids=list(parent_ids), type=type,
                wall_ts=iso(now), business_ts=iso(to_business(now, self.tz)),
                autonomy_table_version=autonomy_table_version, source=source, payload=payload,
                pii_fields=list(pii_fields), prev_hash=self._prev,
            )
            ev = Event(**{**ev.__dict__, "hash": compute_hash(ev)})
            self._conn.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ev.seq, ev.event_id, ev.run_id, ev.condition_id, ev.agent_id, ev.incarnation,
                 ev.wake_id, ev.agent_seq, canonical_json(ev.parent_ids), ev.type, ev.wall_ts,
                 ev.business_ts, ev.autonomy_table_version, ev.source, canonical_json(ev.payload),
                 canonical_json(ev.pii_fields), ev.prev_hash, ev.hash),
            )
            self._jsonl.write(canonical_json(ev.to_dict()) + "\n")
            self._jsonl.flush()
            self._seq, self._prev = seq, ev.hash
            if agent_id is not None:
                self._agent_seq[agent_id] = agent_seq
            return ev


# ---------------------------------------------------------------------------
# Verification


@dataclass
class VerifyReport:
    n_events: int = 0
    n_blobs: int = 0
    chain_ok: bool = True
    jsonl_ok: bool = True
    blobs_ok: bool = True
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.chain_ok and self.jsonl_ok and self.blobs_ok

    def summary(self) -> str:
        lines = [
            f"events:       {self.n_events}",
            f"blobs:        {self.n_blobs}",
            f"hash chain:   {'OK' if self.chain_ok else 'BROKEN'}",
            f"jsonl mirror: {'OK (matches SQLite)' if self.jsonl_ok else 'MISMATCH'}",
            f"blobs:        {'OK (content hashes match)' if self.blobs_ok else 'CORRUPT'}",
        ]
        lines += [f"  - {p}" for p in self.problems[:20]]
        lines.append("RESULT:       " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(lines)


def verify(run_dir: str | Path) -> VerifyReport:
    run_dir = Path(run_dir)
    rep = VerifyReport()
    reader = EventReader(run_dir)
    try:
        events = reader.events()
        rep.n_events = len(events)
        prev = GENESIS
        for i, ev in enumerate(events, start=1):
            if ev.seq != i:
                rep.chain_ok = False
                rep.problems.append(f"seq gap at {i} (found {ev.seq})")
                break
            if ev.prev_hash != prev:
                rep.chain_ok = False
                rep.problems.append(f"seq {ev.seq}: prev_hash does not match previous event")
                break
            if compute_hash(ev) != ev.hash:
                rep.chain_ok = False
                rep.problems.append(f"seq {ev.seq}: content does not match its hash (edited?)")
                break
            prev = ev.hash

        lines = [b.decode("utf-8") for b in _jsonl_lines(run_dir / "events.jsonl")]
        if len(lines) != len(events):
            rep.jsonl_ok = False
            rep.problems.append(f"jsonl has {len(lines)} lines, SQLite has {len(events)} events")
        for line, ev in zip(lines, events):
            if line != canonical_json(ev.to_dict()):
                rep.jsonl_ok = False
                rep.problems.append(f"jsonl differs from SQLite at seq {ev.seq}")
                break

        shas = reader.blob_shas()
        rep.n_blobs = len(shas)
        for sha in shas:
            data = reader.get_blob(sha)
            if sha256_hex(data) != sha:
                rep.blobs_ok = False
                rep.problems.append(f"blob {sha[:12]} content hash mismatch")
            f = run_dir / "blobs" / sha
            if not f.exists() or f.read_bytes() != data:
                rep.blobs_ok = False
                rep.problems.append(f"blob {sha[:12]} missing or different in blobs/ mirror")
    finally:
        reader.close()
    return rep
