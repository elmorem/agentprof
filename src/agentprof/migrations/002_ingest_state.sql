-- Migration 002: incremental spool ingestion and idempotent re-ingest.
PRAGMA user_version = 2;

-- Byte offset already ingested per spool file. Updated in the same transaction as the
-- events it covers, so a crash can never double-ingest or skip a line.
CREATE TABLE ingest_state (
  path TEXT PRIMARY KEY,
  offset INTEGER NOT NULL,
  updated_ts_utc TEXT NOT NULL
);

-- Re-ingesting archived spool files (crash recovery / DB rebuild) must not duplicate events.
CREATE UNIQUE INDEX ux_je_dedupe ON job_event(job_id, event, mono_ns);

CREATE INDEX ix_job_requested ON job(requested_ts_utc);
CREATE INDEX ix_cc_ts ON collection_coverage(ts_utc);
CREATE INDEX ix_cl_ts ON collector_log(ts_utc);
