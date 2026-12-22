# agentprof for everyone: process roles instead of tool names

Status: approved 2026-12-21 (decisions in §7); phase 1 started.

## 1. Why

agentprof grew on one Mac running Claude Code sessions on Python, Node and .NET. The problems it
solves are not specific to those tools: any machine running several AI coding agents in parallel
gets test runs that pile up, compilers that grow, build servers that never let go of memory,
searches that run away, and a disk filled by worktrees. A Go or Rust developer using Codex or
Cursor has the same problems with different program names.

Today the tool names are built in (counted 2026-12-21):

| Where | What is tool-specific |
|---|---|
| `sampler/procs.py`, `store.py`, migrations 006/007 | `pytest_runs` / `pytest_workers` counted every cycle and stored in `host_sample` and `pressure_incident` |
| `analysis/incidents.py`, `report.py`, `correlate.py` | the "test-load" pattern and report sections are about pytest |
| `sampler/runaway.py` | "family" is the program name, with a special case for Python |
| `steward.py` | the compiler-server action knows only VBCSCompiler / MSBuild |
| `jobs/categories.py` | a fixed table of tool names (pytest, npm, cargo, go, dotnet …) |
| guards (outside the repo) | `pytest-guard.sh` and `build-guard.sh`, each with its own regex; on 12-21 the pytest guard refused a `grep` whose pattern contained the word "pytest" |
| memcap (outside the repo) | its own regex of test commands |
| `ingest.py`, `runaway.py` labels | only Claude Code's session files say which agent owns a process |

## 2. The idea: roles

Every process gets a **role**: what it is doing, not which program it is. A role has the same
meaning in every language, so limits, alerts, actions and reports are written once per role.

| Role | What it is | Examples (rule packs, §3) |
|---|---|---|
| `agent` | an AI coding agent session | claude, codex, cursor-agent, gemini, aider, copilot CLI |
| `test-run` | a test runner and its workers | pytest + xdist, go test, cargo test / nextest, jest, vitest, mocha, dotnet test / testhost, rspec, phpunit, gradle test, mvn surefire, swift test, ctest |
| `compile` | a one-shot compiler or linker | rustc, clang / cc1, ld / lld, go build's compile, javac, kotlinc, csc, tsc, swiftc |
| `build` | a build orchestrator | make, ninja, cargo build, go build, gradle, mvn, bazel client, dotnet build, msbuild, webpack / vite build |
| `build-server` | a resident build helper that keeps memory between builds | VBCSCompiler, MSBuild nodes, Gradle daemon, Kotlin daemon, Bazel server, sccache, Turbopack / nx daemon |
| `language-server` | an editor or agent code-intelligence server | rust-analyzer, gopls, pyright, tsserver, clangd, Roslyn LS, jdtls |
| `install` | fetching dependencies | npm / pnpm / yarn install, pip, uv sync, cargo fetch, go mod download, bundle, dotnet restore |
| `dev-server` | a long-running app or watcher | vite dev, next dev, uvicorn, dotnet run (after its build), go run, cargo watch |
| `search` | a file search or scan | grep, rg, ag, fd, find, mdfind |
| `container-vm` | a container or VM runtime | Docker Desktop VM, OrbStack, colima, podman machine, Lima |
| `system` | an OS daemon | fseventsd, mds_stores (macOS); systemd-journald (Linux) |
| `other` | anything else | |

Roles are what agentprof reasons with; the ecosystem (python, node, dotnet, go, rust, jvm, ruby,
php, elixir, swift, c, or none for make, grep, agents and VMs) is a second label kept for reports ("rust test runs held 40 GB on Tuesday").

## 3. How a process gets its role

One classifier, used everywhere (sampler, runaway grouping, guards, memcap, steward, reports):

- **Rules, not code.** A rule matches the executable's basename, its first few arguments (the
  subcommand: `cargo test`, `go test`, `dotnet test`); a process no rule matches inherits from
  its ancestors (a `python` whose parent is a `test-run`, below). Every rule has a stable id. Rules come in **packs** per ecosystem, shipped with
  agentprof, and users add or override rules in `config.toml` (`[roles.rules]`).
- **Program, not text.** A rule looks at the program and its arguments as separate words, never
  at the whole command line as one string; that is what made a `grep pytest` count as a test
  run on 12-20 and 12-21.
- **Children inherit.** Workers inherit their root's role (xdist workers, `go test`'s compiled
  test binaries, jest workers, testhost), so a test run is measured as one group, as runaway
  groups are today.
- **Tested on real command lines.** Each pack has a table of real argv lines and their expected
  role (including look-alikes that must not match), in the style of the PR #15 tests.

## 4. What changes, area by area

| Area | Today | With roles |
|---|---|---|
| Sampling | `pytest_runs`, `pytest_workers` columns | a `role_sample` table: per cycle, per role (and ecosystem): process count, group count, total footprint. Old columns kept, filled from `test-run` for python |
| Incidents | patterns `test-load`, `runaway-*`, `many-processes` | `load:<role>` (e.g. `load:test-run`, `load:compile`), with the top roles and ecosystems at the worst moment |
| Runaways | family = program name | family = role + ecosystem + program; thresholds per role in settings (a compile reaching 9 GB is normal, a search reaching 9 GB is not) |
| Guards | `pytest-guard.sh` (count, workers, total GB, load), `build-guard.sh` (dotnet / node counts) | **one guard**: `agentprof gate check -- <command>` classifies the command with the same rules and applies per-role limits from `[limits.<role>]` (max concurrent, max total GB, load per CPU, pressure). Thin hook scripts for each agent call it |
| Memory cap | memcap, its own regex | per-role caps in `[limits.<role>]` (`cap_gb`, `pressure_cap_gb`), enforced by memcap reading the same classifier (or folded into agentprof, §7) |
| Steward | compiler servers = VBCSCompiler / MSBuild | the `build-server` role, with per-ecosystem stop commands that are documented as safe: `dotnet build-server shutdown`, `gradle --stop`, `bazel shutdown`, `sccache --stop-server`, Kotlin daemon stop; anything without one is reported, never killed |
| Attribution | Claude Code session files only | **agent adapters**: Claude Code, Codex CLI, Cursor, Gemini CLI, Aider, each mapping its sessions to working folders; processes are attributed to the agent session that started them |
| Reports / watch | pytest sections | the same sections per role and ecosystem |
| Disk | worktree roots under `~/_code/duxre` | worktree roots and protected patterns are settings already; add per-ecosystem rebuildable caches (`~/.cargo/registry`, `~/go/pkg/mod`, `~/.gradle/caches`, `target/`, `node_modules/`, `bin/obj`) |
| Mark-specific parts | the Docker box, fseventsd, sudoers rule | **integrations**, off by default, documented as examples (they stay useful on any Mac) |

## 5. What stays the same

The collector, the settings file, the steward's modes / cooldowns / kill switch / action log,
`agentprof watch` and the health banners, the database and its migrations, redaction and
export. Roles change what is counted and how it is named, not how agentprof works.

## 6. Phases

Each phase is one or two PRs, reviewed as before, each usable on its own.

1. **Classifier.** Roles, rule packs for python, node, dotnet, go, rust, jvm; user rules in
   settings; `agentprof roles` (show the role of every running process, to check rules) and
   `agentprof roles explain <pid|command>`. Tests on real command lines. No behaviour change yet.
2. **Role metrics.** `role_sample` table; incidents, runaways, reports and `watch` by role and
   ecosystem; per-role runaway thresholds. The pytest columns stay, so nothing existing breaks.
3. **One guard.** `agentprof gate check` with `[limits.<role>]`; the Claude Code hook calls it;
   pytest-guard and build-guard become thin wrappers, then retire. Fixes the "grep pytest"
   refusal. The fast path must stay under ~50 ms (it runs before every shell command).
4. **Roles in the steward and memcap.** `build-server` stop commands per ecosystem; memcap
   caps per role.
5. **Other agents and other people.** Agent adapters (Codex, Cursor, Gemini CLI, Aider);
   `agentprof init` (detects the ecosystems and agents on the machine and writes a starting
   config); install with `uv tool install` / `pipx`; a README for someone who is not Mark;
   integrations off by default.
6. **Linux (if wanted, §7).** Memory pressure from PSI (`/proc/pressure/memory`) instead of the
   macOS pressure level; `/proc` footprints; systemd user service instead of the LaunchAgent.

## 7. Decisions (Mark, 2026-12-21)

1. **Open source.** A public repo with a licence; written for people who are not Mark.
2. **macOS only.** No Linux work for now (phase 6 is dropped); keep platform code in one place.
3. **Fold the guards and memcap into agentprof**, with a tiny fail-open hook script per agent.
4. **Codex CLI** is the next agent after Claude Code.
5. **Start phase 1** (the classifier; no behaviour change).
