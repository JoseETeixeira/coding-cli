"""Schema of the event log (design item a).

``events`` is append-only: triggers stop UPDATE and DELETE. Two external-content FTS5 indexes follow it:
``events_fts`` (``porter unicode61``, word search with ``MATCH``) and ``events_tri`` (``trigram`` with
``detail='none'``, substring search with ``LIKE``; phrase ``MATCH`` does not work on it).

``sessions``, ``ingest_state`` and ``prompt_shas`` are writer projections. They are not events, and the
writer changes them.

``blobs`` (owner decision Q3) keeps the full text of Claude Code ``tool-results/*.txt`` files, lzma-compressed and
keyed by the sha256 of the redacted text. Claude Code deletes those files, so ``meta.origin`` does not last for
them. ``blobs`` is append-only, FTS does not index it, and ``memory_query`` cannot read it (it is not in
``READABLE``); ``memory_read full=true`` reads it.
"""
from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2

KINDS = (
    "user_msg", "assistant_msg", "tool_call", "tool_result", "system_prompt",
    "team_msg", "task", "question", "answer", "note", "kb_doc", "kb_removed",
)

# The tables, views and FTS shadow tables that ``memory_query`` can read.
READABLE = frozenset({
    "events", "sessions", "kb_current",
    "events_fts", "events_fts_data", "events_fts_idx", "events_fts_docsize", "events_fts_config",
    "events_tri", "events_tri_data", "events_tri_idx", "events_tri_docsize", "events_tri_config",
    "sqlite_master", "sqlite_schema",
})

DDL = """
CREATE TABLE IF NOT EXISTS events (
  id          INTEGER PRIMARY KEY,
  ts          TEXT NOT NULL,
  host        TEXT NOT NULL,
  agent       TEXT,
  team        TEXT,
  session_id  TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  kind        TEXT NOT NULL,
  role        TEXT,
  project     TEXT,
  tool        TEXT,
  content     TEXT NOT NULL,
  meta        TEXT,
  redacted    INTEGER NOT NULL DEFAULT 0,
  truncated   INTEGER NOT NULL DEFAULT 0,
  source_key  TEXT NOT NULL UNIQUE,
  UNIQUE(session_id, seq)
);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id, seq);
CREATE INDEX IF NOT EXISTS events_ts      ON events(ts);
CREATE INDEX IF NOT EXISTS events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS events_agent   ON events(agent, ts);
CREATE INDEX IF NOT EXISTS events_doc_key ON events(json_extract(meta, '$.doc_key'))
  WHERE kind IN ('kb_doc', 'kb_removed');

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'append-only'); END;

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(content, content='events', content_rowid='id',
  tokenize='porter unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS events_tri USING fts5(content, content='events', content_rowid='id',
  tokenize='trigram', detail='none');
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
  INSERT INTO events_fts(rowid, content) VALUES (new.id, new.content);
  INSERT INTO events_tri(rowid, content) VALUES (new.id, new.content);
END;

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY, host TEXT, agent TEXT, team TEXT, project TEXT,
  hub_session_id TEXT, started TEXT, ended TEXT, events INTEGER NOT NULL DEFAULT 0, preview TEXT);
CREATE INDEX IF NOT EXISTS sessions_ended ON sessions(ended);
CREATE TABLE IF NOT EXISTS ingest_state (source TEXT, path TEXT, inode INTEGER, offset INTEGER,
  size INTEGER, mtime REAL, extra TEXT, PRIMARY KEY (source, path)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, codec TEXT NOT NULL, data BLOB NOT NULL,
  bytes INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS blobs_no_update BEFORE UPDATE ON blobs
  BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS blobs_no_delete BEFORE DELETE ON blobs
  BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TABLE IF NOT EXISTS prompt_shas (sha TEXT PRIMARY KEY, event_id INTEGER NOT NULL) WITHOUT ROWID;

-- The current revision of each knowledge document. A document is one or more kb_doc parts with the same
-- meta.doc_key and meta.rev. The newest kb_doc or kb_removed event of a doc_key decides: kb_removed hides it.
-- The correlated lookup uses the partial index events_doc_key (one index search for each kb_doc row).
CREATE VIEW IF NOT EXISTS kb_current AS
  SELECT e.* FROM events e
  WHERE e.kind = 'kb_doc' AND (KB_LATEST_REV) = json_extract(e.meta, '$.rev');
"""

# The ``rev`` of the newest kb_doc or kb_removed event with the same doc_key as ``e`` (NULL when it is kb_removed).
KB_LATEST_REV = ("SELECT CASE WHEN le.kind = 'kb_doc' THEN json_extract(le.meta, '$.rev') END FROM events le"
                 " WHERE le.kind IN ('kb_doc', 'kb_removed')"
                 " AND json_extract(le.meta, '$.doc_key') = json_extract(e.meta, '$.doc_key')"
                 " ORDER BY le.id DESC LIMIT 1")
DDL = DDL.replace("KB_LATEST_REV", KB_LATEST_REV)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the schema if it is missing. The connection must be a writer connection."""
    conn.executescript(DDL)
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None
