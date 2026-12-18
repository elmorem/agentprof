-- Migration 010: actions agentprof takes (or, in dry-run, would take) on its own.
-- Each row records one decision of the steward (steward.py): what, why (the readings that
-- triggered it), the settings in force, and the result. Kept permanently, like incidents.
PRAGMA user_version = 10;

CREATE TABLE action (
  id INTEGER PRIMARY KEY,
  host_id TEXT NOT NULL,
  ts_utc TEXT NOT NULL,
  name TEXT NOT NULL,                 -- fseventsd-restart | docker-context | spotlight-check
  mode TEXT NOT NULL,                 -- dry-run | on
  outcome TEXT NOT NULL,              -- would | done | failed | verified | not-verified | needs-you
  reason_json TEXT,                   -- readings that triggered it
  settings_json TEXT,                 -- the action's settings at the time
  result_json TEXT                    -- command output, before/after readings
);
CREATE INDEX ix_action_ts ON action(ts_utc);
CREATE INDEX ix_action_name ON action(name, ts_utc);
