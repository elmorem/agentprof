-- agentprof schema, migration 001 (spec §D.2). Applied via PRAGMA user_version.
PRAGMA user_version = 1;

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
-- keys: schema_version, host_id, machine_model, created_at

CREATE TABLE host_sample (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL, mono_ns INTEGER NOT NULL, seq INTEGER NOT NULL,
  host_id TEXT NOT NULL, boot_id INTEGER NOT NULL,          -- psutil.boot_time()
  cpu_percent REAL, cpu_percent_max_core REAL,
  load1 REAL, load5 REAL, load15 REAL,
  mem_total_u64 INTEGER, mem_available_u64 INTEGER,         -- available = ESTIMATE (macOS)
  mem_free_u64 INTEGER, mem_active_u64 INTEGER, mem_inactive_u64 INTEGER, mem_wired_u64 INTEGER,
  swap_total_u64 INTEGER, swap_used_u64 INTEGER,            -- occupancy (sysctl vm.swapusage)
  swapin_bytes_cum_u64 INTEGER, swapout_bytes_cum_u64 INTEGER,   -- cumulative swap activity
  compressor_bytes_u64 INTEGER,                            -- vm_stat occupied-by-compressor x page size
  compress_cum_u64 INTEGER, decompress_cum_u64 INTEGER,    -- vm_stat deltas computed at analysis time
  pagein_cum_u64 INTEGER, pageout_cum_u64 INTEGER,
  disk_read_bytes_cum_u64 INTEGER, disk_write_bytes_cum_u64 INTEGER,
  disk_read_ms_cum_u64 INTEGER, disk_write_ms_cum_u64 INTEGER,
  disk_busy_available INTEGER NOT NULL DEFAULT 0,           -- 0 = busy_time unsupported on macOS
  pressure_index REAL, pressure_source TEXT                 -- always 'heuristic' on macOS
);
CREATE INDEX ix_host_sample_ts ON host_sample(ts_utc);

CREATE TABLE process_sample (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL, mono_ns INTEGER NOT NULL,
  host_id TEXT NOT NULL, boot_id INTEGER NOT NULL,
  pid INTEGER NOT NULL, ctime_mono_ns INTEGER NOT NULL,     -- identity = (pid, ctime)
  ppid INTEGER, pgid INTEGER NOT NULL,
  name TEXT, exe_hash TEXT,                                -- sha256(exe)[:12]; never full path by default
  cmdline_redacted TEXT,                                    -- see §H; NULL if opt-in disabled
  state TEXT,
  cpu_user_s REAL, cpu_system_s REAL,                       -- cumulative process CPU times
  rss_u64 INTEGER, vms_u64 INTEGER,
  uss_u64 INTEGER, uss_sampled INTEGER NOT NULL DEFAULT 0,  -- 1 if footprint call succeeded
  num_threads INTEGER,
  job_id TEXT,                                              -- attribution (may be NULL)
  attribution TEXT NOT NULL DEFAULT 'none'                  -- 'pgid'|'descendant-walk'|'none'
);
CREATE INDEX ix_ps_job ON process_sample(job_id, ts_utc);
CREATE INDEX ix_ps_pgid ON process_sample(pgid, ts_utc);
CREATE INDEX ix_ps_ident ON process_sample(pid, ctime_mono_ns);

CREATE TABLE container_sample (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL, mono_ns INTEGER NOT NULL,
  host_id TEXT NOT NULL,
  container_id TEXT NOT NULL, container_name TEXT, image TEXT,   -- image name w/o tags by default
  cpu_percent REAL, cpu_cum_ns_u64 INTEGER,                  -- raw counters; deltas computed later
  mem_usage_u64 INTEGER, mem_limit_u64 INTEGER, pids INTEGER,
  net_rx_bytes_cum_u64 INTEGER, net_tx_bytes_cum_u64 INTEGER,
  blk_read_bytes_cum_u64 INTEGER, blk_write_bytes_cum_u64 INTEGER
);
CREATE INDEX ix_cs_ts ON container_sample(ts_utc);
CREATE INDEX ix_cs_container ON container_sample(container_id, ts_utc);

CREATE TABLE job (
  job_id TEXT PRIMARY KEY,                 -- UUID4
  host_id TEXT NOT NULL,
  requested_ts_utc TEXT, requested_mono_ns INTEGER,         -- wrapper invocation (pre-limiter)
  started_ts_utc TEXT, started_mono_ns INTEGER,              -- child exec (post-limiter grant)
  finished_ts_utc TEXT, finished_mono_ns INTEGER,
  outcome TEXT,                              -- success|failure|cancelled|infra_failure|unknown
  exit_code INTEGER, signal_number INTEGER,
  category TEXT NOT NULL,                    -- normalized (see categories.py)
  argv_redacted TEXT,                        -- redacted argv (opt-in levels, §H)
  cwd_hash TEXT, repo_label TEXT,            -- repo_label = basename of git toplevel (safe)
  claude_session_hash TEXT,                  -- sha256(CLAUDE_CODE_SESSION_ID)[:12] if present
  pgid INTEGER, controller_pid INTEGER,
  rusage_children_user_s REAL, rusage_children_sys_s REAL,
  rusage_children_maxrss_u64 INTEGER,        -- max single child (NOT a sum)
  limiter_wait_s REAL,                       -- started - requested (monotonic)
  queue_note TEXT                            -- free-form from `agentprof note`
);

CREATE TABLE job_event (
  id INTEGER PRIMARY KEY,
  job_id TEXT NOT NULL,
  ts_utc TEXT NOT NULL, mono_ns INTEGER NOT NULL,
  event TEXT NOT NULL,      -- requested|granted|started|finished|cancelled|note
  detail_json TEXT
);
CREATE INDEX ix_je_job ON job_event(job_id);

CREATE TABLE collector_log (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL,
  level TEXT NOT NULL,                       -- info|warn|error
  component TEXT NOT NULL,                    -- host|procs|docker|ingest|selfmon|service
  message TEXT, detail_json TEXT
);

CREATE TABLE collection_coverage (
  ts_utc TEXT NOT NULL,                      -- one row per sampler cycle
  mono_ns INTEGER NOT NULL,
  cycle_ms INTEGER, n_procs_seen INTEGER, n_procs_interesting INTEGER,
  uss_success INTEGER, uss_attempted INTEGER,
  docker_ok INTEGER, docker_skipped TEXT,
  self_cpu_percent_since_start REAL, self_rss_u64 INTEGER,
  gaps_json TEXT                              -- recorded sleep/wake or missed cycles
);
