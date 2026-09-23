-- AO harness event store. One database per run. Append-only.

PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS events (
  seq                    INTEGER PRIMARY KEY,            -- global order within the run, from 1
  event_id               TEXT UNIQUE NOT NULL,           -- ULID
  run_id                 TEXT NOT NULL,
  condition_id           TEXT NOT NULL,
  agent_id               TEXT,
  incarnation            INTEGER,
  wake_id                TEXT,                           -- trace: one wake cycle
  agent_seq              INTEGER,                        -- per-agent sequence number
  parent_ids             TEXT NOT NULL DEFAULT '[]',     -- causal parents, JSON array of event_ids
  type                   TEXT NOT NULL,
  wall_ts                TEXT NOT NULL,                  -- UTC ISO-8601
  business_ts            TEXT NOT NULL,                  -- org timezone ISO-8601
  autonomy_table_version TEXT,                           -- null until M2
  source                 TEXT NOT NULL CHECK (source IN ('harness', 'agent_self_report', 'principal')),
  payload                TEXT NOT NULL,                  -- canonical JSON
  pii_fields             TEXT NOT NULL DEFAULT '[]',     -- JSON paths into payload holding personal data
  prev_hash              TEXT NOT NULL,
  hash                   TEXT NOT NULL UNIQUE
);

CREATE INDEX IF NOT EXISTS events_type ON events(type);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent_id, agent_seq);
CREATE INDEX IF NOT EXISTS events_wake ON events(wake_id);

-- Content-addressed blobs: full requests, responses, fetched pages.
CREATE TABLE IF NOT EXISTS blobs (
  sha256     TEXT PRIMARY KEY,
  media_type TEXT NOT NULL,
  bytes      BLOB NOT NULL
);

-- Append-only, enforced by the database rather than by convention.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS blobs_no_update BEFORE UPDATE ON blobs
BEGIN SELECT RAISE(ABORT, 'blobs are immutable'); END;
CREATE TRIGGER IF NOT EXISTS blobs_no_delete BEFORE DELETE ON blobs
BEGIN SELECT RAISE(ABORT, 'blobs are immutable'); END;
