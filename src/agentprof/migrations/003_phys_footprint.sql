-- Migration 003: per-process phys_footprint (macOS; Activity Monitor's "Memory").
-- USS needs task_for_pid, which macOS denies for almost every process even when owned by
-- the same user; phys_footprint via proc_pid_rusage does not. NULL = absent.
PRAGMA user_version = 3;

ALTER TABLE process_sample ADD COLUMN phys_footprint_u64 INTEGER;
