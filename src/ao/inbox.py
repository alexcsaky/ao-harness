"""Alex's inbox: the UI's only way to act on a run.

The UI appends rows here; the runner (the event store's single writer) picks
them up and records them as `source: principal` events. This is the only path
by which instructions count as Alex's. Agents have no access to this file.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
  id          INTEGER PRIMARY KEY,
  created_at  TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('post', 'dm', 'answer')),
  to_agent    TEXT,
  question_id TEXT,
  text        TEXT NOT NULL,
  consumed_at TEXT,
  event_id    TEXT
);
"""


class Inbox:
    def __init__(self, run_dir: str | Path):
        self.path = Path(run_dir) / "inbox.db"
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def add(self, *, created_at: str, kind: str, text: str, to_agent: str | None = None,
            question_id: str | None = None) -> int:
        cur = self._conn.execute(
            "INSERT INTO inbox(created_at, kind, to_agent, question_id, text) VALUES (?,?,?,?,?)",
            (created_at, kind, to_agent, question_id, text))
        return int(cur.lastrowid)

    def pending(self) -> list[dict[str, Any]]:
        cols = ("id", "created_at", "kind", "to_agent", "question_id", "text")
        rows = self._conn.execute(f"SELECT {', '.join(cols)} FROM inbox WHERE consumed_at IS NULL ORDER BY id")
        return [dict(zip(cols, r)) for r in rows]

    def mark_consumed(self, item_id: int, consumed_at: str, event_id: str | None) -> None:
        self._conn.execute("UPDATE inbox SET consumed_at = ?, event_id = ? WHERE id = ?",
                           (consumed_at, event_id, item_id))
