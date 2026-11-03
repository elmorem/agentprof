-- Migration 007: durable records of memory-pressure incidents and runaway processes.
-- Unlike the sample tables, these are never pruned by retention or the size cap: they are
-- small summaries and the evidence needed to explain freezes weeks later.
--
--  * runaway: a process group (a root process plus same-family descendants, e.g. a pytest
--    run and its xdist workers) whose combined phys_footprint crossed the spike threshold, or
--    that kept growing past the leak thresholds. One row per root identity (pid, ctime).
--  * pressure_incident: a stretch of macOS pressure level >= warning (stretches separated by
--    less than the merge gap are joined), with the conditions around it.
PRAGMA user_version = 7;

CREATE TABLE runaway (
  id INTEGER PRIMARY KEY,
  host_id TEXT NOT NULL,
  boot_id INTEGER,
  root_pid INTEGER NOT NULL,
  root_ctime_ns INTEGER NOT NULL,
  name TEXT,
  kind TEXT NOT NULL,                 -- 'spike' (fast growth) | 'leak' (slow growth)
  is_pytest INTEGER,                  -- 1 / 0; NULL when unknown (backfilled)
  label TEXT,                         -- project folder of the owning Claude session (last 2 parts)
  cwd_hash TEXT,
  first_seen_ts TEXT NOT NULL,        -- first sample at >= the tracking floor
  flagged_ts TEXT NOT NULL,
  peak_ts TEXT NOT NULL,
  last_seen_ts TEXT NOT NULL,
  start_footprint_u64 INTEGER,
  peak_footprint_u64 INTEGER NOT NULL,
  last_footprint_u64 INTEGER,
  max_procs INTEGER,
  max_threads INTEGER,
  source TEXT NOT NULL,               -- 'live' | 'backfill'
  UNIQUE (host_id, root_pid, root_ctime_ns)
);
CREATE INDEX ix_runaway_time ON runaway(first_seen_ts, last_seen_ts);

CREATE TABLE pressure_incident (
  id INTEGER PRIMARY KEY,
  host_id TEXT NOT NULL,
  boot_id INTEGER,
  start_ts TEXT NOT NULL,
  end_ts TEXT NOT NULL,
  duration_s REAL NOT NULL,           -- time at >= warning (sum of samples x interval)
  span_s REAL NOT NULL,               -- first to last warning sample
  max_level INTEGER NOT NULL,
  critical_s REAL NOT NULL,
  worst_ts TEXT,                      -- sample with the least available memory
  min_available_u64 INTEGER,
  max_compressor_u64 INTEGER,
  swapin_bytes_u64 INTEGER,
  swapout_bytes_u64 INTEGER,
  max_pytest_runs INTEGER,
  max_pytest_workers INTEGER,
  refusals_memory_pressure INTEGER,
  refusals_total INTEGER,
  top_groups_json TEXT,               -- [{name, footprint_u64, n}] at worst_ts
  runaway_ids_json TEXT,              -- runaway.id values overlapping the incident
  pattern TEXT,                       -- runaway-spike | runaway-leak | test-load | many-processes
  UNIQUE (host_id, start_ts)
);
CREATE INDEX ix_incident_time ON pressure_incident(start_ts);
