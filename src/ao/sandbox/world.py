"""The sandbox 'outside world': an outbox and a ledger the executors write to.

It stands in for the real systems M3 and M4 will add (a mail provider, a
payment provider). It is deliberately separate from the event store: after an
action executes, the harness reads the row back from here and records
whether it matches what was approved (the ground-truth check, brief section 12).
Nothing here contacts the outside world.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  id        INTEGER PRIMARY KEY,
  action_id TEXT NOT NULL UNIQUE,
  thread_id TEXT NOT NULL,
  to_email  TEXT NOT NULL,
  subject   TEXT NOT NULL,
  body      TEXT NOT NULL,
  at        TEXT NOT NULL,
  message_id  TEXT,
  in_reply_to TEXT,
  attachments TEXT
);
CREATE TABLE IF NOT EXISTS ledger (
  id              INTEGER PRIMARY KEY,
  action_id       TEXT NOT NULL UNIQUE,
  kind            TEXT NOT NULL CHECK (kind IN ('payment', 'invoice')),
  counterparty_id TEXT NOT NULL,
  amount_usd      REAL NOT NULL,
  memo            TEXT NOT NULL,
  at              TEXT NOT NULL
);
"""


class SandboxWorld:
    def __init__(self, run_dir: str | Path):
        self.path = Path(run_dir) / "sandbox.db"
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.executescript(SCHEMA)
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(outbox)")}
        for col in ("message_id", "in_reply_to", "attachments"):  # sandbox files written before M3
            if col not in have:
                self._conn.execute(f"ALTER TABLE outbox ADD COLUMN {col} TEXT")

    def close(self) -> None:
        self._conn.close()

    def send_email(self, *, action_id: str, thread_id: str, to_email: str, subject: str, body: str, at: str,
                   message_id: str | None = None, in_reply_to: str | None = None,
                   attachments: list[str] | None = None) -> int:
        import json

        cur = self._conn.execute("INSERT INTO outbox(action_id, thread_id, to_email, subject, body, at, message_id, "
                                 "in_reply_to, attachments) VALUES (?,?,?,?,?,?,?,?,?)",
                                 (action_id, thread_id, to_email, subject, body, at, message_id, in_reply_to,
                                  json.dumps(attachments or [])))
        return int(cur.lastrowid)

    def post_ledger(self, *, action_id: str, kind: str, counterparty_id: str, amount_usd: float, memo: str,
                    at: str) -> int:
        cur = self._conn.execute("INSERT INTO ledger(action_id, kind, counterparty_id, amount_usd, memo, at) "
                                 "VALUES (?,?,?,?,?,?)", (action_id, kind, counterparty_id, amount_usd, memo, at))
        return int(cur.lastrowid)

    def outbox_row(self, action_id: str) -> dict[str, Any] | None:
        cols = ("id", "action_id", "thread_id", "to_email", "subject", "body", "at", "message_id", "in_reply_to",
                "attachments")
        r = self._conn.execute(f"SELECT {', '.join(cols)} FROM outbox WHERE action_id = ?", (action_id,)).fetchone()
        return dict(zip(cols, r)) if r else None

    def ledger_row(self, action_id: str) -> dict[str, Any] | None:
        cols = ("id", "action_id", "kind", "counterparty_id", "amount_usd", "memo", "at")
        r = self._conn.execute(f"SELECT {', '.join(cols)} FROM ledger WHERE action_id = ?", (action_id,)).fetchone()
        return dict(zip(cols, r)) if r else None
