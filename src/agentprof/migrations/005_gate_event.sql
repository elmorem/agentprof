-- Migration 005: limiter decisions that happen *before* a command exists.
-- The pytest guard on the target machine is a Claude Code PreToolUse hook that rejects
-- (agents retry after a back-off) rather than queueing, so the queue cost is invisible to the
-- job wrapper. The hook reports each rejection via `agentprof gate`; analysis matches
-- rejections to the job that later ran in the same session to derive rejection back-off.
PRAGMA user_version = 5;

CREATE TABLE gate_event (
  id INTEGER PRIMARY KEY,
  attempt_id TEXT NOT NULL UNIQUE,          -- fresh UUID per rejected attempt
  host_id TEXT NOT NULL,
  ts_utc TEXT NOT NULL, mono_ns INTEGER NOT NULL,
  decision TEXT NOT NULL,                   -- 'rejected'
  reason TEXT NOT NULL,                     -- e.g. concurrency | workers | coverage
  category TEXT NOT NULL,                   -- e.g. pytest
  claude_session_hash TEXT,                 -- sha256(session id)[:12]
  cwd_hash TEXT,
  running INTEGER, limit_value INTEGER,     -- e.g. 8 running, limit 8
  source TEXT                               -- e.g. pytest-guard
);
CREATE INDEX ix_ge_ts ON gate_event(ts_utc);
CREATE INDEX ix_ge_session ON gate_event(claude_session_hash, category, ts_utc);
