-- Migration 010: actions agentprof takes (or, in dry-run, would take) on its own.
-- Each row records one decision of the steward (steward.py): what, on what, why (the readings
-- that triggered it), the settings in force, and the result. A check of an earlier action
-- (verified / not-verified) shares its run_id. Kept permanently, like incidents.
PRAGMA user_version = 10;

CREATE TABLE action (
  id INTEGER PRIMARY KEY,
  host_id TEXT NOT NULL,
  ts_utc TEXT NOT NULL,
  run_id TEXT NOT NULL,               -- one per action run; its later check reuses it
  name TEXT NOT NULL,                 -- fseventsd-restart | docker-context | spotlight-check
  target TEXT NOT NULL DEFAULT '',    -- what it acted on (a context, a folder); '' when one thing
  mode TEXT NOT NULL CHECK (mode IN ('dry-run', 'on')),
  outcome TEXT NOT NULL CHECK (outcome IN
    ('would', 'done', 'failed', 'verified', 'not-verified', 'needs-you')),
  duration_ms INTEGER,                -- time the command took
  reason_json TEXT,                   -- readings that triggered it
  settings_json TEXT,                 -- the action's settings at the time
  result_json TEXT                    -- command output, before/after readings
);
CREATE INDEX ix_action_ts ON action(ts_utc);
CREATE INDEX ix_action_name ON action(name, ts_utc);
CREATE INDEX ix_action_outcome ON action(outcome, ts_utc);
CREATE INDEX ix_action_run ON action(run_id);
