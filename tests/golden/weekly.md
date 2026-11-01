# agentprof weekly report

- Window (UTC): `2026-10-24T12:00:00.000000Z` → `2026-10-31T12:00:00.000000Z`
- Host: `test-host` · model `TestMac1,1` · 10 logical CPUs
- Generated: `2026-10-31T12:00:00.000000Z` · all data local; nothing leaves this machine.

## 1. Coverage

- Time with valid samples: **1.7%** of the window (2040 host samples; 1 gaps, 1 of them sleep/wake; 0 reboot(s)). Gaps are shown as gaps, never interpolated.
- Docker probe availability: 680/680 polls succeeded (Docker stopped or idle is a normal state, not an error).
- CPU accounting (core-seconds, share of host CPU used): job-attributed processes 3.4%; other sampled processes 1.4%; **unattributed** (host CPU not seen in any stored process sample) 95.2%.
- Collector self-cost: avg CPU 0.60% of one core, max RSS 90 MiB, cycle p50 23 ms / p99 26 ms.
- Note: process-level resource data exists only for processes alive at a sample boundary. Processes that start and exit between samples (compiler invocations, `git`, `docker exec`) leave no process rows; their CPU is still captured exactly in each job's rusage totals.

## 2. Pressure timeline (hourly buckets, UTC)

`pressure_index (derived, heuristic)` is a heuristic built from available memory (estimate), compressor occupancy, compression rate and swap activity; macOS exposes no unprivileged pressure API. Swap activity (swap-in/out deltas) is what indicates current memory pain; swap occupancy only shows what was swapped at some point since boot. Relationships between jobs and pressure are observational, not causal. Disk rates are host-level counters; attributing them to processes is inference (per-process disk I/O is unsupported on macOS).

| Hour | CPU avg/max % | pressure_index (derived, heuristic) avg/max | min available memory (estimate) | max compressor | swap activity in/out | max swap occupancy | disk R/W MB/s | jobs active | limiter rejections |
|---|---|---|---|---|---|---|---|---|---|
| 10-31 09:00 | 35 / 35 | 15 / 15 | 24.00 GiB | 10.00 GiB | 0 MiB / 0 MiB | 8.00 GiB | 1.0 / 1.8 | — | 0 |
| 10-31 10:00 | 35 / 35 | 15 / 15 | 24.00 GiB | 10.00 GiB | 0 MiB / 0 MiB | 8.00 GiB | 1.0 / 1.8 | — | 0 |
| 10-31 11:00 | 64 / 92 | 38 / 60 | 6.00 GiB | 14.00 GiB | 1.41 GiB / 720 MiB | 8.00 GiB | 1.0 / 1.8 | dotnet-build×2, pytest×7 | 8 |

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
| Jobs delayed by concurrency rejections | 3 |
| rejection back-off per delayed job p50 / p90 | 90.0 s / 90.0 s |
| Rejections per delayed job (median) | 2.0 |
| Concurrency rejections with no later job (abandoned or retried elsewhere) | 1 |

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
- High unattributed CPU share (95.2%): short-lived or below-threshold processes dominate.

## Metric availability on this host

| Metric | Status |
|---|---|
| Per-process disk I/O | unsupported on macOS — absent, not zero |
| Disk busy time / utilization % | unsupported on macOS — host read/write time deltas only (estimate) |
| CPU pressure stall (PSI) | unsupported on macOS (Linux-only) |
| Memory pressure level | no unprivileged API — `pressure_index (derived, heuristic)` instead |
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
| CPU: p90 of hourly avg CPU | 57.8% |  |
| Memory: hours with swap activity > 0 | 33.3% | high → memory-limited signature |
| Memory: total swap activity in/out | 1.41 GiB / 720 MiB |  |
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
| E1 queue delay high + CPU near 100% + E2 faster per job | CPU-limited: more cores (second host) helps more than RAM | CPU p90 57.8%, median queue 37.0 s |
| Compressor growth, swap-in deltas > 0, CPU not saturated, E5 degrades | Memory-limited: more RAM (or fewer resident processes) | compressor growth 4.00 GiB, swap-active hours 33.3% |
| Disk MB/s high during jobs, CPU moderate, large read+write time deltas | Disk contention | peak disk 2.8 MB/s |
| Queue delay concentrated on Docker/DB categories while CPU idle | Shared dependency bottleneck: offload the service or category | see §7 |
| Long-lived ~0 CPU large-RSS processes; high unattributed usage | Idle/abandoned processes: cleanup, not hardware | 1 idle large process groups |
| No signature (all cells similar) | The current limit (8 concurrent runs × 2 xdist workers) may be conservative for stability reasons not visible in metrics | — |
