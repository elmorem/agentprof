# agentprof: from watching to managing

Status: Phase 1 done 2026-12-18 (PRs #9-#13: settings, steward, `agentprof watch`). Phase 2
started 2026-12-18 (Mark: "yes"): A3 idle compiler servers and A5 Docker box link as steward
actions, dry-run by default. A4: Spotlight already indexes nothing under `~/_code` (checked
12-18; macOS 26.7 ignores `.metadata_never_index`), so the Spotlight check only reports.

## 1. Why

agentprof was built to observe and never act (SPEC §A, README). Over the last seven weeks it has
recorded the same problems again and again, and each time the fix was done by hand: by Mark, or
by a Claude session that happened to be watching. Two things went wrong because of that:

- **Fixes waited for a person.** On 12-17/18 `fseventsd` grew from 3 to 35 GB over 10 hours while
  agentprof flagged it every 30 minutes. Memory sat at "warning" for 5.5 hours straight and swap
  reached 18 GB, past the ~13 GB of the 12-09 freeze. The one-line fix had to wait for Mark.
- **The watcher was a Claude session, not a service.** The 30-minute machine watch only runs while
  its session is awake. It missed 12-16 04:49 to 12-17 08:01, and the Docker box was down for
  21.7 of those 26 hours without anyone noticing. Its notifications reach only the terminal.

agentprof already runs all the time as a LaunchAgent, sees every one of these problems first, and
has one safe action today (clearing rebuildable caches when the disk is low). The proposal is to
give it a small, logged, switch-off-able set of actions for the problems below.

## 2. The patterns (evidence from agentprof.db, memcap.log and incident notes, 11-01 to 12-18)

| # | Pattern | How often / how bad | Fixed by hand with | Still open? |
|---|---|---|---|---|
| P1 | **fseventsd grows without limit** | 3 big episodes (7.5 GB 11-18, ~19 GB earlier, 35 GB 12-18). 7 runaway records, peak 36 GB. 12-18: 625 min at warning in one day | `sudo killall fseventsd` (Mark only) | Yes: needs root, nothing automatic |
| P2 | **Spotlight (`mds_stores`) grows** | 4 runaway records, peak 12.3 GB | nothing yet | Yes |
| P3 | **C# compiler servers leak** | `csc` 241 spikes (peak 9.6 GB), `VBCSCompiler` 112 (peak 15.2 GB), `dotnet` 56 (peak 27.9 GB). Top memory user at the worst moment of 65 incidents | lanes rebuild; build-guard limits to 3 builds | Partly: idle `VBCSCompiler` servers stay resident after builds |
| P4 | **Test runs grow until stopped** | memcap stopped 8 `Datum.Tests` runs (in 7 different worktrees) since 12-08; Python leaks peak 43.5 GB; a mutation test reached 113.8 GB | memcap (SIGTERM at 16 GB, or 8 GB under pressure) | Partly: the same lane repeats; nobody tells it |
| P5 | **Too many jobs at once** | 3,009 guard refusals (1,438 for memory pressure). "test-load" is the most common incident pattern. One session was refused 14 times in 30 min | pytest-guard, build-guard (reject, the session retries) | Partly: rejection makes sessions poll; no fairness |
| P6 | **Runaway searches** | `grep` 21 runaways, peak 163.9 GB | grep-guard (12-08) and a CLAUDE.md rule | Fixed; nothing checks the guard is still installed |
| P7 | **Worktree sprawl fills the disk** | ~1,100 worktrees. Disk hit 7 GB free on 12-04. Hand removals of 176, 142 and 48; 190 merged-branch worktrees (15.2 GB) waiting now | `agentprof cleanup --worktrees` list, then manual rounds of asking every session | Yes: the rules live in a Claude memory file, not in agentprof |
| P8 | **Worktree removal mistakes** | `le-9512` removed while its lane still used its `.venv`; 49 subagent notes and 43 MEMORY.md edits lost to `--force`; 6 worktrees of a conductor session removed on 11-18 | restore by hand | Yes |
| P9 | **Copies of the same caches per worktree** | Terraform providers: ~85 GB in 196 `.terraform` folders (fixed 12-15 with a shared cache). `bin/obj`, `node_modules`, `.venv` still per worktree | one-off cleanups | Partly |
| P10 | **Docker drifts back to the local VM** | Any launch of Docker Desktop makes `desktop-linux` the default again. The VM was the top memory user in 17 incidents. Testcontainers leaked 72 volumes (~28 GB) | `docker context use dockerbox`, `~/.testcontainers.properties` | Partly: nothing switches back by itself |
| P11 | **Docker box link fails silently** | SSH channel leaks: outages of ~12 min, then ~5 h; 21.7 h down in 26 h (12-16/17). agentprof's own `docker stats` fallback leaked 4 channels a minute | forwarder fixes (12-17), agentprof PR #8 | Fixed for now; no health alert if it recurs |
| P12 | **Idle Claude sessions hold memory** | Claude Code processes (`2.1.3xx`) were the top group in 112 incidents; 13-20 GB across 22-36 processes at the worst moments | nothing | Yes: nobody sees which sessions are idle |
| P13 | **Malware persistence went unnoticed for a year** | AMOS backdoor: root LaunchDaemon `com.finder.helper`, about 50 `osascript` launches a minute, found by accident on 12-05 | removed 12-06 | Yes: nothing watches for new LaunchDaemons or that churn |

## 3. Principles for acting

1. **Only act on things that are safe to lose.** Every automatic action must be one of: rebuildable
   (caches, build output), restartable by design (macOS daemons that launchd brings back,
   compiler servers that start again on the next build), or a setting put back the way Mark chose
   it. Anything that can hold someone's unfinished work (a worktree, a test run, a session) stays
   behind Mark's approval or with memcap.
2. **Off by default, then "would have done", then on.** Each action has three modes in
   `config.toml`: `off`, `dry-run` (log and notify what it would do) and `on`. New actions run in
   dry-run for about a week, so the logs show whether the thresholds are right before anything
   happens.
3. **Every action is written down.** A new `action` table records when, what, why (the readings
   that triggered it), the result, and what was measured afterwards (for example, memory before
   and after). `agentprof actions` lists them, and the daily report gets an "Actions" section.
4. **Rate limits and a switch.** Each action has a cooldown (for example, at most one fseventsd
   restart every 2 hours) and a daily cap. `agentprof steward off` stops all actions at once.
5. **Never more permission than the one command needs.** agentprof stays a user LaunchAgent. The one
   root action (P1) goes through a sudoers line that Mark adds himself, allowing exactly
   `/usr/bin/killall fseventsd` and nothing else. No root daemon, no general sudo.
6. **Tell Mark, don't just act.** Each action posts a macOS banner. Repeated problems also reach
   the session that owns them, where agentprof knows it (see P4).

## 4. The plan, in phases

Each phase is one or two PRs, each with tests and `/parallel-review`.

### Phase 1: the settings file, the action framework, plus the two highest-value actions

- Settings (§5): new sections, live reload, `agentprof settings`, `guards.env` for the hooks.
- `steward` module: action registry, modes (off / dry-run / on), cooldowns, daily caps, the
  `action` table (new migration), `agentprof actions`, `agentprof steward on|off|status`, and an
  "Actions" section in the daily report.
- **A1 fseventsd restart (P1).** Trigger: `fseventsd` over its line (today 3 GB) **and** either
  memory pressure at warning or above for 10 minutes, or size over a hard line (proposed 12 GB).
  Action: `sudo -n /usr/bin/killall fseventsd`. Check: a new pid appears within 60 s, memory
  pressure and compressed memory before and after are recorded. If the sudoers line is missing,
  `-n` fails at once and the action falls back to notifying Mark, as now. Side effect to accept:
  apps that watch files (IDEs, Time Machine, Spotlight) may rescan once.
- **A2 Docker context guard (P10).** Trigger: `docker context show` is not `dockerbox` while the
  box answers. Action: `docker context use dockerbox` once no test run is active (pytest, `dotnet
  test`, jest, vitest), using the counts agentprof already samples. Also report containers or
  volumes left on `desktop-linux`.
- Move the 30-minute machine watch into agentprof: one `agentprof watch` summary line in
  `status`, with banners on change. The Claude session loop becomes optional.

### Phase 2: memory hogs that are safe to restart

- **A3 idle compiler servers (P3).** Trigger: a `VBCSCompiler` or MSBuild node over 4 GB, no
  `dotnet build/test` running in the same worktree for 10 minutes, and pressure at warning.
  Action: `dotnet build-server shutdown` in that worktree (the supported way to stop them; the
  next build starts a fresh one). Never touch a server while a build in its tree is running.
- **A4 Spotlight (P2).** First reduce the cause: propose a `.metadata_never_index` file in
  `~/_code/duxre` (or a Spotlight privacy exclusion), so 1,100 worktrees are not indexed. Only
  then decide whether `mds_stores` needs a restart action like A1.
- **A5 Docker box link (P11).** Health check every cycle (`docker --context dockerbox info` with a
  short timeout, the number of `docker.sock` channels on the master). After 3 failures in a row:
  `launchctl kickstart -k gui/<uid>/local.dockerbox-portfwd` (a user LaunchAgent; cooldown 15
  min) and a banner. If channels pass 150, warn before the forwarder's own recycle at 200.

### Phase 3: worktree lifecycle (P7, P8, P9)

- Move the protection rules from the Claude memory file into `config.toml`: protected name
  prefixes (`dash-agents-`, `da-`, `ps-`, `dr-`, `le-`, `datum_api-`, `duxre-infra-`, `dd-`, ...),
  named folders, `_ops`, scratchpads, and `worktree-keep.txt` (already read).
- New candidate rules: branch merged into main and pushed, no open PR, no unpushed commits, no
  reflog activity for N days (PR #7), no other worktree's `.venv` or tools pointing into it
  (the `le-9512` case), not in use by a process (cwd).
- **Batches with an approval step.** `agentprof cleanup --worktrees --stage` writes a numbered batch
  file with a list and sizes. Removal runs only with `agentprof cleanup --worktrees --approve
  <batch>` (typed by Mark), after the batch is at least 30 minutes old, and re-checks every
  candidate just before removing it. The "ask every session" step stays human-run, but agentprof
  writes the message text and the list file.
- **Backup before removal:** tar `.claude/` (agent notes, MEMORY.md) and the list of untracked files
  into `~/worktree-backups/<date>/` for every removed worktree. Never use `--force` without that.
- **A6 build output in idle worktrees (P9).** Automatic, because it is rebuildable: in worktrees
  idle for 7 days or more, clear `bin/`, `obj/`, `.terraform/providers` (now just links) and
  `node_modules/`. Not `.venv` (lanes share them; see P8). Dry-run first, with sizes.

### Phase 4: repeat offenders and blind spots

- **Lane reports (P4, P12).** Count memcap stops, runaways and guard refusals per lane (project
  folder) per day. When one lane passes a threshold (for example, 2 memcap stops in a week), write a
  short note to `~/Library/Application Support/agentprof/inbox/<lane>.md` and a banner. Proposed
  first case: `Datum.Tests` in datum_api lanes, which should run with `--filter`.
- **Idle session memory (P12).** List Claude Code sessions by memory and time since last activity
  in `agentprof status`. Report only; closing sessions stays Mark's call.
- **Guard health (P6).** `agentprof doctor` and the watch check that grep-guard, pytest-guard,
  build-guard and memcap are still installed and working, and raise a banner if one goes missing.
- **Security watch (P13).** Report only, never acts: new or changed files in
  `/Library/LaunchDaemons`, `/Library/LaunchAgents` and `~/Library/LaunchAgents`; unusual
  `osascript` launch rates (more than 10 a minute for 5 minutes). Banner straight away.

### Phase 5 (later, decide after Phases 1-4): a queue instead of rejections (P5)

Today the guards say "no" and sessions retry, which wastes their time and gives no fairness. A
ticket queue in agentprof (sessions wait for a slot instead of polling) would fix that, but it is
the biggest change and touches every lane's workflow. Decide with a month of Phase 1-4 data.

## 5. Settings, not hard-coded rules (Mark, 2026-12-18)

Every threshold, mode and limit in this plan is a **setting** with a sensible default, not a
rule in code. They all live in one file, `~/Library/Application Support/agentprof/config.toml`,
which agentprof already reads (it has `[collect]`, `[disk]`, `[limiter]` and other sections).

Today the limits are spread over six places:

| Where | Limits held there today |
|---|---|
| `config.toml` | sampling intervals, disk levels (100/50/20 GB), daemon watch line (fseventsd 3 GB), runaway and pile-up thresholds |
| `~/.claude/hooks/pytest-guard.sh` | pytest runs and workers, `PYTEST_MAX_LOAD_PER_CPU=3`, `PYTEST_TOTAL_MAX_GB=16` |
| `~/.claude/hooks/build-guard.sh` | `BUILD_MAX_DOTNET=3`, `BUILD_MAX_NODE=4`, `BUILD_MAX_LOAD_PER_CPU=3` |
| `~/.local/bin/memcap` | 16 GB cap, 8 GB under pressure, `MIN_KILL_GB=4`, 5 s grace |
| `~/.local/bin/grep-guard` | `GREP_GUARD_MAX_MB=2048` |
| `~/.local/bin/dockerbox-portfwd` | `MAX_CHANNELS=200`, poll and retry times |
| Claude memory file (worktree-activity-check) | protected worktree prefixes, hub names, folders never to touch |

What changes:

1. **One file.** New sections in `config.toml`: `[steward]` (master switch), one table per action
   (`[steward.fseventsd]`, `[steward.docker_context]`, ...) with `mode`, thresholds, cooldown and
   daily cap; `[guards]` (pytest, build, memcap, grep limits); `[worktrees]` (protected prefixes,
   named folders, idle days, approval wait). Each setting has a comment saying what it does.
2. **Changes take effect without a restart.** The collector checks the file's modification time
   each cycle and reloads it. A file that does not parse is refused, the last good settings stay
   in force, and `status` and a banner say so.
3. **Commands.** `agentprof settings` lists every setting with its value, its default and where it
   came from; `agentprof settings set steward.fseventsd.mode on` changes one, checks it and
   keeps a dated backup of the file; `agentprof settings check` validates the file.
4. **The guards read the same file.** The bash hooks cannot read TOML cheaply, so on each reload
   agentprof writes `guards.env` (plain `KEY=value` lines) next to it; `pytest-guard.sh`,
   `build-guard.sh` and `grep-guard` source it, and memcap and the forwarder read the TOML
   directly. Environment variables still override for one command, as today.
5. **Every action records the settings it used,** so a log line can be traced back to the values in
   force at the time.

## 6. Decisions

Made 2026-12-18:

1. **agentprof may act**, within the principles in §3. README and SPEC §A to be updated.
2. **The fseventsd sudoers rule: yes.** Mark adds it himself (one command only:
   `/usr/bin/killall fseventsd`). Without it, A1 falls back to notify only.
3. **A1 trigger:** `fseventsd` over 3 GB with memory at warning or worse for 10 minutes. These
   values are settings (`steward.fseventsd.over_gb`, `steward.fseventsd.pressure_minutes`).
4. **Settings file** for all rules (§5), built in Phase 1 before any action.

Still open:

5. **Spotlight exclusion of `~/_code/duxre` (A4).** Excluding it means Spotlight and Finder search
   no longer find files in the worktrees.
6. **Order:** Phase 1 (settings, framework, fseventsd, Docker context) first, or worktrees
   (Phase 3) first because disk is the next squeeze?
