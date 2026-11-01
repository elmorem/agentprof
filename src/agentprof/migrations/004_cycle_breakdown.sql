-- Migration 004: split per-cycle cost so the §J.0 "process walk p99 < 50 ms" budget can be
-- measured directly (cycle_ms also includes ingest, host sampling and Docker polls).
PRAGMA user_version = 4;

ALTER TABLE collection_coverage ADD COLUMN proc_ms INTEGER;
ALTER TABLE collection_coverage ADD COLUMN docker_ms INTEGER;
