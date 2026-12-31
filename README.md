# agentprof

Local profiling toolkit for one Apple-Silicon Mac running many concurrent Claude
Code sessions. It samples host, process and Docker metrics, records the lifecycle of wrapped
jobs (pytest runs, builds), and writes Markdown reports that support — or fail to support —
a second-host decision.

**It observes; it acts only in a few narrow, recorded ways.** No scheduler, no remote
execution, no killing of anyone's work, no root daemon, no network. When the disk runs low it
clears tool caches that rebuild themselves, and it lists (never removes on its own) old git
worktrees; see `[disk]` below. The steward (`agentprof steward`, below) restarts `fseventsd`
when it holds memory under pressure and puts the docker CLI back on its chosen context; each
action is off, dry-run or on in the settings, with a cooldown, a daily cap and a record. The full specification is in
[`docs/SPEC.md`](docs/SPEC.md); implementation notes and deviations are at its end (§M).

## Install

Python 3.11+ and one runtime dependency (`psutil`).

```bash
uv tool install --python 3.12 --editable /Users/markelmore/_code/agentprof   # `agentprof` on PATH (~/.local/bin)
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

**Hook patch (applied 2026-10-31; original kept as `pytest-guard.sh.bak-2026-10-31`).**
Before the patch, wrapping pytest *bypassed* the guard (its `run_re` did not recognise
`agentprof run --`), and the guard's `pgrep` counted the wrapper itself as a pytest run when the
wrapped command contained `-m pytest` or `…/bin/pytest`. The patch:

1. adds `agentprof run [opts] --` to the transparent command prefixes, so wrapped pytest is guarded;
2. excludes `agentprof run` processes from the concurrency count;
3. reports every block via `agentprof gate --reason concurrency|memory_pressure|workers|coverage` (session id
   and cwd are hashed). Telemetry only: it runs after the decision, ignores all errors, and is
   skipped if `agentprof` is not on PATH.

Verified: identical allow/block decisions to the original hook for unwrapped commands; wrapped
pytest is now blocked under the same rules; blocks still happen with agentprof absent.

**Memory-pressure rule (applied 2026-10-31; previous version kept as
`pytest-guard.sh.bak-2026-10-31-pre-pressure`).** The guard also refuses new pytest runs while
macOS reports memory pressure `warning` (2) or `critical` (4), because starting more test
processes then is what tips this machine into a freeze. It fails open if the level cannot be
read, and `ALLOW_HEAVY_PYTEST=1` still bypasses every check. Refusals are recorded as
`agentprof gate --reason memory_pressure` (in `gate_event`, `running` = the macOS level and
`limit_value` = 2, the blocking threshold).

**Runaway watchdog (applied 2026-11-03; previous guard kept as
`pytest-guard.sh.bak-2026-11-03-pre-watchdog`, settings as `settings.json.bak-2026-11-03-pre-watchdog`).**
The guard can only judge a run when it starts; the pilot showed runs that start fine and then
leak (a `pytest tests/unit` grew to ~32 GB over 80 minutes). When the guard allows a pytest
command it now also starts `~/.claude/hooks/pytest-watchdog.py` for that Claude Code session
(source and tests: [`contrib/pytest-watchdog/`](contrib/pytest-watchdog/)). The watchdog:

* follows only that session's pytest runs (Python processes under the session's `claude`
  process) and sums each run's whole process tree by `phys_footprint` every 2 s;
* warns at 4 GB and **stops the run at 8 GB** (SIGTERM, then SIGKILL after 5 s; 8 / 12 GB until
  2026-11-09) - only that
  run's processes, never the shell or anything else (`PYTEST_WATCHDOG_MAX_GB` /
  `PYTEST_WATCHDOG_WARN_GB` override; `ALLOW_HEAVY_PYTEST=1` skips the guard and the watchdog);
* leaves a note that `pytest-watchdog-notify.sh` (a PostToolUse hook) shows the agent, so it
  learns why its tests died and to look for the leak instead of rerunning;
* records each stop as `agentprof gate --reason other --source pytest-watchdog`;
* is detached from the guard's decision, ~8 MB and near-zero CPU, one per session (flock), and
  exits 90 s after the session's last run. It does not rewrite commands, so it cannot conflict
  with RTK's command-rewriting hook.

**Combined test-memory cap (applied 2026-11-09; previous guard kept as
`pytest-guard.sh.bak-2026-11-09-pre-total-cap`).** Runs that each stay under the per-run limit
can still add up: on 2026-11-09 nine concurrent runs (~24 GB across 20 test processes) plus a
growing `VBCSCompiler` held macOS at memory-pressure warning for 16.5 minutes. Before allowing a
pytest command the guard now runs `pytest-watchdog.py --machine-total` (~0.1 s), the combined
`phys_footprint` of every pytest run's process tree on the machine (all sessions), and refuses
the command at 16 GB or more (`PYTEST_TOTAL_MAX_GB` overrides). Refusals are recorded as
`agentprof gate --reason other --source pytest-guard-total`. It fails open if the measurement
fails.

**Growing back-off (2026-12-30; both guards; originals kept as `*.bak-2026-12-30-pre-backoff`).**
Every busy-machine refusal used to say "wait 60-120 seconds"; agents retried every half minute
anyway, and on 2026-12-30 two sessions were refused 23 and 15 times in about ten minutes while
memory pressure was at warning. After recording the refusal with `agentprof gate` (unchanged,
telemetry only) the guards now call `agentprof backoff --reason R --session S` and print its
answer: the wait grows with each refusal of that session in the last 15 minutes (2, 3, 5, 5,
then 10 minutes) and from the second refusal on the line says which refusal this is. Only
refusals that waiting can fix get it (memory pressure, load, concurrency, total memory); `-n`
and `--cov` refusals keep their own text. The count lives in `<home>/backoff/<session
hash>.json` (locked per session; files older than 30 minutes are removed by the daily prune).
If agentprof is missing or has no `backoff` command, the guard still records the refusal and
prints the old "wait 60-120 seconds".

**Refused sessions by name, in `agentprof watch` only.** `watch` names each session in "sessions
refused over and over" (its title and working folder) instead of only its hash, by hashing the
names of Claude Code transcripts written in the last 3 days (`~/.claude/projects/*/<session
id>.jsonl`, the same `sha256[:12]` the guards store) and reading the matching transcript's last
`aiTitle` and `cwd`. This is best-effort: if the transcript format changes it falls back to the
hash. The collector's own finding (logged to the database, shown in banners and `status`, and in
`agentprof export`) keeps the hash only.

Like the guards, the steward (below) acts; everything else in agentprof only observes.

Because the guard rejects instead of queueing, the cost of the limit is measured from these
`rejected` events: each is matched to the next job the same Claude session requests (within
`[limiter] backoff_window_min`, default 15 min) and the gap is that job's *rejection back-off*,
added to its queue wait in reports (§3b of the daily report).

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
| `gate --reason R [--running N --limit M] [--session ID]` | Record a limiter rejection (called by the pytest guard hook) |
| `report [--daily\|--weekly] [--since ISO] [--out F] [--no-save]` | Markdown report |
| `roles [--all] [--json]` / `roles explain <pid>` / `roles explain -- <command>` | The role of every running process (agent, test-run, compile, build, build-server, language-server, install, dev-server, search, container-vm, system), in any language, and how a command line is read; see "Process roles" |
| `watch [--minutes 30] [--json]` | Machine health in a few lines: memory (and how long pressure has been up, even while it lasts), load, swap, disk, watched daemons, incidents, runaways, memcap stops, guard refusals (and sessions refused over and over), Docker, steward actions. Exit 0 all clear, 1 something needs a person, 2 the check itself failed. Lines are settings in `[health]`; the collector runs the cheap checks every minute, announces a new finding once and lists open ones in `status` |
| `incidents [--days N] [--since ISO] [--json]` | Memory-pressure incidents and runaway process groups (kept permanently) |
| `export [--out F.zip] [--no-db]` | Always-redacted zip: reports, CSV aggregates, config, scrubbed DB copy, manifest |
| `prune [--now]` | Retention + size cap (delegated to the collector while it holds the writer lock) |
| `config [--init]` | Show effective config / write a default `config.toml` |
| `settings [FILTER] [--changed] [--json]` | Every setting with its value, default and meaning (`settings disk`, `settings --changed`) |
| `settings get KEY` / `settings set KEY VALUE` / `settings check` | Read one setting, change one in place (dated backup, validated first), or check the file |
| `cleanup [--dry-run] [--json]` | Free disk space: clear tool caches that rebuild themselves (skips any tool that is busy) |
| `cleanup --worktrees [--dry-run] [--yes]` | List old, clean, fully pushed git worktrees under `[disk] worktree_roots`; ask, then remove |

## Configuration

All of agentprof's thresholds, and the limits of the guards around it, are settings in one
file, `config.toml`. Change them with `agentprof settings set` or by editing the file:

```sh
agentprof settings --changed                      # what differs from the defaults
agentprof settings set guards.build_max_dotnet 2  # one value; keeps comments, backs up the file
agentprof settings check                          # unknown names, invalid values, parse errors
```

`set` refuses a value that would not take effect (wrong type, or one that validation would
replace with the default) and leaves the file as it was; the previous file is kept as
`config.toml.settings-bak-<time>` (the newest 20). The running collector notices a changed file
within one cycle: `[guards]` and `[limiter]` apply at once, other sections when the collector
restarts (`agentprof status` lists them). A file that does not parse is refused; the last good
settings stay in force, and `status`, the log and one banner say so.

**Guards outside agentprof.** pytest-guard, build-guard, memcap and grep-guard do not read TOML.
agentprof writes their limits to `guards.env` next to `config.toml`, as plain `KEY=value` lines
(`PYTEST_MAX_RUNS`, `PYTEST_MAX_WORKERS`, `PYTEST_MAX_LOAD_PER_CPU`, `PYTEST_TOTAL_MAX_GB`,
`BUILD_MAX_DOTNET`, `BUILD_MAX_NODE`, `BUILD_MAX_LOAD_PER_CPU`, `MEMCAP_CAP_GB`,
`MEMCAP_PRESSURE_CAP_GB`, `MEMCAP_MIN_KILL_GB`, `GREP_GUARD_MAX_MB`), whenever the settings
change and at collector start. The file starts with `# format: 1`; each guard reads it on every
run, accepts only its own names, and ignores a file in another format. An environment variable
of the same name still wins (so one left in a shell profile hides later changes). While
agentprof is stopped the guards keep the last values written; without the file they use their
built-in defaults, which are the same as agentprof's. At start the collector logs any limit that
differs from those defaults.

A settings file that does not parse never stops the collector: it starts on the defaults and
says so in the log, `status` and a banner, and other commands print the parse error.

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

[limiter]
max_runs = 8             # pytest-guard.sh MAX_CONCURRENT_RUNS (invocations)
max_workers = 2          # pytest-guard.sh MAX_WORKERS (xdist workers per run)
mode = "rejecting"
backoff_window_min = 15

[runaway]
spike_gb = 16.0          # a process group reaching this footprint is a runaway
fast_gb = 8.0            # ... or reaching this one at >= fast_rate_gb_per_min on average
fast_rate_gb_per_min = 0.75
leak_age_min = 20        # ... or one tracked this long while >= leak_min_gb and still growing
leak_min_gb = 4.0

[watch]
daemons = { fseventsd = 3.0 }  # name -> warning size in GB (replaces the whole map)
renotify_step_gb = 2.0   # notify again for every further 2 GB of growth
clear_ratio = 0.8        # the warning clears below 80% of the line
notify = true            # macOS notification; log + `status` line regardless

[pileup]
growth = 30              # warn when a program has this many more processes than its baseline ...
min_age_s = 180          #   ... at least that many older than this (stuck ones never end)
min_copy_mb = 100        #   ... the extra copies averaging this much
min_total_gb = 2.0       #   ... and using at least this much together
window_min = 30          # baseline = lowest per-minute peak over this many minutes
renotify_factor = 1.5    # warn again each time the pile grows by this factor
notify = true

[disk]
warn_gb = 100.0          # free space under this: warning + notification
clean_gb = 50.0          # under this: the collector starts `agentprof cleanup --auto` (caches)
urgent_gb = 20.0         # under this: that run also lists removable worktrees and notifies
clear_margin_gb = 5.0    # a level clears this far above its line
auto_clean = true        # false: warn only
cooldown_h = 6.0         # at most one automatic run per 6 h (a worse level skips the wait)
worktree_roots = []      # e.g. ["~/code/myrepo"]
session_dirs = ["~/.claude/sessions"]  # session files with a "cwd": that folder is in use
worktree_min_age_days = 7.0
```

`[watch]` posts a Notification Center banner (via `osascript`) when a watched root daemon
passes its line. It never signals or restarts anything; the banner's `sudo killall fseventsd`
is advice. Lines below `min_rss_mb` never fire, only other users' (root) processes are watched,
invalid values fall back to the defaults, and a collector restart forgets the state (a daemon
still over its line warns again).

`[disk]` watches free space on the data volume (added after the disk reached 98% full on
2026-12-04 and Docker stopped). It is the one place agentprof deletes anything, and only things
that come back by themselves:

* **Automatic (below `clean_gb`)** — in a separate low-priority process, never in the 5 s
  cycle: `brew cleanup -s`, `npm cache clean --force` (npm's `_npx`, where MCP servers run
  from, is untouched), `dotnet nuget locals all --clear`, `uv cache prune`, VS Code's cached
  extension installers, `docker builder prune -af` and `docker image prune -af` (never
  volumes). Each step is skipped while its tool is busy (a build, install or test running) and
  has a timeout. A banner reports what was freed; `agentprof status` shows the level and the
  collector log records each run (component `disk`).
* **Never automatic: worktrees.** Below `urgent_gb` the run only *lists* worktrees that could
  go and says so in the banner. `agentprof cleanup --worktrees` shows the list and asks; it
  re-checks each one right before removing it with `git worktree remove` (no `--force`).
  A worktree qualifies only if it is clean, every commit is on a remote, it has had no commit
  for `worktree_min_age_days`, no process (or Claude Code session) is working in it, and its
  name is not in `worktree-keep.txt` in the agentprof home (or `.worktree-keep` in the root).
  Ignored files other than rebuildable ones (`node_modules`, `.venv`, `bin`/`obj` …) keep a
  worktree too: `git worktree remove` would delete a `.env` or local database without asking.
  "In use" means a process working directory or a Claude Code session folder; an editor window
  or a Docker bind mount on a worktree is not detected, which is why removal always asks.
  Branches and commits stay in the main repository. With squash merges and pruned remote
  branches, merged worktrees count as "unpushed" and are kept (safe, but fewer candidates).

"Freed" figures are approximate (the change in free space while a step ran); local Time
Machine snapshots can hold deleted space until macOS thins them. `docker image prune -af` also
removes locally built or `docker load`ed images that no container uses; they come back by
rebuilding, not by pulling.

Environment overrides: `AGENTPROF_HOME`, `AGENTPROF_CONFIG`, `AGENTPROF_INTERVAL_HOST`,
`AGENTPROF_INTERVAL_PROC`, `AGENTPROF_INTERVAL_DOCKER`, `AGENTPROF_DEBUG=1` (print swallowed
telemetry errors to stderr).

## Process roles

agentprof is moving from tool names (pytest, dotnet, node) to **roles**: what a process is
doing, in any language ([plan](docs/plans/2026-12-21-process-roles.md)). Phase 1 adds the
classifier and `agentprof roles`; nothing acts on roles yet.

- **Program, not text.** A command line is read as a program and its subcommand, looking through
  wrappers (`env`, `uv run`, `npx`, `bundle exec`) and hosts (`python -m pytest`, `node
  …/jest.js`, `dotnet …/VBCSCompiler.dll`, `java …GradleDaemon`). `grep pytest` is a search;
  `sh -c "…"` is never read by its script text. Wrappers and tools are read with their own
  options (`timeout -s KILL 30 pytest`, `nice -n 10 cargo test`, `pnpm -C dir test`,
  `xcodebuild -scheme X test`), so an option's value is never mistaken for the program.
- **Roles and ecosystems are a contract.** Roles: `agent test-run compile build build-server
  language-server install dev-server search container-vm system other`. Ecosystems: `python
  node dotnet go rust jvm ruby php elixir swift c`, or none for tools that serve any language
  (make, grep, an agent, a VM). Every rule has a stable id, such as
  `dotnet.build-server.vbcscompiler`, shown by `explain`.
- **Rule packs** for each ecosystem, plus agents (Claude Code, Codex, Cursor, Gemini, Aider …),
  generic runners (make, just, task), search tools, container VMs (Docker Desktop, OrbStack,
  Colima) and macOS daemons.
- **Children inherit** `test-run`, `build` and `install` from their nearest classified ancestor
  (pytest-xdist workers, Cargo build scripts).
- **Your own rules** go first, in `config.toml`:

```toml
[[roles.rules]]
role = "test-run"
programs = ["ward"]      # or paths = ["/my/tool/"]; optional subs = ["test"], arg1, words, args
ecosystem = "python"
```

A rule that does not make sense (an unknown key, an empty program) is ignored, and
`agentprof settings check` says why. Guards will see a shell string, not a process;
`roles.classify_shell` splits it into its commands (`a && b | c`, `sh -c "…"`).

`agentprof roles explain -- cargo +nightly test` shows how a command is read and which rule
decided.

## Steward: the actions agentprof takes on its own

Plan and reasons: [`docs/plans/2026-12-18-active-management.md`](docs/plans/2026-12-18-active-management.md).
Each action has a mode in `[steward]`: `off`, `dry-run` (record and notify what it would do;
the default for a new action) or `on`. Cooldowns and daily caps are counted per mode, so a week
of dry run shows how often the real action would run, and switching to `on` is not delayed by
it. Commands (probes and effects) run on one worker thread, so a slow `docker` or `mdfind`
never delays a sample; the collector stays the only database writer. Memory-pressure time is
measured on a clock that stops during sleep, and a sampling gap starts the count again.

| Action | When | What |
|---|---|---|
| `fseventsd` restart | a fresh reading (under a minute old) shows it holds `over_gb` (3 GB), and memory pressure has been at warning or worse for `pressure_minutes` (10; a dip under a minute does not end the spell) | `sudo -n /usr/bin/killall fseventsd`; launchd starts a fresh one at once; a minute later agentprof checks a new one is running |
| docker context | the docker CLI is not on `context` (`dockerbox`), that context answers within 3 s, no test run or `docker` command is running, and `DOCKER_CONTEXT`/`DOCKER_HOST` are not set for agentprof | `docker context use dockerbox`; probes back off to 30 min while the context does not answer |
| idle compiler servers | a `VBCSCompiler` or MSBuild node holds `min_gb` (4 GB) and used no CPU for `idle_minutes` (10), no build, test, restore or IDE build host runs anywhere, and (by default) memory pressure is at warning | `dotnet build-server shutdown --vbcscompiler --msbuild` with that SDK's own `dotnet` and a global.json pinning it; this reaches every server of that SDK, so a missed build would cold-start, not fail; 30 s later it checks they stopped |
| Docker box link (off by default) | the context (`context`, or the one `[steward.docker_context]` keeps) fails `failures` (3) probes in a row, one a minute; sleep resets the count; a missing CLI or context is "cannot check", not a failure | once no test run or docker command is running: `launchctl kickstart -k gui/<uid>/<launch_agent>` (empty: report only); a minute later it checks the context answers. With `master_pattern` it counts the SSH master's docker.sock channels; `agentprof watch` flags `warn_channels` (150) or more |
| Hung test runs | a test run in any language (by process role: `go test`, `cargo test`, `dotnet test`, jest …) that nobody can still be waiting for: its parent chain reaches launchd through shells and launchers only, the session it started in has no live leader, and launchd does not run it as a job; its whole tree used no CPU and started no process for `idle_minutes` (30); started at least `min_age_hours` (2) ago. Watch modes and Gradle/Bazel are never judged hung. Such a run still holds a test-guard slot (on 2026-12-22 two orphaned runs had held 2 of the 8 slots for 11 days). A run left on purpose (`nohup … &`, terminal closed) counts as orphaned; the idle and age conditions protect it while it works | SIGTERM to the run, its workers and any launcher that only started it (never one running other work); SIGKILL after `grace_s` (5), only while each pid's start time still matches; 30 s later it checks they are gone. One run per check, 3 tries per run, `max_runs_per_day` (5) in all; in dry-run, one notice per run |
| Spotlight check (report only) | 10 min after start, then every `check_every_h` (6 h) | tells you if Spotlight indexes a folder in `exclude` (empty by default); add it in System Settings > Spotlight > Search Privacy (macOS ignores `.metadata_never_index`) |

```sh
agentprof steward                                  # modes at a glance; `steward off` stops all actions
agentprof settings set steward.fseventsd.mode on   # from dry-run to the real thing
agentprof actions --days 7                         # what was done, or would have been
```

`steward off` writes `steward.off` in the data folder: a file, not a setting, so it works even
when `config.toml` is broken. Every decision is a row in the `action` table with the readings
that triggered it and the settings in force; exports redact it.

The `fseventsd` restart needs one sudoers line, which you add yourself (agentprof never asks for
more): `markelmore ALL=(root) NOPASSWD: /usr/bin/killall fseventsd` in
`/etc/sudoers.d/agentprof-fseventsd` (mode 440, checked with `visudo -cf` first). Without it the
action fails at once (`sudo -n`) and notifies you to run `sudo killall fseventsd` yourself.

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

## Diagnosing freezes

Exceeding the pytest limit has ended in whole-machine freezes (nothing opens, screenshots
fail, forced restart required). That pattern is memory and swap exhaustion, not swap
corruption: every new process needs memory the system can no longer provide. To capture the
run-up to the next one, the collector records:

* macOS's own pressure level each cycle (`kern.memorystatus_vm_pressure_level`: normal /
  warning / critical) beside the derived `pressure_index`;
* pytest runs and xdist workers actually running (same rule as `pytest-guard.sh`, so wrapping
  is not required);
* every commit with `synchronous=FULL`, so a forced restart does not lose the final minutes.

* every own process's real memory footprint (including compressed and swapped memory, which
  RSS misses), grouped into process trees (a pytest run and its xdist workers are one group);
  groups that **spike** (≥ 16 GB, reached fast) or **leak** (tracked 20+ min, ≥ 4 GB and still
  growing) are recorded as *runaways* with their project folder;
* root and system daemons too (e.g. `fseventsd`, `mds_stores`): resident size via `ps` every
  15 s, and their real footprint via `top` when one passes 1 GB or macOS reports memory
  pressure (a daemon whose memory is swapped out has a small RSS, so `ps` alone misses it);
* while the machine swaps hard, a process walk stops after `collect.proc_budget_s` (10 s) and
  the cycle keeps what it has, so host samples keep flowing (on 2026-12-05 one walk took 202 s
  and the next never finished, losing the 18 minutes before a watchdog panic). Each cut is
  marked in `collection_coverage.procs_truncated`, and the next walk resumes where it stopped.
  The budget is checked between processes, so one call that blocks can still stall a cycle;
  the host sample is therefore committed on its own before the walk starts (SPEC §M.11);
* every stretch at macOS pressure warning or worse, or with CPU averaging ≥ 90 % over 3
  minutes (macOS can say "normal" while the machine is pinned), as a permanent **incident** (kept beyond the
  14-day sample retention) with swap, pytest load, refusals, the largest groups and any runaway
  present;
* named daemons against a warning line (`[watch]`, default `fseventsd` at 3 GB): a
  `watch` warning in the collector log, a `watch:` line in `agentprof status`, and a macOS
  notification. On 2026-11-18 `fseventsd` grew from 1.4 GB to 7.5 GB over 21 hours before the
  restart; this line would have fired at 01:19 UTC, about 16 hours earlier.
* pile-ups (`[pileup]`): many copies of one program, such as ~300 Azure CLI calls that never
  finished (2026-12-05, before the panic, and 2026-12-07). A `pileup` warning names the commands
  (`Python -m azure.cli monitor log-analytics query`, never argument values) and their parents,
  with a macOS notification and a `pile-up:` line in `agentprof status`. On 2026-12-07 it would have
  fired 53 minutes before the memory killer.

`agentprof incidents` lists them (`--days N`, `--since ISO`, `--json`); reports show them in
section 6c. Reports then include **"Before each restart"**: the last 15 minutes of the previous boot
(pressure level, available memory, compressor, swap occupancy and activity, pytest runs /
workers, CPU), collector stalls, the largest process groups, and how long the collector was
silent before the reboot. `agentprof doctor` also lists macOS Jetsam (memory-emergency) and
hang reports.

First look on 2026-10-31 (one Jetsam snapshot at 15:17 with 284 MB free): the largest resident
groups were Chrome helpers (~11.5 GiB, 70 processes), `node` (~9.3 GiB, 104 processes, transient),
Claude Code (~6.5 GiB, 13 processes) and the Docker VM (~6 GiB). pytest was not in the top 12.
Observational only — the pilot's restart sections are the evidence to use.
