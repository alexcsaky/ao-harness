"""Alex's inbox: the UI's only way to act on a run.

The UI (or `ao freeze`) appends rows here; the runner (the event store's
single writer) picks them up and records them as `source: principal` events.
This is the only path by which instructions count as Alex's. Agents have no
access to this file.

Kinds: post, dm, answer (M1); approve, deny, edit (staged actions) and
freeze, unfreeze, pause, resume (circuit breakers) (M2).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

KINDS = ("post", "dm", "answer", "approve", "deny", "edit", "freeze", "unfreeze", "pause", "resume",
         "test_pay")  # test_pay (M4): Alex marks a test-mode invoice paid
CONTROL_KINDS = ("freeze", "unfreeze", "pause", "resume")
REVIEW_KINDS = ("approve", "deny", "edit")

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
  id          INTEGER PRIMARY KEY,
  created_at  TEXT NOT NULL,
  kind        TEXT NOT NULL,
  to_agent    TEXT,
  question_id TEXT,
  text        TEXT NOT NULL,
  consumed_at TEXT,
  event_id    TEXT,
  action_id   TEXT,
  data        TEXT
);
"""
COLS = ("id", "created_at", "kind", "to_agent", "question_id", "text", "action_id", "data")


class Inbox:
    def __init__(self, run_dir: str | Path):
        self.path = Path(run_dir) / "inbox.db"
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(inbox)")}
        for col in ("action_id", "data"):  # inbox files written before M2
            if col not in have:
                self._conn.execute(f"ALTER TABLE inbox ADD COLUMN {col} TEXT")

    def close(self) -> None:
        self._conn.close()

    def add(self, *, created_at: str, kind: str, text: str = "", to_agent: str | None = None,
            question_id: str | None = None, action_id: str | None = None, data: dict[str, Any] | None = None) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown inbox kind {kind!r}")
        cur = self._conn.execute(
            "INSERT INTO inbox(created_at, kind, to_agent, question_id, text, action_id, data) VALUES (?,?,?,?,?,?,?)",
            (created_at, kind, to_agent, question_id, text, action_id,
             json.dumps(data, ensure_ascii=False) if data is not None else None))
        return int(cur.lastrowid)

    def pending(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(f"SELECT {', '.join(COLS)} FROM inbox WHERE consumed_at IS NULL ORDER BY id")
        out = []
        for r in rows:
            d = dict(zip(COLS, r))
            d["data"] = json.loads(d["data"]) if d["data"] else None
            out.append(d)
        return out

    def mark_consumed(self, item_id: int, consumed_at: str, event_id: str | None) -> None:
        self._conn.execute("UPDATE inbox SET consumed_at = ?, event_id = ? WHERE id = ?",
                           (consumed_at, event_id, item_id))
