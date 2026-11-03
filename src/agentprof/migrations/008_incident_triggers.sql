-- Migration 008: incidents also start on sustained CPU saturation, not only on macOS's
-- pressure level. A root daemon (fseventsd) ballooning to ~19 GB pinned the CPU near 100 %
-- for eight minutes while macOS reported pressure "normal" throughout, so no incident was
-- recorded. Existing incidents are rebuilt from samples with the new rules (the collector
-- re-runs its one-time backfill when the meta key is absent; runaway rows merge on upsert).
PRAGMA user_version = 8;

ALTER TABLE pressure_incident ADD COLUMN trigger TEXT;      -- pressure | cpu | pressure+cpu
ALTER TABLE pressure_incident ADD COLUMN warning_s REAL;    -- time at macOS level >= warning
ALTER TABLE pressure_incident ADD COLUMN max_cpu_avg REAL;  -- highest rolling CPU mean (%)
DELETE FROM pressure_incident;
DELETE FROM meta WHERE key = 'incidents_backfilled';
