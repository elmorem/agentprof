# agentprof

Read-only local profiling toolkit for one Apple-Silicon Mac running many concurrent Claude
Code sessions. It samples host, process and Docker metrics, records the lifecycle of wrapped
jobs (pytest runs, builds), and writes Markdown reports that support — or fail to support —
a second-host decision.

**It observes; it never acts.** No scheduler, no remote execution, no process killing, no
resource-limit changes, no root, no network. The full specification is in
[`docs/SPEC.md`](docs/SPEC.md); implementation notes and deviations are at its end (§M).

## Install

Python 3.11+ and one runtime dependency (`psutil`).

```bash
uv tool install /Users/markelmore/_code/agentprof     # puts `agentprof` on PATH (~/.local/bin)
# or, for development:
cd /Users/markelmore/_code/agentprof && make install    # uv sync -> .venv/bin/agentprof
```

Data lives in `~/Library/Application Support/agentprof/` (`config.toml`, `agentprof.db`,
`spool/`, `reports/`, `logs/`). Override with `AGENTPROF_HOME`.

## 5-minute quickstart

```bash
agentprof doctor                 # 1. read-only inventory; answers "where is the limiter?"
agentprof start                  # 2. install + start the LaunchAgent collector
agentprof run -- make build      # 3. wrap one command (see the pytest caveat below first)
agentprof status                 #    collector state, last sample age, db size, spool backlog
agentprof report                 # 4. daily Markdown report (stdout + reports/)
agentprof report --weekly        #    adds turnaround decomposition, offload ranking, experiment plan
```

`agentprof start --foreground` runs the collector in the terminal instead of launchd.
`agentprof stop` stops it (wrapped jobs keep spooling and are ingested on the next start).
`agentprof uninstall [--purge]` removes the LaunchAgent (data kept unless `--purge`).

## Integrating with `~/.claude/hooks/pytest-guard.sh` — read before wrapping pytest

`agentprof doctor` found that the pytest limiter on this machine is a Claude Code
`PreToolUse` hook, `~/.claude/hooks/pytest-guard.sh`. Facts relevant to agentprof:

* It **rejects** (exit 2, "wait 60-120 seconds and retry") rather than queueing. The cost of
  the limit therefore shows up as rejected attempts plus agent back-off, which happen before
  any command exists. `limiter_wait_s` will be ≈ 0 for these jobs; see "Open questions".
* The limit is `MAX_CONCURRENT_RUNS=8` pytest **invocations** (parent processes, not xdist
  workers), plus `MAX_WORKERS=2` xdist workers per run — up to ~16 workers machine-wide.

Two interactions were verified against the hook's own patterns. **Neither is safe to ignore**:

1. **Bypass.** The hook's `run_re` does not recognise `agentprof run --` as a prefix, so
   `agentprof run -- pytest …` is *not guarded*. This violates the "never bypass the limiter"
   invariant (spec §F.3.7).
2. **Double counting.** The hook's `pgrep` pattern matches the wrapper process itself when the
   wrapped command contains `-m pytest` or `…/bin/pytest`, halving the effective limit.
   (Bare `agentprof run -- pytest …` is not double counted.)

Suggested two-line patch to the hook (not applied — it is outside this repo and affects every
session; apply only if you want pytest wrapped):

```bash
# in run_re, add agentprof to the transparent prefixes:
#   ((rtk|env|time|nice|uv[[:space:]]+run|poetry[[:space:]]+run)[[:space:]]+)*
# becomes
#   ((rtk|env|time|nice|uv[[:space:]]+run|poetry[[:space:]]+run|agentprof[[:space:]]+run([[:space:]]+-[^[:space:]]+)*[[:space:]]+--)[[:space:]]+)*

# and exclude the wrapper from the concurrency count:
running=$(pgrep -fl -- '^[^ ]*[Pp]ython[0-9.]* .*(bin/pytest|-m pytest)( |$)' | grep -v 'agentprof run' | wc -l | tr -d ' ')
```

Until then, wrap non-pytest entry points (`dotnet build`, `make`, `docker compose`) freely —
the guard only inspects pytest.

## Measuring queue time

The wrapper records `requested` when invoked and `started` when the child execs. Queue time
is `granted − requested` when a `granted` event exists, otherwise `started − requested`:

* **Nested form** — when a limiter *queues*, put the wrapper on both sides of it:
  `agentprof run -- <limiter> agentprof run -- <cmd>`. The inner invocation sees the outer
  job's `AGENTPROF_JOB_ID`, records `granted`, and `exec`s the command in place.
* **One-liner in a limiter script** — `agentprof note --event granted` at the point a slot is
  granted (job id from `$AGENTPROF_JOB_ID`, or matched by process group / session).

## Commands

| Command | Purpose |
|---|---|
| `doctor [--json]` | Read-only inventory: hardware, toolchain, limiter discovery, repos/worktrees, Docker, env-var *names* |
| `doctor --overhead [--seconds 60]` | Measure collector CPU/RSS, process-walk cost, DB growth, wrapper latency vs. the §J.0 budget |
| `start [--foreground]` / `stop` / `status [--json]` | Collector service (user LaunchAgent, no root) |
| `run [--category X] [--repo L] [--new-job] -- <cmd>` | Behaviourally invisible job wrapper |
| `note [job_id] [text…] [--event granted]` | Attach a note / manual `granted` event |
| `report [--daily\|--weekly] [--since ISO] [--out F] [--no-save]` | Markdown report |
| `export [--out F.zip] [--no-db]` | Always-redacted zip: reports, CSV aggregates, config, scrubbed DB copy, manifest |
| `prune [--now]` | Retention + size cap (delegated to the collector while it holds the writer lock) |
| `config [--init]` | Show effective config / write a default `config.toml` |

## Configuration

`agentprof config --init` writes a commented `config.toml`. Key knobs:

```toml
[collect]
host_interval_s = 5      # sampling cadence (the main overhead / DB-growth tunable)
proc_interval_s = 5
idle_every_n = 12        # idle-but-large processes stored once a minute
docker_interval_s = 15   # backs off to 5 min while Docker is unavailable

[collect.interesting]
min_cpu_percent = 1.0    # processes below both thresholds are counted, not stored
min_rss_mb = 200

[privacy]
argv_level = "category"  # "normalized" stores a redacted command line; raw argv never stored
store_cmdline = false
```

Environment overrides: `AGENTPROF_HOME`, `AGENTPROF_CONFIG`, `AGENTPROF_INTERVAL_HOST`,
`AGENTPROF_INTERVAL_PROC`, `AGENTPROF_INTERVAL_DOCKER`, `AGENTPROF_DEBUG=1` (print swallowed
telemetry errors to stderr).

## Measured on this machine (2026-10-31, `agentprof doctor --overhead`)

Mac17,8 (M5 Pro, 18 cores, 64 GiB), ~950 processes, Docker Desktop with 8 containers.

| Item | Measured | §J.0 target | |
|---|---|---|---|
| Collector CPU | 0.37–0.45 % of one core | < 1.5 % | pass |
| Collector RSS | 37–44 MB | < 200 MB | pass |
| Process walk p99 | 18–22 ms | < 50 ms | pass |
| Whole cycle p99 (incl. Docker poll) | 54–61 ms | — | informational |
| DB growth (steady state) | ≈ 120–135 MB/day | < 100 MB/day | **over** |
| Wrapper added latency (median) | ≈ 27 ms | < 10 ms | **over** |

* DB growth is dominated by processes above `min_cpu_percent` each cycle (many concurrent
  Claude Code sessions). With 14-day sample retention this stays under the 2 GB cap; to
  reduce it, raise `proc_interval_s` to 10 or `min_cpu_percent` to 2.0.
* Wrapper latency is CPython interpreter start-up (`python -c pass` alone is ~16–23 ms
  here). Meeting 10 ms would need a native launcher; not attempted in Phase 1.

## Development

```bash
make install   # uv sync (Python 3.12 venv in .venv)
make format    # ruff format + ruff check --fix
make lint
make test      # pytest -n auto (no root, no network, no Docker required)
```

Tests cover the spec's acceptance and failure-injection list (§I.1–I.14); the
`tests/failure_injection/` suite covers collector death, DB corruption, read-only spool,
sleep/wake and clock jumps, Docker outages, unsupported metrics and limiter semantics.
Report golden files live in `tests/golden/` (`UPDATE_GOLDEN=1 pytest tests/test_report.py`).

## Open questions

1. **Queue cost under a rejecting limiter.** Rejected attempts and agent back-off are invisible
   to a command wrapper. Measuring them needs the hook to emit an event (e.g. a `rejected`
   event keyed by the hashed session id). Proposed, not built — it extends the event contract.
2. **"Six" vs. eight.** The spec assumes a limit of six; the hook enforces eight invocations ×
   two workers. Confirm which number the pilot should reason about.
3. **Symptoms above the limit.** Has exceeding the limit produced a concrete symptom (swap
   thrash, Docker VM OOM, timeouts, UI freezes)? This calibrates the §G.7 decision table.
