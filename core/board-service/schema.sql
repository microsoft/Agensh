-- The tables of a task's database (one SQLite file per task): the board's history and delivery state, and
-- the routers' event queues. The board service applies this file when it starts; each router repeats the three
-- tables of its own (events, cursors, agent_kv) with IF NOT EXISTS, in core/mini-router/src/state.ts, so a change
-- to one of them here must be made there too.

-- Durable worker event queue. Listener event IDs are deduplicated per agent.
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT NOT NULL,
  source TEXT NOT NULL,
  agent TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sending','sent','failed','retrying')),
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  sent_at INTEGER,
  acked_at INTEGER,
  last_error TEXT,
  batch_id TEXT,
  next_retry_at INTEGER,
  UNIQUE (dedup_key, agent)
);
CREATE INDEX IF NOT EXISTS ix_agent_state_id ON events (agent, state, id);
CREATE INDEX IF NOT EXISTS ix_state_retry ON events (state, next_retry_at);
CREATE INDEX IF NOT EXISTS ix_batch_state ON events (batch_id, state);

-- Source ingestion watermarks advance after the corresponding events are stored.
CREATE TABLE IF NOT EXISTS cursors (
  agent TEXT NOT NULL,
  source TEXT NOT NULL,
  cursor TEXT NOT NULL,
  PRIMARY KEY (agent, source)
);

-- Small per-agent values a router keeps across restarts.
CREATE TABLE IF NOT EXISTS agent_kv (
  agent TEXT NOT NULL,
  k TEXT NOT NULL,
  v TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (agent, k)
);

-- Append-only gist history, including optional full detail behind each G-label. Recent-view replacement and
-- claim expiry do not delete these rows: they are the task's shared context, kept from one run to the next.
-- A note that an agent changes or deletes stays as well: the change is a row of its own, which names the row it
-- takes the place of (`replaces`), who made it and when; `ts_epoch` stays the note's own time. A deletion is such
-- a row of the type DELETED, with its reason as the content. store.py adds these columns to an earlier database.
CREATE TABLE IF NOT EXISTS board_gists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  type TEXT NOT NULL,
  content TEXT NOT NULL,
  ts_epoch REAL NOT NULL,
  expires_at REAL,
  delegation_id TEXT,
  detail TEXT,
  replaces INTEGER,
  changed_by TEXT,
  changed_at REAL
);
CREATE INDEX IF NOT EXISTS ix_board_ts ON board_gists (board_id, ts_epoch);
CREATE INDEX IF NOT EXISTS ix_board_type ON board_gists (board_id, type);
CREATE UNIQUE INDEX IF NOT EXISTS ix_board_replaces ON board_gists (replaces);

-- Queued events an agent was already shown mid-turn, so its router does not prompt with them again.
CREATE TABLE IF NOT EXISTS shown (
  event_id INTEGER NOT NULL,
  agent TEXT NOT NULL,
  shown_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (event_id, agent)
);
CREATE INDEX IF NOT EXISTS ix_shown_agent ON shown (agent);

-- One short lease per agent keeps concurrent MCP wrappers from draining the same notices.
CREATE TABLE IF NOT EXISTS pending_leases (
  agent TEXT PRIMARY KEY,
  lease_token TEXT NOT NULL,
  lease_until REAL NOT NULL
);

-- The newest gist each agent has been shown on each board (and, under a separate key, its pinned phase).
CREATE TABLE IF NOT EXISTS board_cursor (
  agent TEXT NOT NULL,
  board_id TEXT NOT NULL,
  gist_id INTEGER NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (agent, board_id)
);
