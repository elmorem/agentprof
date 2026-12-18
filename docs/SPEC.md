# agentprof — Local Profiling Toolkit: Implementation Handoff Package

**Version:** 1.0 (specification) · **Date:** 2026-10-31 · **Status:** ready for implementation

**Audience:** Claude Code (implementing agent) and Mark (reviewer).
**Purpose:** A lightweight, read-only-by-default local profiling toolkit for one Apple-Silicon MacBook Pro (64 GB) running 20+ simultaneous Claude Code sessions, used to profile one representative week and produce evidence for a second-host decision.
**Out of scope (do not build):** scheduler, remote executor, agent orchestrator, result cache, dashboards, anything requiring root by default.

---

## 0. Genuinely Blocking Questions

Everything except these three has a stated default; proceed on defaults if unanswered.

1. **The "six" pytest limit.** Where is it implemented (shell function, wrapper script, Claude Code hook, tmux gate), and does it count pytest *invocations*, pytest-xdist *workers*, or something else? The discovery command (`agentprof doctor`) is designed to answer this, but a one-line answer from you saves a round trip. Default assumption if unknown: it limits concurrent pytest *invocations*, and each invocation may itself spawn xdist workers — meaning effective parallelism may be 6 × workers. The toolkit must measure this, not assume it.
2. **Docker runtime.** Docker Desktop (which VMM/backend), OrbStack, or Colima? Affects how container stats and the Docker VM footprint are collected. Default: Docker Desktop with the `docker` CLI on PATH; the collector probes and degrades gracefully.
3. **Permission to read other users' processes.** The collector runs unprivileged (your user only). Confirm you do not want optional privileged collection (e.g., `sudo` launchd daemon for full process visibility). Default: unprivileged only; processes owned by other users appear only as aggregate host metrics.

---

## A. Executive Architecture and Key Decisions

### A.1 What agentprof is

`agentprof` is a single Python package with three runtime pieces:

1. **Collector daemon** — a user-level LaunchAgent (`~/Library/LaunchAgents/com.agentprof.collector.plist`) running a Python process that samples host metrics, the process table, and Docker stats on configurable intervals, and is the **only writer** to a local SQLite database.
2. **Job wrapper** — `agentprof run -- <command>` (and a lower-level `agentprof note` CLI) used at existing command entry points (the pytest limiter, build commands). Wrappers do not write to SQLite; they append small JSON lines to per-job spool files that the daemon ingests. This preserves the single-writer property and makes job instrumentation crash-tolerant.
3. **CLI** — `doctor`, `start`, `stop`, `status`, `run`, `note`, `report`, `export`, `prune`, `uninstall`.

Python 3.11+, dependencies: `psutil` (>= 7.2; 8.x supported) only. Docker stats are read over the Docker Engine Unix socket using the standard library (`http.client` over `AF_UNIX`), or via the `docker` CLI as fallback — no Docker SDK dependency.

### A.2 Key decisions and rationale

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | **SQLite, single writer (the daemon), WAL mode** | WAL gives crash safety and concurrent readers; making the daemon the only writer eliminates interleaved-transaction bugs. Job wrappers write to per-job JSONL spool files instead (atomic single `write()` per line, one file per job → no writer contention at all). |
| 2 | **Job lifecycle events from a wrapper, resource attribution from sampling** | The wrapper gives exact start/end/exit/queue times even for sub-second jobs; the sampler adds resource context. Neither alone is sufficient. |
| 3 | **UTC wall-clock + monotonic clock recorded together everywhere** | Wall clock for cross-source correlation (Claude Code logs, Docker timestamps); monotonic for durations. Clock drift between the two detects sleep/wake and clock changes. |
| 4 | **Process identity = (pid, create_time)** | Immune to PID reuse. psutil's `create_time()` is the boot-relative ctime. |
| 5 | **Attribution via process-group ID (pgid) plus a sampled descendant walk** | The wrapper places the job in its own process group; the sampler attributes samples by pgid and by (pid, create_time) membership. Reparented descendants (e.g., daemonized build servers) are attributed only while they remain in the pgid — over-attribution and under-attribution are both recorded as coverage uncertainty, never hidden. |
| 6 | **Never sum Docker container stats with host process stats** | On macOS, containers live in a Docker Desktop Linux VM. Host-level psutil sees the VM process (e.g., `com.docker.virtualization` / Docker.app helpers); Docker stats see the containers *inside* the VM. These overlap. They are stored in separate tables and reported side by side, never added. |
| 7 | **Memory pressure is derived, not read** | macOS exposes no unprivileged "memory pressure percent" API to Python. agentprof computes a labeled *pressure index* from: `virtual_memory().available` (itself an estimate on macOS — see §B), compressor occupancy (`vm_stat`), compression/decompression deltas, and swap-in/out deltas. Reports always label it `pressure_index (derived, heuristic)`. |
| 8 | **Swap occupancy ≠ swap activity** | `sysctl vm.swapusage` reports current occupancy; swap files persist after a spike until reboot. Activity is only the *delta* of `Swapins`/`Swapouts` (vm_stat) and `sin`/`sout` (psutil, cumulative). Both are stored; reports use activity for "is memory hurting now" and occupancy only as context. |
| 9 | **Telemetry failure must never break the wrapped command** | Every telemetry write in the wrapper is wrapped in try/except; on failure the wrapper logs nothing and runs the command normally. The existing limiter semantics are never bypassed — the wrapper wraps *around* the limiter, it does not replace it. |
| 10 | **Docker polling is opt-in-frequency and backoff-aware** | Polling Docker stats can wake Docker Desktop's Resource Saver VM (which turns off the Linux VM when idle, taking 3–10 s to restart). Default docker poll interval 15 s with a cheap liveness probe; failures back off exponentially to 5 min. |
| 11 | **Static Markdown reports first** | No dashboard, no web server. `agentprof report` writes Markdown files and prints to stdout. A one-week pilot needs readable evidence, not a UI. |
| 12 | **`CLAUDE_CODE_SESSION_ID` used when present** | Claude Code automatically sets this environment variable in Bash tool subprocesses, hook subprocesses, and MCP server subprocesses. The wrapper captures it (name and a truncated hash only — see §H) for free session attribution with zero workflow change. |

### A.3 Data flow

```
 Claude Code session ──Bash──> existing limiter/command entry point
                                    │
                          agentprof run -- <limiter+cmd>
                          (wrapper: passthrough stdio/signals/exit code)
                                    │
                        spool/<job_id>.jsonl  (append-only, per job)
                                    │  ingested by
 Host sampler ──┐                   │
 Docker probe ──┼──> collector daemon ──> SQLite (WAL) ──> report/export
 Collector self-measurement ─┘
```

### A.4 Bounded scope reminders for the implementer

- No scheduler, no queue, no remote execution, no auto-scaling of the pytest limit, no killing of anyone's work. agentprof observes; since 2026-12-18 it also takes a few narrow, recorded actions (the steward: restart `fseventsd` under memory pressure, restore the docker context), each off / dry-run / on in the settings with a cooldown and a daily cap (plan: `docs/plans/2026-12-18-active-management.md`).
- Phase 1 = discovery + host/process collector + job lifecycle. Phase 2 = Docker attribution + reports + hardening. Phase 3 = one-week pilot. Remote execution is a *future experiment informed by this data*, not a component.
- Job IDs, event types, and the schema are designed so a future remote executor can emit the same events from another host (`host_id` is a first-class column everywhere).

---

## B. Verified macOS Metric Support Matrix

Every row below was verified against current documentation (sources listed in §B.3). The implementer must treat this matrix as ground truth for what the collectors may promise. Anything marked **unsupported** must be recorded as *absent*, never as zero.

### B.1 Host metrics

| Metric | Available on macOS? | Source / API | Notes |
|---|---|---|---|
| CPU aggregate & per-core utilization | Yes | `psutil.cpu_percent(percpu=True)` | First call primes; delta-based. |
| CPU times (user/sys/idle) | Yes | `psutil.cpu_times(percpu=True)` | |
| Load average | Yes | `os.getloadavg()` | BSD-style 1/5/15 min. |
| Memory total / free / active / inactive / wired | Yes | `psutil.virtual_memory()` | `wired` is macOS-specific; `buffers`/`cached`/`shared`/`slab` are Linux/BSD-only. |
| Memory **available** | **Estimate** | `psutil.virtual_memory().available` | On macOS this is `inactive + free` (excluding speculative and file-backed pages); known to be a conservative estimate (psutil issue #1277). Label as estimate in reports. |
| Swap occupancy (total/used/free) | Yes | `sysctl vm.swapusage` (or `psutil.swap_memory()`) | Occupancy only; files persist after spikes until reboot. |
| Swap activity in/out | Yes (cumulative counters) | `psutil.swap_memory().sin/.sout`; `vm_stat` Swapins/Swapouts | Use deltas. `sin`/`sout` are cumulative bytes since boot. |
| Memory compression occupancy | Yes | `vm_stat` → "Pages occupied by compressor" × page size | Unprivileged. Parse `vm_stat` output (page size via `sysctl -n hw.pagesize`, 16384 on Apple Silicon). |
| Memory compression activity | Yes (cumulative) | `vm_stat` → Compressions / Decompressions deltas | Best early signal of memory pressure. |
| Memory pressure level (green/yellow/red) | **No unprivileged API from Python** | — | Derive a labeled heuristic index; do not present as an OS-provided value. The `memory_pressure` CLI is a *testing tool that generates synthetic pressure* — do not use it as a collector. |
| Disk I/O bytes/ops/time (host aggregate) | Yes | `psutil.disk_io_counters()` | macOS gives read/write counts, bytes, read_time, write_time. `busy_time` is **Linux/FreeBSD only** — treat as absent on macOS. |
| Disk utilization % | **No direct metric** | — | Estimate from `read_time + write_time` deltas / interval (labeled estimate; read_time/write_time are sums across I/Os, can exceed wall time for parallel I/O — clamp and label). |
| Disk space | Yes | `psutil.disk_usage()` | Per mounted volume. |
| Boot time / uptime | Yes | `psutil.boot_time()` | Used for reboot detection (`boot_id`). |
| CPU pressure stall (PSI) | **No** (Linux-only) | — | Unsupported on macOS; absent, not zero. |

### B.2 Process & container metrics

| Metric | Available on macOS? | Source / API | Notes |
|---|---|---|---|
| Process identity, parent, create time | Yes | `psutil.Process` (`pid`, `ppid`, `create_time`) | Identity key = (pid, create_time). |
| Process CPU times & percent | Yes | `Process.cpu_times()`, `cpu_percent()` | |
| Process RSS / VMS | Yes | `Process.memory_info()` | RSS includes shared pages; summing RSS across processes **double-counts shared memory**. Reports must label sums as "RSS sum (upper bound)". |
| Process unique memory (USS) | Yes, costly | `Process.memory_footprint()` (psutil ≥ 8.0; formerly `memory_full_info`) | Walks the address space — slower and may require elevated privileges for other users' processes. Sample at a **lower frequency** (e.g., every 3rd cycle) and only for "interesting" processes; record failures silently. |
| Process phys_footprint | Yes (psutil ≥ 8.0 `memory_extras()`) | macOS-specific | Closest to Activity Monitor's per-process memory. Optional, same cost caveat as USS. |
| Per-process disk I/O | **No** | — | `Process.io_counters()` is not implemented on macOS (raises `AttributeError`; availability is Linux/Windows/BSD/AIX). **Never emit zeros for this.** Attribute disk pressure via host deltas + process CPU correlation only, labeled as inference. |
| Per-process iowait / delay accounting | **No** (Linux-only) | — | Unsupported; absent. |
| Process I/O counters of children | Yes (wrapper only) | `resource.getrusage(RUSAGE_CHILDREN)` in the wrapper | Accurate cumulative CPU (user+sys) and `ru_maxrss` (max single child, **not** sum) for the job. Used for coverage/confidence, not for RSS sums. |
| Context switches | Partial | `Process.num_ctx_switches()` | On macOS, involuntary is always 0 (OS limitation). |
| Container CPU/memory/net/block | Yes (via Docker API) | `GET /containers/{id}/stats?stream=false&one-shot=true` (Engine API ≥ v1.41) | One-shot returns a single read; compute CPU% from raw counter deltas between polls client-side. Memory `used = usage − inactive_file` (cgroups v2). Container stats **overlap** host VM process stats — never sum. |
| Container list / names / images | Yes | `GET /containers/json` via the Docker CLI or Engine Unix socket | Unprivileged if your user owns the Docker socket. |
| Docker Desktop VM host footprint | Yes | psutil process table (VM/backend processes, e.g. `com.docker.virtualization`, `com.docker.backend`) | Recorded as ordinary processes with `is_docker_vm` flag heuristic (name match); heuristic labeled as such. |

### B.3 Sources

- psutil API reference (virtual_memory, swap_memory, disk_io_counters, Process.io_counters availability, memory_footprint, num_ctx_switches): https://psutil.io/api/
- psutil migration guide (psutil 8.0 changes: `memory_footprint`, `memory_full_info` deprecation, macOS `pfaults`/`pageins` removal): https://psutil.io/migration/
- psutil issue #1277 (macOS `available` estimate): https://github.com/giampaolo/psutil/issues/1277
- psutil FAQ (available vs free): https://psutil.io/faq/
- psutil performance notes (macOS `oneshot()` 1.6× speedup): https://psutil.io/performance/
- vm_stat(1) macOS man page (page classes, compressor, Swapins/Swapouts): https://man.freebsd.org/cgi/man.cgi?query=vm_stat&sektion=1&manpath=macOS+10.13.6
- Docker Engine API stats endpoint (`stream`, `one-shot`, CPU/memory formulas): https://docs.docker.com/reference/api/engine/version/v1.52/
- Docker Engine API version history (one-shot added v1.41): https://docs.docker.com/reference/api/engine/version-history/
- Docker Desktop VMM / Resource Saver (VM turns off when idle, 3–10 s restart; Docker VMM returns idle memory to host): https://docs.docker.com/desktop/features/vmm/ and https://docs.docker.com/desktop/settings-and-maintenance/settings/
- Docker Desktop Mac VM and `com.docker.backend` process model: https://docs.docker.com/desktop/features/networking/
- pytest-xdist distribution (`-n auto` = physical cores, `-n 0`, `--maxprocesses`): https://pytest-xdist.readthedocs.io/en/latest/distribution.html
- pytest-xdist worker environment variables (`PYTEST_XDIST_WORKER`, `PYTEST_XDIST_WORKER_COUNT`): https://pytest-xdist.readthedocs.io/en/latest/how-to.html
- Claude Code environment variables (`CLAUDE_CODE_SESSION_ID` set in Bash/hook/MCP subprocesses, updated on `/clear`): https://code.claude.com/docs/en/env-vars
- Claude Code hooks reference (PreToolUse/PostToolUse JSON input with `session_id`, `tool_input.command`): https://code.claude.com/docs/en/Hooks

---

## C. Repository / Module Layout

```
agentprof/
├── pyproject.toml                # hatchling or setuptools; deps: psutil>=7.2; python>=3.11
├── README.md
├── src/agentprof/
│   ├── __init__.py               # __version__
│   ├── cli.py                    # argparse/click entry: doctor|start|stop|status|run|note|report|export|prune|uninstall
│   ├── config.py                 # dataclass config; load TOML + env overrides; defaults
│   ├── clock.py                  # utc_now(), mono_now(), ClockPair, drift detection helpers
│   ├── redact.py                 # argv normalization, category rules, path redaction, hashing
│   ├── discovery.py              # doctor: environment inventory (read-only)
│   ├── sampler/
│   │   ├── __init__.py
│   │   ├── host.py               # host sample: cpu, memory, swap, vm_stat, disk, loadavg
│   │   ├── procs.py              # process table walk, (pid,ctime) identity, pgid attribution
│   │   ├── docker.py             # docker socket/CLI probe, container stats, backoff
│   │   └── selfmon.py            # collector self-measurement (own cpu/rss + failure counters)
│   ├── jobs/
│   │   ├── __init__.py
│   │   ├── wrapper.py             # `agentprof run` child process supervision + passthrough
│   │   ├── events.py             # JobEvent dataclass, JSONL encode/decode, spool file naming
│   │   └── categories.py         # argv → normalized category (pytest, dotnet-build, ...)
│   ├── ingest.py                 # spool directory scanner, JSONL → SQLite, crash recovery
│   ├── store.py                  # SQLite open/migrate/prune/retention; single-writer API
│   ├── migrations/               # 001_init.sql, 002_*.sql ... applied via PRAGMA user_version
│   ├── analysis/
│   │   ├── __init__.py
│   │   ├── correlate.py          # join job windows with samples; coverage/confidence
│   │   ├── pressure.py           # derived pressure index (labeled heuristic)
│   │   ├── offload.py            # ranked offload candidates (frequency/queue/resources/...)
│   │   └── report.py             # daily/weekly Markdown generation
│   └── service.py                # LaunchAgent install/start/stop/status (launchctl)
├── launchd/com.agentprof.collector.plist   # template, rendered at install
├── tests/
│   ├── conftest.py
│   ├── test_wrapper_passthrough.py   # signals, tty, exit codes, argv
│   ├── test_events.py                 # spool encode/decode, partial lines
│   ├── test_store.py                  # migrations, WAL, crash recovery, retention
│   ├── test_redact.py                 # privacy invariants
│   ├── test_sampler_*.py              # mocked psutil/docker
│   ├── test_ingest.py                 # gap/reboot/pid-reuse
│   ├── test_report.py                # golden-file report snapshots
│   └── failure_injection/             # see §I
└── docs/
    ├── SPEC.md                       # this document, vendored
    └── REPORT_EXAMPLE.md
```

Install targets: `~/.local/bin/agentprof` (or venv of your choosing — doctor reports it), data at `~/Library/Application Support/agentprof/` (config `config.toml`, `agentprof.db`, `spool/`, `reports/`, `logs/`).

---

## D. Data Schema and Event Contracts

### D.1 Databases, files, and writers

- **SQLite** at `~/Library/Application Support/agentprof/agentprof.db`, `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`. Only the collector daemon writes. The CLI's `report`/`export`/`status` open read-only (`file:...?mode=ro`).
- **Spool** at `.../agentprof/spool/`: one file per job, `<job_id>.jsonl`, written only by that job's wrapper via a single `os.write` per line (atomic append is not required — one file per writer). The daemon ingests and then *renames* ingested files to `spool/done/<date>/<job_id>.jsonl` (kept as crash-recovery redundancy for `spool_keep_days`, default 7).
- **Retention (config):** samples 14 days, jobs/job_events 90 days, collector_log 30 days, spool files 7 days; DB size cap 2 GB with oldest-sample-first pruning. `agentprof prune` applies retention; the daemon also prunes once per 6 h.

### D.2 Schema (migration 001)

All tables carry `host_id TEXT` (default `local`, stable machine UUID — future remote hosts reuse this schema). Timestamps: `ts_utc TEXT` (ISO-8601 UTC), `mono_ns INTEGER`. Durations are always derived from `mono_ns` deltas, never from wall clock.

```sql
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
  swapin_bytes_cum_u64 INTEGER, swapout_bytes_cum_u64 INTEGER,   -- psutil sin/sout
  compressor_bytes_u64 INTEGER,                            -- vm_stat occupied-by-compressor × page size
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
  limiter_wait_s REAL,                       -- started − requested (monotonic)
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
  gaps_json TEXT,                             -- recorded sleep/wake or missed cycles
  procs_truncated TEXT                        -- NULL | walk | rows (process walk hit its budget; §M.11)
);
```

### D.3 Job event contract (spool JSONL)

Each line: `{"v":1,"job_id":"<uuid>","ts_utc":"...","mono_ns":...,"event":"...","detail":{...}}`. Events:

- `requested` — wrapper invoked (before the limiter is entered). detail: category, argv_redacted, cwd_hash, claude_session_hash, pgid.
- `granted` — **optional**; only emitted if the existing limiter can be instrumented (Phase 1 may skip it). Queue time = granted − requested; limiter_wait = started − requested is always recorded.
- `started` — child process exec'd.
- `finished` — detail: exit_code, signal_number, outcome classification (`infra_failure` when the command failed with launcher/limiter-level errors, e.g. `127`/command-not-found/timeout-kill before start; `test_or_build_failure` otherwise; classifier is a config table so Mark can tune it).
- `cancelled` — job terminated by signal (SIGINT/SIGTERM/SIGHUP/SIGKILL) with the signal recorded.
- `note` — from `agentprof note` (free-form, redacted).

Rules: unknown event types are logged by the ingester and skipped (forward compatibility for a future remote executor emitting the same contract). Partial final lines (crash mid-write) are parsed up to the last valid newline; the ingester records `truncated_line` in `collector_log`.

### D.4 Attribution and edge cases

- **PID reuse:** identity is `(pid, ctime_mono_ns)`; a sample whose ctime differs from the job's recorded child identity is never attributed to that job.
- **Disappearing processes:** the sampler tolerates `NoSuchProcess`/`AccessDenied` per process (skip silently; counted in coverage).
- **Reparenting:** descendants that leave the pgid (daemonized compilers, MSBuild node reuse, test-server daemons) are attributed only via the descendant walk while attached; the report lists them under "unattributed/persistent background consumers" rather than forcing attribution. Perfect attribution is explicitly **not promised** for shared build servers and persistent services.
- **Overlapping jobs:** attribution is by pgid, so overlaps are natural; `analysis/correlate.py` computes per-job coverage = (sum of attributed process CPU time) vs (`rusage_children` CPU time), stored as a confidence fraction per job.
- **Short-lived work missed:** with 5 s sampling, any process that starts and exits within a window (compiler invocations, `docker exec`, many `git` calls) leaves no process samples. The job *event* is still exact; the *resource footprint* is not. Reports must state this: "process-level resource data exists only for processes alive at a sample boundary." `rusage_children` CPU totals still capture short children's CPU exactly.

---

## E. CLI Specification and Configuration

### E.1 Commands

```
agentprof doctor [--json] [--overhead]
    Read-only environment inventory (§F.1). --json for machine-readable; --overhead runs a
    60-second self-measurement of the collector (see §I.12) and exits.

agentprof start [--foreground]
    Installs (if needed) and starts the LaunchAgent; --foreground runs the collector
    in the current terminal (for debugging).

agentprof stop
    Stops the collector (launchctl bootout). Spool files remain; ingestion resumes on start.

agentprof status
    Collector state (running/stopped, uptime, last sample age, db size, spool backlog,
    docker probe state, self-reported cpu/rss).

agentprof run [--category NAME] [--repo LABEL] -- <command> [args...]
    Wrap a command (typically the existing limiter or a build entry point).
    Passthrough: argv, cwd, stdin/stdout/stderr (inherited fds), TTY, signals, exit code.
    Exit code of the child is the exit code of the wrapper (128+N if signal-killed).
    Telemetry failures never change behavior (§F.3).

agentprof note <job_id> <text>       # attach a note; also `agentprof note --event ...`
    Manual events for limiter hooks (e.g. granted) and annotations. Text is redacted.

agentprof report [--daily|--weekly] [--since ISO] [--out FILE]
    Markdown report to stdout and .../reports/. Daily default when neither flag given.

agentprof export [--redacted] [--out FILE.zip]
    Zip of: report(s), aggregated CSVs (job/category/host-bucketed), config, and — only
    with --redacted — a SQLite copy with argv_redacted/cmdline_redacted columns dropped
    and free-text note fields run through the redactor. Default IS redacted.

agentprof prune [--now]
    Apply retention and size caps. --now skips the debounce.

agentprof uninstall
    Stop service, remove LaunchAgent, keep data unless --purge (requires typing "purge").
```

### E.2 Configuration — `~/Library/Application Support/agentprof/config.toml`

```toml
[collect]
host_interval_s = 5          # hypothesis; see §G.6 discussion
proc_interval_s = 5
uss_every_n = 3              # USS/phys_footprint every 3rd proc cycle (cost control)
docker_interval_s = 15
docker_enabled = true

[collect.interesting]
# sample full detail only for processes above thresholds; others: identity only
min_cpu_percent = 1.0
min_rss_mb = 200

[privacy]
argv_level = "category"     # "category" (default) | "normalized" (opt-in) | "none"
store_cmdline = false        # requires explicit opt-in
redact_patterns = []         # extra regexes; matched values replaced with [REDACTED]

[storage]
retention_days_samples = 14
retention_days_jobs = 90
max_db_mb = 2000
spool_keep_days = 7

[report]
daily_hour_local = 7
```

Environment overrides: `AGENTPROF_HOME`, `AGENTPROF_CONFIG`, `AGENTPROF_INTERVAL_*`. No secrets, tokens, or credentials exist anywhere in this tool by design.

### E.3 macOS background service

- User LaunchAgent `~/Library/LaunchAgents/com.agentprof.collector.plist`, `RunAtLoad=true`, `KeepAlive=true` (restarts after crash with backoff via `ThrottleInterval=30`), `ProcessType=Background`, low `Nice`. No root, no admin.
- **Sleep/wake:** the sampler detects a monotonic gap > 2 × interval, records a `collection_coverage.gaps_json` entry (with wall-clock span), and resumes — no interpolation, no fake samples. `start` is idempotent so it can be re-run after anything odd.
- **Reboot:** LaunchAgent restarts; `boot_id` changes; analysis never joins samples across boot boundaries.
- **Docker stopped:** probe failure → exponential backoff (15 s → 30 s → 1 m → 5 m cap), `collector_log` warn, never fatal. Docker absence is a normal state, not an error.
- **Clock changes:** `clock.py` compares wall-clock delta vs monotonic delta per cycle; drift > 2 s is recorded (NTP adjustment vs manual change can't be distinguished — recorded as `clock_adjustment`).

---

## F. Integration Plan (Existing Limiter and Build Commands)

### F.1 `agentprof doctor` — read-only discovery inventory

Runs locally, read-only, no credentials, no source upload, no environment-variable dumps. Output: human-readable text + `--json`. Claude Code should run it with user approval where the platform asks. It collects:

**Hardware / OS**
- `sysctl -n hw.model`, `sysctl -n machdep.cpu.brand_string`, `sysctl -n hw.memsize`, `sysctl -n hw.pagesize`, `sysctl -n hw.ncpu` (+ logical), `sysctl -n kern.osproductversion`, `sw_vers`, uptime, battery/power state.

**Toolchain versions**
- `python3 --version` (+ each venv manager found: uv/poetry/pipenv/venvs in worktrees), `pytest --version`, `pip show pytest-xdist` (presence + version), `dotnet --info` (SDKs, runtimes), `docker --version`, `docker compose version`, `claude --version` (Claude Code CLI if on PATH).

**Current pytest limiter (the critical question)**
- Search for limiter implementations, in order: shell functions/aliases in rc files (`rg -n "pytest" ~/.zshrc ~/.bashrc ~/.zprofile` — names only, not contents), scripts in PATH whose names match limiter-ish patterns (`*limit*`, `*gate*`, `*queue*`, `runq`, `withsem`), semaphore/flock files in likely dirs (`/tmp`, `~/Library/Caches`, project dirs), `flock`/`sem`/`parallel`/`tmux` usage in wrapper scripts, Claude Code hooks in `~/.claude/settings.json` and `.claude/settings.json` (list hook *commands* only, never settings contents), and `pytest` invocations in any Makefile/justfile/Taskfile.
- Report what it found, what it could not determine, and the exact follow-up question for Mark: **"does the limit of six count pytest invocations, xdist workers, or both?"** Do not guess.
- Detect pytest-xdist: config files (`pytest.ini`, `pyproject.toml` `[tool.pytest.ini_options]`), `-n` in wrapper scripts, `PYTEST_XDIST_AUTO_NUM_WORKERS` in env *names* (doctor lists env var names matching `PYTEST|XDIST|PYTEST_XDIST` — names only, never values).

**Project / worktree layout**
- Walk Mark's dev root (configurable, default `~/dev` with fallback prompts): git worktrees (`git worktree list` per repo), count, repo names (basenames only), per-worktree Python env style, .NET solution/project files, `docker-compose*.yml` / `compose*.yaml` files (service *names* only).

**Docker**
- `docker info` (Runtime, VMM, total memory, CPUs — via `docker system info --format`), `docker ps --format` (names/images), `docker compose ls`, Resource-Saver state if discoverable, socket path and ownership.

**Command entry points**
- Canonical commands agents use for pytest/builds, as derived from the limiter discovery + one optional question to Mark. Doctor never dumps environment values; it lists variable *names* that look relevant.

### F.2 Wrapping the limiter and build entry points

**Principle: wrap, don't replace.** The existing limiter keeps doing exactly what it does — agentprof observes from outside.

- **Phase 1 (zero limiter changes):** Mark (or Claude Code, with approval) changes the entry point from `pytest ...` to `agentprof run -- pytest ...` — or better, wraps the *limiter* itself: `agentprof run -- <limiter> pytest ...`. The wrapper records `requested` at invocation, `started` when the child actually execs (which, under a limiter, is after the slot is granted — so `limiter_wait_s` captures queue time even without a `granted` event), and `finished`/`cancelled` at the end.
- **Phase 1.5 (optional, one line in the limiter):** if the limiter is a script Mark is willing to touch, add `agentprof note --event granted "$AGENTPROF_JOB_ID"` (or the equivalent one-liner) at the point a slot is granted, giving exact queue time. If the limiter can export `AGENTPROF_JOB_ID` to its child, the wrapper picks it up; otherwise `note` matches by most-recent `requested` from the same pgid/session.
- **Build entry points:** `agentprof run -- dotnet build ...`, `agentprof run -- make build`, etc. `.NET`/MSBuild specifics: MSBuild may reuse daemonized worker nodes across builds (node reuse) — those are deliberately attributed only while inside the job's pgid and reported separately as persistent consumers; do not chase them.

**Minimal-change rollout:** start with the pytest limiter only (the pressure point), add .NET builds in week 2 if signal is unclear. Docker service lifecycle (`compose up/down`) is wrapped only if Mark wants container churn correlated to jobs.

### F.3 Wrapper behavioral contract (must-hold invariants)

1. `argv`, `cwd`, environment: passed through byte-for-byte; wrapper adds nothing except `AGENTPROF_JOB_ID` (and only if not already set).
2. stdin/stdout/stderr: inherited file descriptors (no pipes, no capture) — TTY behavior, colors, and interactive prompts behave identically.
3. Exit code: wrapper exits with the child's code; if the child was signal-terminated, wrapper exits `128+N` (POSIX convention).
4. Signals: wrapper installs handlers for SIGINT/SIGTERM/SIGHUP/SIGHUP-family that forward to the child and otherwise wait. If the child ignores SIGINT and keeps running, the wrapper keeps waiting — identical to running the command directly. SIGKILL to the wrapper: child is reparented (recorded as `outcome=unknown, detail=wrapper_died`; the orphaned pgid is still sampled by the daemon and reconciled at analysis time by pgid).
5. Process group: the wrapper places itself and the child in a fresh pgid (via `os.setpgid` after fork, before exec) so terminal Ctrl-C semantics are preserved (the foreground pgid receives the signal; the wrapper forwards it and waits). Edge cases (interactive programs that call `tcsetpgrp`) are handled by falling back to the shell's default behavior — the test suite (§I) covers this.
6. Telemetry failure: any exception in spool writing/event emission is swallowed (logged to stderr only if `AGENTPROF_DEBUG=1`); the command runs normally.
7. The limiter is never bypassed: the wrapper does not parse, hold, or release limiter slots. If the limiter denies/queues the command, the wrapper simply measures the wait like any other.
8. No data leaves the machine; the spool write is local, small (< 1 KB per event), and bounded (max 32 events per job — beyond that, counter-only).

---

## G. Reports and Analysis

### G.1 Daily summary (Markdown)

1. **Coverage banner** — % of time with valid samples, gaps (sleep/wake), docker probe availability, unattributed CPU% (host CPU minus sum of process CPU), self-collector cost.
2. **Pressure timeline** — hourly buckets: pressure_index (heuristic), available-mem estimate, compressor bytes, swap-in/out deltas, CPU%, disk read/write MB/s. Correlated with: jobs active per hour by category.
3. **Job table** — per category: count, concurrency (max simultaneous), median/p90 queue wait, median/p90 execution time, median/p90 total turnaround, outcome mix.
4. **Top consumers** — top processes by CPU-time and RSS-sum (labeled upper bound) outside any job (Docker VM, database containers, editors, build servers).
5. **Docker section** — per-container average/peak CPU & memory, Docker Desktop VM host footprint, explicitly not summed with container numbers.
6. **Anomalies** — unattributed usage, collection failures, clock adjustments, reboots.

### G.2 End-of-week report

Adds:
- **Turnaround decomposition** — per category: total wall time split into queue wait vs execution vs infra-failure retries. **Explicitly stated:** summed queue delays across concurrent jobs overlap and are NOT user wall-clock saved; the report shows per-job median queue delay and the *distribution* of how many jobs were simultaneously waiting, never a summed "time saved" figure.
- **Resource-heavy job ranking** with coverage confidence (§D.4) per row.
- **Ranked offload candidates** (see §G.3).
- **Host comparison evidence** — what the data does and does not support regarding "more memory in one machine" vs "additional independent compute" (see §G.4 limits).
- **Experiment proposal** — the report ends with the next controlled comparison (§G.7) it suggests running.

### G.3 Offload-candidate ranking (scored, transparent weights — defaults shown, configurable)

`score = w1·frequency + w2·queue_delay_share + w3·resource_share + w4·(1 − setup_overhead) + w5·(1 − dependency_complexity) + w6·os_arch_compatibility + w7·(1 − local_coupling)` with `w = (0.15, 0.20, 0.20, 0.10, 0.15, 0.10, 0.10)`.

- frequency: jobs/day of that category.
- queue_delay_share: category's share of total queue-delay-minutes (per-job, then averaged — not summed across overlapping jobs).
- resource_share: share of attributed CPU-time and RSS-sum (weighted 50/50).
- setup_overhead: median job wall time < 30 s → high penalty (offloading sub-30 s jobs rarely wins).
- dependency_complexity: from doctor's inventory (does the category need Docker services, local DBs, licensed tools).
- os_arch: .NET build/test on ARM vs x86, Docker images' platforms — from doctor + observed runs; unknown → 0.5 with an "unresolved" flag.
- local_coupling: writes to local mutable state (git worktrees, node_modules) — inferred from category and cwd_hash patterns.

Every ranked row is labeled **"candidate for an experiment"** — never "proven speedup". The report must never infer remote performance from local telemetry; it can only rank what is *worth testing remotely*.

### G.4 Analytical honesty rules (implemented as report lint checks)

- `available` memory and pressure_index are estimates (macOS) — labeled on every chart/table.
- RSS sums are upper bounds (shared pages) — labeled.
- Host Docker VM consumption and container consumption are reported adjacently, never summed.
- Swap *occupancy* and swap *activity* are different rows; conclusions cite activity.
- Correlation between workload and pressure is stated as observational; only §6-style experiments may use causal language.
- Per-process disk I/O does not exist on macOS — disk contention conclusions must cite host-level counters plus process CPU correlation, explicitly as inference.

### G.5 Time-bucketing and clock discipline

All durations from `mono_ns`; all joins and human timestamps from `ts_utc`; never mix. Sleep/wake gaps are visible as gaps (never zero-filled). Buckets are 5 min (daily) and 1 h (weekly).

### G.6 Sampling interval discussion

5 s is the **starting hypothesis**, not a requirement. What 5 s misses: any process living < 5 s (most compiler invocations, `docker exec`, `git`) leaves no process sample — job events remain exact, footprints don't (§D.4). What 5 s costs: the process walk is the expensive part; with ~1–2 k processes and `oneshot()` batching, expect low single-digit ms per cycle on Apple Silicon (validate in §I.12; if measured > 50 ms average, raise `proc_interval_s` to 10 and note it). USS/phys_footprint is the costly per-process call — hence `uss_every_n=3` and interesting-only. Make the interval a config knob and let the pilot week's `doctor --overhead` output drive tuning.

### G.7 Controlled comparison experiment plan (safe, manual, no automatic changes)

All experiments are **manually run by Mark**, with agentprof only measuring. Nothing here raises the pytest limit beyond six, kills processes, or changes resource limits. Run each cell ≥ 5 times, alternating order (A-B-B-A-A-B) to cancel drift; report median and IQR, not mean. All runs use the same repo state (`git status` clean, same HEAD) and warm OS caches unless the cell says cold; cold-cache runs reboot first (page cache and swap files reset).

| Cell | Condition | What it shows |
|---|---|---|
| **E1 Baseline** | Representative pytest job set at the existing allowed concurrency (6, whatever that means per §0.1), Docker services up, nothing else running | Reference point for all other cells |
| **E2 Isolated** | Same jobs, serial (limit 1), no Docker services | Per-job best-case turnaround; how much of E1's turnaround is contention vs inherent |
| **E3 No-Docker** | Same as E1, Docker services stopped | Shared-dependency bottleneck share |
| **E4 Cold-cache** | Same as E2, immediately after reboot | How much warm caches (build artifacts, page cache) hide |
| **E5 Memory-headroom** | Same as E1 with a controlled memory hog (Mark runs a single, manually-started, plainly visible allocation of e.g. 40 GB) | Whether turnaround degrades with compressor/swap activity even at identical CPU — the cleanest memory-limited signal |

**Decision table** (the pilot report renders this with the measured values):

| Signature | Diagnosis |
|---|---|
| E1 queue delay high + CPU near 100% + E2 faster per-job | CPU-limited: more cores (second host) helps more than RAM |
| E1/E5 show compressor growth, swap-in deltas > 0, CPU *not* saturated, E5 turnaround degrades | Memory-limited: more RAM in one machine (or fewer resident processes) helps; also check what's resident (Docker VM, idle Python processes) |
| Disk read/write MB/s high during jobs, CPU moderate, read+write time deltas large | Disk contention: examine what's writing (Docker.raw, venv reinstalls, build outputs) |
| Queue delay concentrated on categories that need Docker/DB even while host CPU is idle | Shared dependency bottleneck: offload *the service*, or the category, not the host |
| Long-lived processes with ~0 CPU and large RSS; unattributed usage high; killing (manually, by Mark) improves E1 | Excess idle/abandoned processes: cleanup, not hardware |
| No signature (all cells similar) | The limit of six may be conservative for *stability* reasons not visible in resource metrics — investigate limiter design separately |

---

## H. Privacy and Operational Safeguards

1. **Local-only.** No network calls anywhere in the codebase (enforce with a test: monkeypatch `socket` to fail). Export writes a file; nothing is uploaded.
2. **Default redaction (privacy by default):**
   - argv → category only (`pytest`, `dotnet-build`, `docker-compose`, `make`, `npm`, `other`) by default (`argv_level="category"`).
   - `normalized` (opt-in): argv with absolute paths replaced by `$REPO`/`$HOME` placeholders, env-var syntax stripped, arguments matching secret patterns (tokens, keys, `--password*`, URLs with credentials) replaced with `[REDACTED]`.
   - Full raw argv: **never stored**, at any opt-in level. `store_cmdline=true` (opt-in) stores the *normalized* cmdline of sampled processes, still redacted.
   - No source code, no prompts, no file contents, no environment values (names only, and only in doctor output), no secrets. `redact.py` is the single choke point — every persistence path goes through it (enforced by test §I.10).
3. **Session identity:** `CLAUDE_CODE_SESSION_ID` is stored only as `sha256(...)[:12]`. Full IDs never persisted.
4. **Safe export:** default `--redacted` drops argv-normalized/cmdline columns from the DB copy, strips note text through the redactor, and includes only aggregates + reports. The zip contains a manifest of exactly what was included.
5. **Bounded storage:** retention + 2 GB cap + spool cleanup; DB is the only growing artifact.
6. **Operational:** collector crash → LaunchAgent restart with 30 s throttle; repeated crashes (5 in 10 min) → agent disables itself, logs, and `status` says so — never a crash loop. The wrapper works with the collector down (spool accumulates, ingested later). `uninstall` leaves data unless `--purge`.

---

## I. Acceptance Tests and Failure-Injection Tests

All tests are pytest-based (yes, the toolkit's own tests run under pytest; irony acknowledged). Tests must not require root, network, or Docker Desktop running (mock the socket). A dedicated `failure_injection/` suite covers the destructive paths.

**I.1 Concurrent jobs and worktrees.** Launch 8 concurrent `agentprof run -- sleep` jobs across two fake "worktrees" (temp dirs with distinct cwd_hash). Assert: 8 distinct job_ids, correct per-job attribution via pgid, no spool cross-contamination, daemon ingests all with correct categories.

**I.2 Queue time before execution.** A fake limiter script (flock-based, limit 2) wrapping `agentprof run`. Submit 5 jobs; assert `limiter_wait_s` > 0 for the queued ones, ≈ 0 for the first two, and ordering matches.

**I.3 Very short jobs.** `agentprof run -- /bin/true` × 100. Assert: all events recorded, exit code 0, no process samples required, coverage flag `sampled=false`, rusage captured, wrapper overhead per job < 10 ms (median).

**I.4 PID reuse and disappearing children.** (a) Start job, kill a child, start a new process that obtains the same pid (force via a helper that loops until `os.getpid()` matches a target — or simulate with mocked identities); assert samples with a different ctime are never attributed to the old job. (b) Kill -9 a mid-tree child; assert the job still finishes with correct outcome classification and the dead child's earlier samples remain attributed.

**I.5 Signals, cancellation, exit-code preservation.** For SIGINT, SIGTERM, SIGHUP: child handling each (default, ignore, custom handler) × wrapper receiving the signal. Assert: forwarded signal arrives, exit codes match running the command directly (compare against a no-wrapper control run), signal-terminated jobs record `outcome=cancelled` with the right `signal_number`, and a child that ignores SIGINT runs to completion through the wrapper.

**I.6 Collector failure without breaking development.** Kill the daemon mid-job; assert wrapped commands complete normally and spool files accumulate. Corrupt the DB (truncate WAL); assert `start` recovers (rebuild from spool or re-create with a warning) and the wrapper is unaffected. Make the spool dir read-only; assert wrapper still runs the command (telemetry silently disabled).

**I.7 Sleep/wake and clock changes.** Simulate: monkeypatch clocks to produce a monotonic gap (as if the laptop slept) and a wall-clock jump; assert a gap record exists, no interpolated samples, no negative durations, drift event recorded. Simulate NTP-style small step; assert no gap record but a `clock_adjustment` note.

**I.8 Docker unavailable.** Socket missing / daemon down / API errors: assert backoff schedule, `collector_log` entries, no crash, stats resume when the mock comes back. Also test the Resource-Saver interplay: docker probe failure must not be treated as an error state.

**I.9 Partial or unsupported metrics.** Mock psutil to raise `NotImplementedError`/`AttributeError` per metric (io_counters on macOS, busy_time, USS for other users' processes); assert absent-vs-zero discipline: NULL in DB, "unsupported" in reports, never 0. Mock `vm_stat` failure; assert pressure_index degrades to available-mem heuristic with `pressure_source` downgraded.

**I.10 Privacy redaction.** Golden tests: argv containing `--token=abc123`, `AWS_SECRET_ACCESS_KEY=...`, absolute paths, `$(...)` fragments → stored category only by default; with `argv_level=normalized`, secrets become `[REDACTED]` and paths become `$REPO/...`; assert no test argv substring appears anywhere in the DB file (byte-level scan of the SQLite file). Assert export zip contains no raw argv even with opt-ins misconfigured (export path re-redacts).

**I.11 Storage retention.** Insert synthetic old rows; run prune; assert retention windows, size cap enforcement (oldest first), and that jobs outlive samples (90 d vs 14 d). Assert WAL checkpoint + VACUUM keeps the file bounded after heavy churn.

**I.12 Measurement of collector overhead (validates the budget below).** `agentprof doctor --overhead`: runs the collector in foreground for 60 s against the real process table and reports (a) daemon CPU% and RSS (from `psutil.Process(os.getpid())` self-measurement and from a *separate* observer process), (b) per-cycle duration percentiles, (c) DB growth per hour extrapolated, (d) wrapper overhead: median added latency across 200 `/bin/true` runs vs a control loop. Acceptance thresholds = the budget in §J.0.

**I.13 Report lint (from §G.4).** Unit tests assert every generated report contains the required honesty labels (estimate, upper bound, heuristic, candidate-not-proven) whenever the corresponding data is present.

**I.14 Limiter semantics preserved.** Run the real fake-limiter with and without the wrapper; assert identical queuing behavior, same number of concurrent slots used, same exit codes.

---

## J.0 Initial Overhead Budget (target, not a guarantee)

| Item | Target | Validation |
|---|---|---|
| Collector CPU | < 1.5% of one core average (≈ < 0.15 cores) | `doctor --overhead` (§I.12), and `collection_coverage.self_cpu_percent` monitored all week |
| Collector RSS | < 200 MB (expect ~80–120 MB) | same |
| Per-cycle cost | < 50 ms p99 process walk | `collection_coverage.cycle_ms` |
| Wrapper added latency | < 10 ms median per job | §I.3 timing test |
| DB growth | < 100 MB/day at default intervals (5 s host/proc, 15 s docker) | measured in Phase 1 soak, not promised |
| Docker probe | no VM wake-ups attributable to agentprof beyond the configured interval | manual observation during pilot |

These are **targets for Phase 1 acceptance**, not guarantees: they get re-measured on Mark's actual machine (process count, Docker state) and the sampling intervals are the tunables if exceeded.

---

## J. Phased Implementation Backlog

**Phase 1 — discovery + host/process collector + job lifecycle (target: 2–3 days of Claude Code work)**
1. Package skeleton, config, clock, redact (with tests §I.10).
2. `doctor` (read-only inventory; §F.1) — run it and answer §0 question 1 with evidence.
3. Host sampler + process sampler + selfmon → SQLite (store, migrations, ingest).
4. `run` wrapper with full behavioral contract (§F.3) + tests §I.1–I.5.
5. LaunchAgent service + `start/stop/status`.
6. `doctor --overhead` (§I.12) → tune intervals to budget §J.0.
7. 24-hour local soak; verify crash recovery (§I.6), retention (§I.11).

**Phase 2 — Docker attribution + reports + reliability hardening**
1. Docker collector (socket + CLI fallback, backoff) + `container_sample` + Docker-VM host-process flagging; never-sum invariant test.
2. Daily + weekly reports, analysis (correlate, pressure, offload), report-lint tests (§I.13).
3. `export --redacted`, `prune`, `note`.
4. Failure-injection suite complete (§I.6–I.9, I.14) run green.
5. Mark reviews a real daily report; adjust categories/classifier weights.

**Phase 3 — one-week pilot and measured refinement**
1. Wrap the pytest limiter (and optionally dotnet builds) for one representative week.
2. Run the §G.7 experiment cells (manually, by Mark) in low-traffic windows.
3. Weekly report → offload candidates ranked → second-host decision evidence.
4. Interval/retention tuning from the week's `collection_coverage` data.

**Future only (out of scope now):** a targeted remote-execution experiment for the top 1–2 candidate categories, reusing `job_id`/event contracts with a `host_id` per machine. Not started before the pilot report exists.

---

## K. Ready-to-Paste Claude Code Implementation Prompt

> Build the `agentprof` tool from the spec in this document (keep it open beside you; it is the source of truth). Summary of what to do:
>
> 1. Create a Python 3.11+ package `agentprof` (layout §C) with one runtime dependency, `psutil>=7.2`. No network calls, no root, no dashboards.
> 2. Read §B carefully: on macOS, per-process disk I/O and PSI do not exist — absent, never zero; `virtual_memory().available` is an estimate; `busy_time` is unsupported; USS via `Process.memory_footprint()` is opt-in-frequency because it's costly.
> 3. Implement the SQLite schema and migrations exactly as §D.2 (single writer: the daemon; WAL; job wrappers write per-job JSONL spool files that the daemon ingests).
> 4. Implement the CLI (§E.1): doctor, start, stop, status, run, note, report, export, prune, uninstall. Config in TOML with the defaults in §E.2.
> 5. `agentprof run --` must be behaviorally invisible (§F.3): passthrough argv/cwd/env/stdio/TTY, forward SIGINT/SIGTERM/SIGHUP, preserve exit codes (128+N for signals), telemetry failures swallowed, never touch limiter semantics.
> 6. Implement the LaunchAgent service per §E.3 (KeepAlive, 30 s throttle, self-disable after 5 crashes in 10 min).
> 7. Write the acceptance and failure-injection tests in §I and make them pass without root, network, or Docker running. Include the `doctor --overhead` self-measurement validating §J.0.
> 8. Implement daily/weekly Markdown reports with the analysis rules in §G, including every honesty label (§G.4) enforced by report-lint tests, and the §G.7 experiment-plan template.
> 9. Do NOT build: scheduler, remote executor, agent orchestrator, caches, auto-scaling of the pytest limit, process killing, or any resource-limit changes.
> 10. Deliverables: the package with passing tests, a short README covering install and the 5-minute quickstart (`doctor` → `start` → wrap one command → `report`), and a filled-in `docs/SPEC.md`. When you need facts about Mark's machine (the pytest limiter, Docker runtime, etc.), run `agentprof doctor` — do not guess, and list anything it cannot determine as an open question for Mark.
>
> Start with Phase 1 in §J. Stop and report after the 24-hour soak test passes.

---

## L. Unresolved Facts Requiring Local Inspection

These cannot be determined from documentation; `agentprof doctor` is designed to answer most of them, and the rest need Mark.

1. **The limiter's semantics** — where the "six" lives and whether it counts invocations or xdist workers (§0.1). Highest priority; the whole queue-time analysis depends on it.
2. **Whether pytest-xdist is in play and with what `-n`** — if each of six invocations also spawns N workers, the real parallelism is 6×N and the machine's instability at higher limits may be worker-count-driven, not invocation-count-driven.
3. **Docker runtime and VMM** — Docker Desktop vs OrbStack vs Colima; VM memory allocation; whether Resource Saver is on; which dependency services are compose-managed vs long-running.
4. **Which processes are the resident baseline** — Docker VM size, database containers, editor/IDE, build servers (MSBuild node reuse), leftover venvs. Unattributed usage on day 1 sets the attribution coverage baseline.
5. **.NET workload shape** — SDK versions, whether builds/tests are CPU- or IO-bound, MSBuild node-reuse settings (`/nodeReuse`), artifact paths (Docker.raw and build outputs on which volume).
6. **Disk layout** — internal APFS only, or external volumes for worktrees/builds; relevant for disk-contention analysis.
7. **How agents actually invoke commands** — direct `pytest`, via Make/just, via the limiter; whether `CLAUDE_CODE_SESSION_ID` reaches the wrapped processes in Mark's setup (it should, per Claude Code docs, but verify in doctor output).
8. **Claude Code settings/hooks already in place** — existing hooks (if any) that also wrap commands, to avoid double-wrapping or interference.
9. **Whether "unstable or overwhelmed" at >6 has ever produced a concrete symptom** (swap thrash, Docker VM OOM, pytest timeouts, UI freezes) — only Mark knows; it calibrates the §G.7 decision table.
10. **Mark's preference on opt-in levels** — `argv_level` and `store_cmdline` defaults were chosen conservatively; he may prefer `normalized` after reviewing what it stores.

---

## M. Implementation Status and Deviations (2026-10-31)

Implemented: Phases 1 and 2 (§J) as code with tests. Not yet done: the 24-hour soak (§J
Phase 1.7) and the one-week pilot (Phase 3) — both require running the collector on the
real machine over time and are the user's call to start.

### M.1 Answers to §0 / §L from `agentprof doctor` on the target machine

| Question | Finding |
|---|---|
| §0.1 Where is the limit and what does it count? | Claude Code `PreToolUse` hook `~/.claude/hooks/pytest-guard.sh`. It **rejects** (exit 2) rather than queues. Limit is `MAX_CONCURRENT_RUNS=8` pytest *invocations* (parent processes via `pgrep`), plus `MAX_WORKERS=2` xdist workers per run (`PYTEST_XDIST_AUTO_NUM_WORKERS`). The "six" in this spec is out of date. |
| §0.2 Docker runtime | Docker Desktop (context `desktop-linux`), engine 29.8.2, VM 10 CPUs / 5.8 GiB (`MemoryMiB=6144`), Resource Saver `AutoPauseTimeoutSeconds=1800`. The VM host process is `com.apple.Virtualization.VirtualMachine`. |
| §0.3 Privileged collection | Not implemented (unprivileged only), per default. |
| §L.7 `CLAUDE_CODE_SESSION_ID` reaches wrapped commands | Yes (verified: wrapped jobs carry a session hash). |
| §L.8 Existing hooks that wrap commands | The pytest guard above. Wrapping pytest with the current hook **bypasses** it and can **double count**; see README for the verified two-line hook patch. |

### M.2 Deviations from the specification

1. **Wrapper exit on signal** — the wrapper re-raises the child's terminating signal on itself
   (shells see `128+N`; Python callers see `-N`), which is indistinguishable from running the
   command directly. Falls back to `exit(128+N)`.
2. **Process groups** — only the child gets a fresh pgid; the wrapper stays in the caller's
   group so group-directed signals reach it and are forwarded. With a foreground TTY the child's
   group is made the terminal foreground (Ctrl-C/Ctrl-Z reach it directly; stop/continue is
   propagated). If the wrapper is SIGKILLed, the child keeps running (as §F.3.4 anticipates).
3. **Swap activity source** — on macOS `psutil.swap_memory().sin/.sout` are page-ins/page-outs,
   not swap. Swap activity comes from `vm_stat` `Swapins`/`Swapouts`; page-ins/outs are stored
   separately.
4. **USS** — macOS denies `task_for_pid` for nearly all processes, so USS is almost always
   absent. Added `phys_footprint` (Activity Monitor "Memory", via `proc_pid_rusage`) as
   migration 003. Denied identities are not retried.
5. **Extra migrations** — 002 (`ingest_state` offsets, `job_event` dedupe index, indexes),
   003 (`process_sample.phys_footprint_u64`), 004 (`collection_coverage.proc_ms`, `docker_ms`),
   005 (`gate_event` for limiter rejections, see M.4).
   Migration 001 is the §D.2 schema verbatim.
6. **Fast process walk** — psutil's private macOS C extension is used for the per-cycle walk
   (~13 ms vs ~40 ms for ~950 processes), validated against the public API at start-up with
   automatic fallback to `process_iter`. Truncated 16-char kernel names are extended exactly as
   psutil's public `name()` does.
7. **Storage cadence** — idle-but-large processes are stored every `idle_every_n` (12) process
   cycles; active, job-attributed and newly seen processes every cycle. Processes below both
   interest thresholds are counted, not stored.
8. **Crash-loop self-disable** — LaunchAgent uses `KeepAlive = {SuccessfulExit = false}` (instead
   of `true`) so a clean self-disable exit is not restarted.
9. **Queue time** — nested `agentprof run` inside a limiter records `granted` (in addition to
   `agentprof note --event granted`).
10. **`argv_level = "none"`** — category is `other` unless `--category` is passed.
11. **Docker backoff** — doubles from the 15 s base: 30, 60, 120, 240, then 300 s cap.
12. **Modules beyond §C** — `collector.py` (daemon loop), `notes.py`, `export.py`,
    `overhead.py`, `paths.py`, `gates.py`, `jobs/outcome.py`, `sampler/footprint.py`.

### M.3 Budget (§J.0) as measured

| Item | Measured | Target |
|---|---|---|
| Collector CPU | 0.37–0.45 % of one core | < 1.5 % — pass |
| Collector RSS | 37–44 MB | < 200 MB — pass |
| Process walk p99 | 18–22 ms | < 50 ms — pass |
| DB growth | ≈ 120–135 MB/day steady state | < 100 MB/day — **over**; tunable via `proc_interval_s`, `min_cpu_percent` |
| Wrapper latency (median) | ≈ 27 ms | < 10 ms — **over**; CPython start-up alone is 16–23 ms |

### M.4 Decisions taken (2026-10-31)

1. **Hook patch applied** to `~/.claude/hooks/pytest-guard.sh` (backup alongside): wrapped pytest
   is guarded, the wrapper is not double-counted, and every block is reported via `agentprof gate`.
2. **Event contract extended** with `rejected` (migration 005, table `gate_event`). A rejection is
   not a job; analysis attributes concurrency rejections to the next job from the same session
   and category within 15 min, adds the gap to that job's queue wait, and reports rejections,
   back-off p50/p90 and abandoned attempts (daily report §3b, hourly rejection column).
3. **The limit is 8 × 2**, held in `[limiter]` config and used in all report and
   experiment-plan text instead of "six".
4. **24-hour soak started** with `agentprof start` (LaunchAgent, editable `uv tool` install).

### M.5 Freeze symptom (answer to §L.9, 2026-10-31) and the resulting changes

Mark: exceeding the limit leads to the machine freezing completely — nothing opens, screenshots
fail, a forced restart is required. This is the memory/swap-exhaustion signature in the §G.7
decision table. Changes made so the pilot captures it:

1. **Deviation from §B.1:** macOS *does* expose its memory-pressure level unprivileged
   (`kern.memorystatus_vm_pressure_level`, read via `sysctlbyname`). Recorded per cycle as
   `host_sample.os_pressure_level` (migration 006) and reported beside the heuristic index.
2. `host_sample.pytest_runs` / `pytest_workers`: counted by the collector with the hook's rule,
   independent of wrapping.
3. **Deviation from §D.1:** `synchronous=FULL` instead of `NORMAL`. A forced restart behaves like
   power loss; NORMAL can lose the last commits, which are the freeze run-up.
4. Reports: hourly macOS pressure level and pytest runs/workers columns, time at
   warning/critical, and a "Before each restart" section (final 15 minutes per boot change,
   collector stalls, largest process groups, collector silence before boot).
5. `doctor` lists Jetsam / hang / panic diagnostic reports (reason counts and largest process).

### M.6 Open items for Mark

1. Review the first real daily report after the soak; after the next freeze, read its
   "Before each restart" section.
2. Done (2026-10-31, approved by Mark): `pytest-guard.sh` refuses new pytest runs while the
   macOS pressure level is warning or critical (fails open; `ALLOW_HEAVY_PYTEST=1` bypasses).
   Recorded as `memory_pressure` rejections, which count toward rejection back-off like
   `concurrency`. Watch in the pilot how often this fires and whether freezes stop.

### M.7 Runaway processes and durable incidents (2026-11-03)

The 48-hour pilot showed that most warning stretches coincided with **one process group**, not
with the pytest run count the limiter controls:

* **spikes** — a Python process (one confirmed by a crash report as using DuckDB, whose default
  memory limit is 80 % of RAM) reaching 58–68 GB in one to three minutes, ten times in 48 h; also
  a `grep` at 26.6 GB;
* **leaks** — a `pytest tests/unit` run with two xdist workers that grew to ~32 GB over 80
  minutes and held macOS at warning (18.7 GB swapped out, 32 refusals) until it was stopped.

The leaking workers had ~60 MB resident but ~13 GB of `phys_footprint` (compressed/swapped),
so the RSS threshold hid them. Changes (migration 007):

1. **Footprint for every own process** each cycle (~1.4 ms for ~600 processes); a process is
   stored if its footprint (not only RSS) exceeds `min_rss_mb`.
2. **Runaway tracker** (`sampler/runaway.py`): groups a root process with same-family
   descendants (pytest + workers = one group), sums footprints, and flags a group that reaches
   `spike_gb` (16) — *spike* if it got there from half that size within `spike_window_min` (10)
   or at ≥ `spike_rate_gb_per_min` (1.5) on average, else *leak* — or that reaches `fast_gb`
   (8) at ≥ `fast_rate_gb_per_min` (0.75) on average (*spike*: big, fast, short-lived) — or that is tracked
   `leak_age_min` (20) while ≥ `leak_min_gb` (4) and grown ≥ `leak_growth_gb` (2). Records pid,
   size history, process count, pytest or not, and the project folder of the owning Claude
   session (last two path components; full path hashed). Observes only.
3. **Durable tables** `runaway` and `pressure_incident`, exempt from retention and the size cap.
   Incidents (stretches at ≥ warning, joined if < 120 s apart) record duration, peak level, min
   available memory, max compressor, swap in/out, pytest runs/workers, refusals, the largest
   groups at the worst moment, overlapping runaways and a *pattern* label (runaway-spike,
   runaway-leak, test-load, many-processes — what was present, not an attribution). The
   collector stores closed incidents every 60 cycles.
4. **Backfill**: on first start after the upgrade the collector replays stored history once
   (`meta.incidents_backfilled`). Backfilled runaways see only processes that were stored at the
   time, so sizes are lower bounds and `is_pytest` is unknown.
5. Report section **6c** and `agentprof incidents [--since | --days N] [--json]`.
6. **pytest watchdog** (`contrib/pytest-watchdog/`, installed into `~/.claude/hooks/` with
   Mark's approval): started by the guard for each allowed pytest command; stops a session's
   run whose process tree exceeds 8 GB of footprint (12 GB until 2026-11-09) and tells the
   agent via a PostToolUse note. Since 2026-11-09 the guard also refuses a new run while all
   pytest runs on the machine hold 16 GB or more together (`--machine-total`). Command rewriting (`updatedInput`) was rejected because RTK's hook already rewrites
   pytest commands and two rewrites of one command are not guaranteed to compose.

### M.8 System daemons and CPU-saturation incidents (2026-11-03)

Mark reported `fseventsd` (root) reaching ~19 GB and disrupting the machine; agentprof showed
nothing. Two blind spots, both fixed (migration 008):

1. **Other users' processes were never measured.** macOS denies `proc_pid_rusage` for them, so
   only the collector user's processes had detail. `sampler/sysprocs.py` now runs setuid
   `/bin/ps` every `system_interval_s` (15 s, ~40 ms CPU) for every process's resident size, and
   setuid `/usr/bin/top` (~1.7 s CPU) in the background for their `phys_footprint` only when
   one exceeds `system_escalate_gb` (1 GB), at most every 2 minutes. Rows are stored with
   `pgid = -1` and fed to runaway detection, so a ballooning daemon is flagged by name.
2. **Incidents required macOS pressure ≥ warning.** During the episode macOS reported "normal"
   while host CPU averaged 96 % for minutes. Incidents now also start when CPU averages
   ≥ `incident_cpu_percent` (90) over `incident_cpu_window_s` (180 s) and record `trigger`
   (pressure | cpu | pressure+cpu), `warning_s` and `max_cpu_avg`. Over the 52-hour pilot this
   adds 9 incidents (26 total) and records the 07:24 UTC episode (4.3 min at 96 %). Stored
   incidents are rebuilt once from samples on upgrade.

### M.9 Daemon warning lines and notifications (2026-11-18)

`fseventsd` grew from 1.4 GB to 7.5 GB over 21 hours until no app could be opened and the Mac
was restarted; host memory still looked healthy (≈ 35 GB available), and runaway detection had
recorded the growth as a leak without surfacing it. `sampler/daemonwatch.py` adds fixed
per-name warning lines (`[watch]`, default `fseventsd = 3.0` GB):

1. After each **successful** system-process sample the watcher compares each watched daemon
   (per pid + start time) with its line and returns `warn`, `worse` (every further
   `renotify_step_gb`) or `clear` (below `clear_ratio` of the line, or no longer above the
   storage floor). A failed `ps` is skipped, not treated as "daemon gone".
2. The collector logs events as component `watch` with fixed messages (sizes in the detail, so
   the report's collector-anomaly grouping is not split per size), writes a `watch` snapshot to
   the status file (`agentprof status`), and rolls the watcher back if the cycle rolls back.
3. **Deviation from A.4:** after the cycle commits, `warn` and `worse` post a macOS notification
   (`notify.py`, `osascript` with the text as arguments). This is the first user-facing side
   effect. It never signals, kills or limits a process; the `sudo killall` hint is advice.
   `notify = false` turns it off.
4. A watched name whose resident size passes 25 % of its line also triggers the `top`
   footprint read, so a mostly compressed daemon is not hidden below `system_escalate_gb`.
5. State is in memory only: a daemon still over its line warns again after a collector restart.
   Log details carry `ctime_ns` so this can be deduplicated later if it proves noisy.

### M.10 Disk free-space lines and cleanup (2026-12-04)

The data volume reached 98 % full (under 7 GB free): Docker's VM stopped, swap could not grow
and a backup stalled, while memory looked healthy and nothing warned. Freeing about 270 GB took
removing 176 git worktrees by hand plus tool caches. `sampler/diskwatch.py` and `cleanup.py`
add free-space lines (`[disk]`, defaults 100 / 50 / 20 GB):

1. Every `interval_s` (60 s) the collector reads free space (`statvfs`, as `df` reports it) and
   the watcher moves between `ok`, `warn`, `clean` and `urgent`, stepping back only once free
   space is `clear_margin_gb` above a line. Events are logged as component `disk`; a worse
   level notifies; the status file carries a `disk` snapshot. A failed read is logged on the
   1st, 10th, 100th … failure and never costs the cycle.
2. **Deviation from A.4 (second one, after M.9):** below `clean_gb` the collector starts
   `agentprof cleanup --auto` as a detached child under `/usr/bin/nice -n 10`. That child
   clears tool caches that rebuild themselves, using each tool's own cleanup command where one
   exists (`brew cleanup -s`, `npm cache clean --force`, `dotnet nuget locals all --clear`,
   `uv cache prune`, VS Code's `CachedExtensionVSIXs`, `docker builder prune -af`,
   `docker image prune -af`). Each step is skipped while its tool is busy (checked with `ps`
   right before the step) and has a timeout. Never touched: Docker volumes, npm's `_npx`.
   `auto_clean = false` keeps warnings and turns all deletion off.
3. Worktrees under `worktree_roots` are never removed automatically. Below `urgent_gb` the run
   only counts candidates and says so in its banner; `agentprof cleanup --worktrees` lists them,
   asks, re-checks each one immediately before `git worktree remove` (no `--force`). A
   candidate must be clean (including untracked files), hold no ignored files except
   rebuildable ones, have every commit on a remote, show no activity (commit, checkout, index)
   for `worktree_min_age_days`, be unlocked, not be any process's cwd or a Claude Code
   session's folder (`session_dirs`), and not be on the keep list. A check that cannot be made
   keeps the worktree.
4. The collector stays the single DB writer and never imports `cleanup.py` (an invariant test
   pins this; it uses `cleanup_ipc.py`). Runs report through `cleanup-inbox/<run id>.json`,
   never overlap (`cleanup.lock`), and are at least `cooldown_h` apart (`cleanup-state.json`,
   plus an in-memory floor when the state file cannot be written) unless the level got worse.
   "Starting" is logged inside the cycle transaction; the launch happens after commit. A run
   that ends without a summary is logged once. The child posts its own banner (it has no DB).
5. "Freed" is the change in volume free space while a step ran: approximate, since other
   processes write meanwhile and APFS snapshots can hold deleted blocks until thinned.

### M.11 Sampling through a swap storm (2026-12-06)

On 2026-12-05 a leak filled 68 GB of swap and ended in a WindowServer watchdog panic. The
collector's last cycle took 237 s (202 s in the process walk, every call page-faulting) and the
next never finished, so the final 18 minutes had no samples; ~55 GB also went unattributed.

1. A process walk has a time budget, `collect.proc_budget_s` (10 s; 0 = none), checked between
   processes. A walk cut short keeps its cached per-process state, and the next walk resumes at
   the pid where it stopped, so a sustained stall does not starve the same (newest) pids.
2. `collection_coverage.procs_truncated` records each cut: `walk` (the process list is partial)
   or `rows` (all processes seen, not all interesting ones stored). On a `walk` cut the host
   sample's `pytest_runs`/`pytest_workers` are NULL (absent, not an undercount) and runaway
   tracking skips the cycle, since unreached members would make groups look ended or split.
   The collector log notes the 1st, 10th, 100th and 1000th cut. §J.0's per-cycle target does
   not apply to cut cycles.
3. `top` (root daemons' footprint) is also started when macOS reports memory pressure warning
   or worse, not only when a daemon's RSS passes `system_escalate_gb`: a daemon whose memory
   is compressed or swapped out has a small RSS. Still at most every 2 minutes; a `top` that
   does not finish in time is killed.
4. The budget cannot interrupt one call that blocks (a page fault inside psutil, the initial
   pid list). So a cycle is now:
   - **transaction 1**: gap lines, the host sample, and a coverage row holding the gaps;
   - spool ingest, each file in its own transaction;
   - the process walk and the root-process `ps` read, with **no transaction open**, so a slow
     walk never holds the write lock;
   - **transaction 2**: process rows, runaways, Docker poll when due, disk watch, the host
     row's `pytest_runs`/`pytest_workers` (UPDATE) and the rest of the coverage row (UPDATE).

   A walk that blocks or fails can no longer cost the host sample or the gap record. Meanings:
   `collection_coverage.cycle_ms` NULL = that cycle's second half did not finish;
   `host_sample.pytest_runs`/`pytest_workers` NULL = not measured (walk cut short, failed or
   still running; a reader can see NULL on the newest row for the length of a walk). An
   incident whose window has no pytest count at all gets the pattern `unknown-load`, not
   `many-processes`. If the host sample fails, sampling stops for that cycle ("host sample
   failed") but ingest, incidents and pruning still run. Cost: one extra commit per cycle
   (~70 MB/day of WAL, small next to the ~12 GB/day already written). Still not covered: the
   host sample itself blocking (a few sysctl reads).

### M.12 Pile-ups: many copies of one program (2026-12-07)

On 2026-12-05 (10:20-11:10 UTC, then the panic at 11:37) and again on 2026-12-07 (01:30-02:39 UTC)
Azure CLI processes stopped finishing: about five new ones started every minute and none ended,
until ~300 were alive (~376 MB each, swap at 68 GB). Each copy was small, so runaway detection
(one process tree growing) never fired; process rows said only `Python` (`az` runs on Homebrew's
Python 3.13), and finding the program took an hour.

1. On every walk the collector counts the user's own processes by name (`sampler/pileup.py`).
   A name's **baseline** is the lowest of its per-minute peak counts over the last
   `pileup.window_min` minutes (30), so a steady crowd (one MCP helper per session) is its own
   baseline and a dip of a few seconds does not pin it low. A name first seen after the
   collector's first walk had 0 before it; a crowd already there at start is its own baseline,
   and no warning is raised in the first `window_min / 3` minutes after a start.
2. A **pile-up** needs: at least `growth` (30) more copies than the baseline; at least `growth`
   copies older than `min_age_s` (180 s: stuck copies are ones that do not end, so build and test
   fan-outs never count); the extra copies averaging at least `min_copy_mb` (100 MB) and
   together at least `min_total_gb` (2 GB) of footprint (else RSS). It logs `warn` "process
   pile-up" (component `pileup`), posts a notification (`pileup.notify`) and appears as a
   `pile-up:` line in `agentprof status`. Detail: name, count, baseline, total bytes, since, the
   top three **command labels** with counts, and the top three parent names.
3. When it fires the baseline is **frozen**: a pile that stops growing never becomes the new
   normal. `warn` "process pile-up still growing" follows each time the count reaches
   `renotify_factor` (1.5) times the last alerted count; `info` "process pile-up cleared" once it
   has stayed within `growth / 2` of the frozen baseline for 6 complete walks. The same name
   does not warn again for `window_min` unless it passes its previous peak.
4. A walk cut short (`procs_truncated = walk`) undercounts: it can raise `warn`/`worse`, but never
   updates a baseline or clears.
5. **Command labels** keep command words, never values: the program name; for interpreters the
   `-m module` (Python) or the script's file name, both validated, and `-c`/`-e` code dropped
   (also inside flag clusters such as `-lc`); subcommand words only for programs that have them
   (az, git, gh, docker, kubectl, npm, uv, cargo, brew, dotnet, make, terraform, ...), lowercase,
   at most four, stopping at the first option, path, value or token shape (`redact.py`). Labels
   come from the argv of at most 50 copies read in 200 ms (their pages may be swapped out); a
   label shared by fewer than 3 copies or 10% of those read is folded into the name. With
   `privacy.argv_level = "none"` the label is the name only. Argv itself is never stored, and
   `agentprof export` drops the labels (keeps the counts).
6. `observe` changes state before its events are stored; the collector calls `commit()` after
   transaction 2 commits and `rollback()` if it did not (or if the watch itself failed), so a
   lost warning is raised again.
7. Replaying 2026-12-07's rows: the first warning would have fired at 01:46 UTC (46 copies,
   ~18 GB), 53 minutes before macOS's memory killer ended them, followed by "still growing" at
   70, 109, 164 and 246 copies and no flapping.
