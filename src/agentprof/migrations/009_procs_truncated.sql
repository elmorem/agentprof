-- Migration 009: mark cycles whose process walk ran out of its time budget, so analysis can
-- tell a partial walk from a quiet machine. NULL = complete; 'walk' = the process list itself
-- is partial; 'rows' = every process was seen but not every interesting one was stored.
-- Truncation clusters at the worst moments of a memory-pressure incident (2026-12-05).
PRAGMA user_version = 9;

ALTER TABLE collection_coverage ADD COLUMN procs_truncated TEXT;
