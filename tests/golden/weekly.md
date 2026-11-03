# agentprof weekly report

- Window (UTC): `2026-10-24T12:00:00.000000Z` → `2026-10-31T12:00:00.000000Z`
- Host: `test-host` · model `TestMac1,1` · 10 logical CPUs
- Generated: `2026-10-31T12:00:00.000000Z` · all data local; nothing leaves this machine.

## 1. Coverage

- Time with valid samples: **1.6%** of the window (1920 host samples; 2 gaps, 1 of them sleep/wake; 1 reboot(s)). Gaps are shown as gaps, never interpolated.
- Docker probe availability: 640/640 polls succeeded (Docker stopped or idle is a normal state, not an error).
- CPU accounting (core-seconds, share of host CPU used): job-attributed processes 3.3%; other sampled processes 1.4%; **unattributed** (host CPU not seen in any stored process sample) 95.3%.
- Collector self-cost: avg CPU 0.60% of one core, max RSS 90 MiB, cycle p50 23 ms / p99 26 ms.
- Note: process-level resource data exists only for processes alive at a sample boundary. Processes that start and exit between samples (compiler invocations, `git`, `docker exec`) leave no process rows; their CPU is still captured exactly in each job's rusage totals.

## 2. Pressure timeline (hourly buckets, UTC)

`pressure_index (derived, heuristic)` is a heuristic built from available memory (estimate), compressor occupancy, compression rate and swap activity. The macOS pressure level (normal / warning / critical, from `kern.memorystatus_vm_pressure_level`) is the operating system's own judgement and is shown beside it. Swap activity (swap-in/out deltas) is what indicates current memory pain; swap occupancy only shows what was swapped at some point since boot. Relationships between jobs and pressure are observational, not causal. Disk rates are host-level counters; attributing them to processes is inference (per-process disk I/O is unsupported on macOS).

| Hour | CPU avg/max % | pressure_index (derived, heuristic) avg/max | min available memory (estimate) | max compressor | swap activity in/out | max swap occupancy | disk R/W MB/s | jobs active | limiter rejections | max macOS pressure level | max pytest runs / workers |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 10-31 09:00 | 35 / 35 | 15 / 15 | 24.00 GiB | 10.00 GiB | 0 MiB / 0 MiB | 8.00 GiB | 1.0 / 1.8 | — | 0 | normal | 2 / 2 |
| 10-31 10:00 | 35 / 35 | 15 / 15 | 24.00 GiB | 10.00 GiB | 0 MiB / 0 MiB | 8.00 GiB | 1.0 / 1.8 | — | 0 | normal | 2 / 2 |
| 10-31 11:00 | 81 / 92 | 51 / 60 | 6.00 GiB | 14.00 GiB | 1.88 GiB / 960 MiB | 8.00 GiB | 1.0 / 1.8 | dotnet-build×2, pytest×7 | 8 | critical | 8 / 16 |

Time at macOS pressure level warning or worse: **39.9 min**; critical: **4.9 min** (of 2.7 h sampled).

## 3. Jobs by category

| Category | Jobs | Max concurrent | Queue wait p50/p90 (incl. rejection back-off) | Execution p50/p90 | Turnaround p50/p90 | Outcomes |
|---|---|---|---|---|---|---|
| pytest | 7 | 2 | 38.0 s / 2.1 min | 90.0 s / 90.0 s | 2.0 min / 2.1 min | success 5, failure 1, infra_failure 1 |
| dotnet-build | 2 | 2 | 36.5 s / 36.9 s | 3.3 min / 3.3 min | 3.9 min / 3.9 min | success 2 |

Queue wait = requested → granted when the limiter reports a `granted` event, otherwise requested → started, plus any rejection back-off (§3b). Per-job values; overlapping waits are not summed (summed waits would be NOT user wall-clock saved).

## 3b. Limiter rejections

Limit: 8 concurrent runs × 2 xdist workers (`~/.claude/hooks/pytest-guard.sh`, mode: rejecting). A rejecting limiter denies the command before it exists and the agent retries later, so this cost is invisible to the job wrapper. Each rejection is matched to the next job requested by the same Claude session within 15 min; the gap is that job's **rejection back-off** (included in its queue wait). The matching is observational: an agent may have done other work meanwhile.

| Metric | Value |
|---|---|
| Rejections (all reasons) | 8 |
| By reason | concurrency 7, workers 1 |
| Sessions affected | 2 |
| Jobs delayed by concurrency / memory-pressure rejections | 3 |
| rejection back-off per delayed job p50 / p90 | 90.0 s / 90.0 s |
| Rejections per delayed job (median) | 2.0 |
| Retry-type rejections with no later job (abandoned or retried elsewhere) | 1 |

## 4. Top consumers outside any job

| Process name | CPU (core-s) | peak RSS sum (upper bound) | peak footprint sum | processes | Docker VM (heuristic) |
|---|---|---|---|---|---|
| com.apple.Virtualization.VirtualMachine | 537.0 | 4.00 GiB | 6.00 GiB | 1 | yes |
| 2.1.309 | 107.4 | 700 MiB | 400 MiB | 1 |  |
| idle-server | 0.0 | 2.00 GiB | 2.00 GiB | 1 |  |

RSS includes shared pages, so any sum across processes is an upper bound — shown as RSS sum (upper bound). Footprint is macOS `phys_footprint` (Activity Monitor's "Memory"), closer to each process's own cost; process names that are bare version numbers (e.g. `2.1.309`) are typically Claude Code.

## 5. Docker

Containers run inside the Docker VM, so container numbers and the VM's host-process numbers overlap. They are reported side by side and are never summed.

| Docker VM (heuristic) host footprint | avg RSS sum (upper bound) | peak RSS sum (upper bound) | CPU (core-s) |
|---|---|---|---|
| com.apple.Virtualization.VirtualMachine | 4.00 GiB | 4.00 GiB | 537.0 |

| Container | Image | CPU avg % | CPU peak % | Mem avg | Mem peak | Samples |
|---|---|---|---|---|---|---|
| pg-main | postgis/postgis | 3.0 | 3.0 | 300 MiB | 300 MiB | 180 |

## 6. Anomalies

- Gap (sleep): 10.0 min from `2026-10-31T09:59:55.000000Z` to `2026-10-31T10:10:00.000000Z`
- Gap (missed_cycles): 25.0 s from `2026-10-31T11:38:45.000000Z` to `2026-10-31T11:39:10.000000Z`
- 1 reboot(s): samples are never joined across boot boundaries.
- High unattributed CPU share (95.3%): short-lived or below-threshold processes dominate.

## 6b. Before each restart

Freezes on this machine end in a forced restart, so the final minutes before each boot change are the run-up to a possible freeze. *Collector silent before boot* is the time between the last sample and the next boot — an upper bound on how long the machine was too starved to sample (it also includes shutdown and boot time). All of this is observational: it shows what was happening, not what caused the freeze.

### Restart at `2026-10-31T11:49:10.000000Z` (last sample `2026-10-31T11:39:55.000000Z`, collector silent before boot: 9.2 min)

| Minute (UTC) | macOS pressure level | min available memory (estimate) | max compressor | max swap occupancy | swap activity (in+out) | pytest runs / workers | CPU avg % |
|---|---|---|---|---|---|---|---|
| 11:24 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | — | 2 / 2 | 92 |
| 11:25 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 2 / 2 | 92 |
| 11:26 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 2 / 2 | 92 |
| 11:27 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 2 / 2 | 92 |
| 11:28 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 2 / 2 | 92 |
| 11:29 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 2 / 2 | 92 |
| 11:30 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:31 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:32 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:33 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:34 | warning | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:35 | critical | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:36 | critical | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:37 | critical | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:38 | critical | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |
| 11:39 | critical | 6.00 GiB | 14.00 GiB | 8.00 GiB | 72 MiB | 8 / 16 | 92 |

Collector stalls while awake (missed cycles) in this run-up: 25.0 s at `2026-10-31T11:39:10.000000Z`

Largest process groups at the last process sample (RSS sum (upper bound); footprint = phys_footprint sum):

| Process name | Processes | RSS sum (upper bound) | footprint sum |
|---|---|---|---|
| com.apple.Virtualization.VirtualMachine | 1 | 4.00 GiB | 6.00 GiB |
| idle-server | 1 | 2.00 GiB | 2.00 GiB |
| 2.1.309 | 1 | 700 MiB | 400 MiB |

## 6c. Pressure incidents and runaway processes

An incident is a stretch at macOS pressure level warning or critical, or with host CPU averaging ≥ 90% over 180 s (macOS can report normal pressure while a runaway daemon pins the machine); stretches less than 120 s apart are joined. A runaway is a process group — a root process and its same-family descendants, e.g. a pytest run and its xdist workers — whose combined footprint reached 16 GiB — a *spike* if it got there fast (from half that size within 10 min, or 1.5 GiB/min on average), else a *leak* — or that was tracked over 20 min, exceeded 4 GiB and grew by 2 GiB (*leak*). Both are kept permanently, beyond sample retention. *Pattern* names what was present during the incident; it is observational, not an attribution.

1 incident(s), 40.0 min in total; 40.0 min at warning or worse, 5.0 min critical.

| Start (UTC) | Trigger | Duration | at ≥ warning | Peak level | max CPU (180 s avg) | min available memory (estimate) | max compressor | swap activity out | max pytest runs / workers | refusals (memory pressure / all) | Pattern | Largest groups at the worst moment (footprint) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `2026-10-31T11:00:00` | pressure+cpu | 40.0 min | 40.0 min | critical | 92% | 6.00 GiB | 14.00 GiB | 960 MiB | 8 / 16 | 0 / 7 | test load | com.apple.Virtualization.VirtualMachine 6.00 GiB ×1, idle-server 2.00 GiB ×1, 2.1.309 400 MiB ×1 |

## Metric availability on this host

| Metric | Status |
|---|---|
| Per-process disk I/O | unsupported on macOS — absent, not zero |
| Disk busy time / utilization % | unsupported on macOS — host read/write time deltas only (estimate) |
| CPU pressure stall (PSI) | unsupported on macOS (Linux-only) |
| Memory pressure level | macOS pressure level recorded (`kern.memorystatus_vm_pressure_level`); `pressure_index (derived, heuristic)` adds a graded estimate |
| Available memory | available memory (estimate): macOS reports inactive + free (conservative) |
| Involuntary context switches | unsupported on macOS (always 0) |

## 7. Turnaround decomposition

| Category | Jobs | Median queue | Median execution | Infra failures (time) | Queue share of median turnaround |
|---|---|---|---|---|---|
| dotnet-build | 2 | 36.5 s | 3.3 min | 0 (0 ms) | 15.4% |
| pytest | 7 | 38.0 s | 90.0 s | 1 (2.1 min) | 29.7% |

**Summed queue delays across concurrent jobs overlap and are NOT user wall-clock saved.** This report therefore shows per-job medians and the distribution of how many jobs were waiting at once, never a summed 'time saved' figure.

| Jobs waiting simultaneously (at a request) | Occurrences |
|---|---|
| 1 | 6 |
| 2 | 3 |

## 8. Resource-heavy jobs

| Job | Category | Repo | Execution | CPU (rusage, exact) | CPU (sampled) | peak RSS sum (upper bound) | Coverage confidence |
|---|---|---|---|---|---|---|---|
| 00000006 | dotnet-build | duxre | 3.3 min | 7.3 min | 5.2 min | 800 MiB | 71% |
| 00000007 | dotnet-build | duxre | 3.3 min | 7.3 min | 5.2 min | 800 MiB | 71% |
| 00000000 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000001 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000002 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000003 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000004 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000005 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |
| 00000008 | pytest | duxre | 90.0 s | 3.3 min | 2.3 min | 800 MiB | 69% |

Coverage confidence = sampled CPU of the job's processes ÷ exact rusage CPU. Low values mean most work happened in short-lived processes between samples.

## 9. Ranked offload candidates

Every row is a **candidate for an experiment**, not a demonstrated speedup. Local telemetry cannot predict remote performance; it only ranks what is worth testing remotely.
Weights: frequency 0.15, queue delay 0.2, resources 0.2, setup overhead 0.1, dependency complexity 0.15, OS/arch 0.1, local coupling 0.1 (configurable in `[offload]`).

| Rank | Category | Score | Freq | Queue share | Resource share | Setup penalty | Dep. complexity | OS/arch | Local coupling | Unresolved | Status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | pytest | 0.680 | 1.0 | 0.634 | 0.691 | 0.0 | 0.5 | 0.5 | 0.6 | dependency_complexity, os_arch_compatibility | candidate for an experiment |
| 2 | dotnet-build | 0.448 | 0.286 | 0.366 | 0.309 | 0.0 | 0.4 | 0.5 | 0.7 | os_arch_compatibility | candidate for an experiment |

## 10. Host comparison evidence

Measured signatures (all observational; only the experiments below can support causal claims):

| Signal | Measured | Reading |
|---|---|---|
| CPU: share of hours with avg CPU ≥ 85% | 0.0% | high → CPU-limited signature |
| CPU: p90 of hourly avg CPU | 71.5% |  |
| Memory: time at macOS pressure level warning / critical | 39.9 min / 4.9 min | the OS's own judgement |
| Concurrency: max pytest runs / xdist workers seen | 8 / 16 | counted by the collector |
| Memory: hours with swap activity > 0 | 33.3% | high → memory-limited signature |
| Memory: total swap activity in/out | 1.88 GiB / 960 MiB |  |
| Memory: compressor growth (max − min) | 4.00 GiB |  |
| Disk: peak hourly read+write MB/s | 2.8 | host-level; attribution is inference |
| Queue: median per-job wait (all categories) | 37.0 s |  |
| Idle large processes (≈0 CPU, peak RSS ≥ 1 GiB) | 1 | high → cleanup, not hardware |

**What this data can support:** which resource shows strain *while* jobs run, which job categories wait most, and what is resident in the background.

**What it cannot support:** how much faster jobs would run with more RAM or on a second host. That requires the controlled comparison below.

## Proposed next experiment (controlled comparison, run manually)

agentprof only measures. Nothing here raises the pytest limit beyond the current 8 concurrent runs × 2 xdist workers, kills processes, or changes resource limits. Run each cell ≥ 5 times in A-B-B-A-A-B order on a clean `git status` at the same HEAD; report median and IQR, not mean.

| Cell | Condition | What it shows | Status |
|---|---|---|---|
| E1 Baseline | Representative pytest job set at the existing allowed concurrency (8 concurrent runs × 2 xdist workers), Docker services up | Reference point | not yet run |
| E2 Isolated | Same jobs, serial (limit 1), no Docker services | Per-job best case; contention vs inherent | not yet run |
| E3 No-Docker | E1 with Docker services stopped | Shared-dependency bottleneck share | not yet run |
| E4 Cold-cache | E2 immediately after reboot | How much warm caches hide | not yet run |
| E5 Memory-headroom | E1 plus a manually started, plainly visible allocation (e.g. 40 GB) | Whether turnaround degrades with compressor/swap activity at equal CPU | not yet run |

Decision table (measured values from this report where available):

| Signature | Diagnosis | Measured so far |
|---|---|---|
| E1 queue delay high + CPU near 100% + E2 faster per job | CPU-limited: more cores (second host) helps more than RAM | CPU p90 71.5%, median queue 37.0 s |
| Compressor growth, swap-in deltas > 0, CPU not saturated, E5 degrades | Memory-limited: more RAM (or fewer resident processes) | compressor growth 4.00 GiB, swap-active hours 33.3%, time at critical 4.9 min |
| Disk MB/s high during jobs, CPU moderate, large read+write time deltas | Disk contention | peak disk 2.8 MB/s |
| Queue delay concentrated on Docker/DB categories while CPU idle | Shared dependency bottleneck: offload the service or category | see §7 |
| Long-lived ~0 CPU large-RSS processes; high unattributed usage | Idle/abandoned processes: cleanup, not hardware | 1 idle large process groups |
| No signature (all cells similar) | The current limit (8 concurrent runs × 2 xdist workers) may be conservative for stability reasons not visible in metrics | — |
