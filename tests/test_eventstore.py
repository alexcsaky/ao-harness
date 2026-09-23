import sqlite3
import threading
from datetime import datetime, timezone

import pytest

from ao.clock import FakeClock
from ao.store.eventstore import GENESIS, EventReader, EventStore, verify

T0 = datetime(2026, 9, 23, 17, 0, tzinfo=timezone.utc)  # 10:00 Pacific


@pytest.fixture
def store(tmp_path):
    s = EventStore(tmp_path / "run", run_id="run1", condition_id="c1",
                   timezone="America/Los_Angeles", clock=FakeClock(T0))
    yield s
    s.close()


def test_append_builds_chain(store):
    a = store.append("run_started", {"x": 1})
    b = store.append("message", {"text": "hi"}, agent_id="livia", parent_ids=[a.event_id])
    c = store.append("message", {"text": "again"}, agent_id="livia")
    assert a.prev_hash == GENESIS and b.prev_hash == a.hash and c.prev_hash == b.hash
    assert (a.seq, b.seq, c.seq) == (1, 2, 3)
    assert (b.agent_seq, c.agent_seq) == (1, 2)
    assert b.parent_ids == [a.event_id]
    assert a.business_ts.startswith("2026-09-23T10:00:00") and a.business_ts.endswith("-07:00")
    assert verify(store.run_dir).ok


def test_database_refuses_update_and_delete(store):
    store.append("message", {"text": "hi"})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._conn.execute("UPDATE events SET payload = '{}' WHERE seq = 1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._conn.execute("DELETE FROM events")


def _tamper(run_dir, sql):
    """Simulate someone editing the file directly: drop the triggers, then edit."""
    conn = sqlite3.connect(run_dir / "events.db")
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("DROP TRIGGER events_no_delete")
    conn.execute(sql)
    conn.commit()
    conn.close()


def test_verify_detects_edited_payload(store):
    for i in range(5):
        store.append("message", {"i": i})
    store.close()
    _tamper(store.run_dir, "UPDATE events SET payload = '{\"i\":99}' WHERE seq = 3")
    rep = verify(store.run_dir)
    assert not rep.chain_ok
    assert "seq 3" in rep.problems[0]
    assert not rep.jsonl_ok  # mirror still holds the original


def test_verify_detects_deleted_event(store):
    for i in range(5):
        store.append("message", {"i": i})
    store.close()
    _tamper(store.run_dir, "DELETE FROM events WHERE seq = 2")
    assert not verify(store.run_dir).chain_ok


def test_verify_detects_edited_jsonl(store):
    store.append("message", {"i": 1})
    store.close()
    p = store.run_dir / "events.jsonl"
    p.write_text(p.read_text().replace('"i":1', '"i":2'))
    rep = verify(store.run_dir)
    assert rep.chain_ok and not rep.jsonl_ok


def test_blobs_roundtrip_and_verify(store):
    sha = store.put_json_blob({"b": [1, 2]})
    assert store.put_json_blob({"b": [1, 2]}) == sha  # content-addressed, deduplicated
    assert store.get_blob_json(sha) == {"b": [1, 2]}
    assert verify(store.run_dir).blobs_ok
    (store.run_dir / "blobs" / sha).write_bytes(b"corrupted")
    assert not verify(store.run_dir).blobs_ok


def test_concurrent_appends_keep_chain_valid(store):
    def worker(n):
        for i in range(50):
            store.append("message", {"w": n, "i": i}, agent_id=f"a{n}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rep = verify(store.run_dir)
    assert rep.ok and rep.n_events == 400
    seqs = [e.agent_seq for e in store.events(agent_id="a3")]
    assert seqs == list(range(1, 51))


def test_reopen_continues_chain(tmp_path):
    kw = dict(run_id="r", condition_id="c", timezone="America/Los_Angeles", clock=FakeClock(T0))
    s = EventStore(tmp_path / "run", **kw)
    s.append("a", {}, agent_id="livia")
    s.close()
    s = EventStore(tmp_path / "run", **kw)
    e = s.append("b", {}, agent_id="livia")
    s.close()
    assert e.seq == 2 and e.agent_seq == 2
    assert verify(tmp_path / "run").ok


def test_reader_is_read_only(store):
    store.append("message", {"i": 1})
    r = EventReader(store.run_dir)
    with pytest.raises(sqlite3.OperationalError):
        r._conn.execute("INSERT INTO blobs VALUES ('x','y',x'00')")
    assert [e.type for e in r.events(types=["message"])] == ["message"]
    r.close()


def test_payload_is_canonicalised(store):
    e = store.append("x", {"b": 1, "a": {"d": 2, "c": 3}})
    assert list(e.payload) == ["a", "b"]
    with pytest.raises(ValueError):
        store.append("x", {"bad": float("nan")})
    with pytest.raises(ValueError):
        store.append("x", {}, source="agent")


def test_line_separator_characters_do_not_break_the_jsonl_mirror(store):
    # U+2028, U+2029 and NEL are line breaks for str.splitlines() but not for JSONL.
    store.append("tool_call", {"content": "a" + chr(0x2028) + "b" + chr(0x2029) + "c" + chr(0x85) + "d"})
    rep = verify(store.run_dir)
    assert rep.ok, rep.summary()


def test_lone_surrogate_is_repaired_not_a_crash(store):
    e = store.append("tool_call", {"content": "broken emoji " + chr(0xD83D)})
    assert "�" in e.payload["content"]
    assert e.payload["_unicode_repaired"] == 1
    assert verify(store.run_dir).ok


def test_default_pii_tags(store):
    assert store.append("message", {"text": "hi"}).pii_fields == ["/text"]
    assert "/content" in store.append("tool_call", {"content": "x"}).pii_fields
    assert store.append("wake_started", {}).pii_fields == []


def test_mirror_catches_up_after_crash_between_sqlite_and_jsonl(tmp_path):
    kw = dict(run_id="r", condition_id="c", timezone="America/Los_Angeles", clock=FakeClock(T0))
    s = EventStore(tmp_path / "run", **kw)
    s.append("a", {})
    s.append("b", {})
    s.close()
    p = tmp_path / "run" / "events.jsonl"
    p.write_bytes(p.read_bytes().split(b"\n")[0] + b"\n")  # simulate losing the last mirror line
    assert not verify(tmp_path / "run").jsonl_ok
    s = EventStore(tmp_path / "run", **kw)  # reopening repairs the mirror from SQLite
    s.close()
    assert verify(tmp_path / "run").ok
