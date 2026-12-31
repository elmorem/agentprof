"""Collector daemon: the single writer (spec §A.1, §E.3, §H.6).

Each cycle: clock pair + gap/drift check -> transaction 1 (host sample, gap lines, a coverage
row with the gaps) -> spool ingest (a transaction per file) -> process walk and root-process
read (no transaction held) -> transaction 2 (process rows, pytest counts on the host row,
runaways, Docker poll when due, disk watch, the rest of the coverage row) -> settings reload when
config.toml changed (outside any transaction). The host sample goes
first because it matters most when the machine is swapping hard, and the walk is the step most
likely to block then (SPEC §M.11). Prunes every ``prune_every_h`` hours.

Crash-loop guard: start times are recorded in ``collector-starts.json``; 5 starts within
10 minutes make the collector write ``collector.disabled`` and exit 0. The LaunchAgent
uses ``KeepAlive = {SuccessfulExit = false}``, so a clean exit is not restarted and the
collector stays disabled until ``agentprof start`` clears the marker.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import time
from pathlib import Path
from typing import NamedTuple

from agentprof import cleanup_ipc, clock, paths, settings, steward, watchreport
from agentprof import config as config_mod
from agentprof.analysis import incidents
from agentprof.config import Config
from agentprof.ingest import Ingester
from agentprof.notify import notify_macos
from agentprof.sampler.daemonwatch import DaemonWatch
from agentprof.sampler.diskwatch import DiskWatch, read_disk
from agentprof.sampler.docker import DockerSampler
from agentprof.sampler.host import HostSampler
from agentprof.sampler.pileup import LOG_KEYS as PILEUP_LOG_KEYS
from agentprof.sampler.pileup import PileupWatch
from agentprof.sampler.procs import ProcessSampler, active_jobs_from_rows
from agentprof.sampler.runaway import RunawayTracker, psutil_label
from agentprof.sampler.selfmon import SelfMonitor
from agentprof.sampler.sysprocs import SystemProcessSampler
from agentprof.store import Store, open_or_recover

CRASH_WINDOW_S = 600
CRASH_LIMIT = 5
INCIDENT_EVERY_CYCLES = 60  # store closed pressure incidents about every 5 minutes
HEALTH_EVERY_CYCLES = 12  # health findings (watchreport.assess) about once a minute
HEALTH_REBANNER_S = 3600.0  # a finding that cleared and came back: a new banner after an hour


class Note(NamedTuple):
    title: str
    message: str
    send: object  # (title, message) -> None


class AlreadyRunning(RuntimeError):
    pass


class CrashLoopDisabled(RuntimeError):
    pass


def record_start_and_check(now: float | None = None) -> bool:
    """Record a start; return True if the crash-loop limit has been reached."""
    now = now or time.time()
    f = paths.starts_file()
    try:
        starts = json.loads(f.read_text()) if f.exists() else []
    except (OSError, ValueError):
        starts = []
    starts = [s for s in starts if isinstance(s, (int, float)) and now - s < CRASH_WINDOW_S]
    starts.append(now)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(starts))
    except OSError:
        pass
    return len(starts) >= CRASH_LIMIT


def clear_crash_state() -> None:
    for p in (paths.starts_file(), paths.disabled_marker()):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


class Collector:
    def __init__(self, cfg: Config, *, docker: DockerSampler | None = None) -> None:
        self.cfg = cfg
        self.home = paths.home()
        self.home.mkdir(parents=True, exist_ok=True)
        self._lock_fd: int | None = None
        self.store: Store | None = None
        self.stop_requested = False
        c = cfg.collect
        self.host = HostSampler()
        self.procs = ProcessSampler(
            min_cpu_percent=c.interesting.min_cpu_percent,
            min_rss_mb=c.interesting.min_rss_mb,
            uss_every_n=c.uss_every_n,
            idle_every_n=c.idle_every_n,
            store_cmdline=cfg.privacy.store_cmdline,
            redact_patterns=cfg.privacy.redact_patterns,
            budget_s=c.proc_budget_s,
        )
        self.walks_truncated = 0
        self.docker = docker or DockerSampler(
            interval_s=c.docker_interval_s, max_backoff_s=c.docker_max_backoff_s
        )
        self.selfmon = SelfMonitor()
        self.runaway = RunawayTracker(cfg.runaway, label_fn=psutil_label)
        self.watch = DaemonWatch(cfg.watch, floor_mb=c.interesting.min_rss_mb)
        self.pileup = PileupWatch(
            cfg.pileup,
            lambda pid: self.procs.cmdline_of(pid),
            labels=cfg.privacy.argv_level != "none",
        )
        self.notify_fn = notify_macos if cfg.watch.notify else None
        self.pileup_notify_fn = notify_macos if cfg.pileup.notify else None
        self.pending_notes: list[Note] = []
        self.disk = DiskWatch(cfg.disk)
        self.disk_notify_fn = notify_macos if cfg.disk.notify else None
        self.disk_reader = read_disk
        self.launch_cleanup = cleanup_ipc.launch_auto
        self.next_disk_mono = 0
        self.disk_read_failures = 0
        self._host_fail_logged: dict[str, int] = {}  # metric -> failure count last logged
        self._pending_cleanup: tuple[str, str] | None = None  # (level, run id) to launch
        self._pending_state: dict | None = None  # cleanup-state.json to write after commit
        self._inbox_done: list[tuple[Path, bool]] = []  # (file, unreadable) to remove
        self._deferred_logs: list[tuple[str, str, dict]] = []  # logged in the next transaction
        self._last_launch: tuple[float, str] | None = None  # in-memory floor (mono s, level)
        self.cleanup_status: dict = {}
        self.sysprocs = SystemProcessSampler(
            interval_s=c.system_interval_s,
            min_store_mb=c.interesting.min_rss_mb,
            escalate_gb=c.system_escalate_gb,
            escalate_names=self.watch.escalate_bytes(),
        )
        self.drift = clock.DriftDetector(interval_s=min(c.host_interval_s, c.proc_interval_s))
        self.next_proc_mono = 0
        self.last_prune_mono = 0
        self.cycles = 0
        self.started_utc = clock.utc_now()
        self.last_sample_utc: str | None = None
        # config.toml as of the last (re)load: (mtime_ns, size) or None when absent
        self._settings_sig = _file_sig(paths.config_path())
        self.settings_status: dict = {"error": None, "after_restart": [], "problems": []}
        self.settings_notify_fn = notify_macos
        # Reads self.cfg.steward on every step: [steward] is a live section.
        self.steward = steward.Steward(lambda: self.cfg.steward)
        self._cycle_gap = False  # this cycle followed a sampling gap (for the steward)
        self.health_findings: list[dict] = []  # open findings, for the status file
        self._health_banner_at: dict[str, float] = {}  # finding key -> when its banner went out
        self.health_notify_fn = notify_macos
        self.steward_notify_fn = notify_macos

    # ------------------------------------------------------------------ lifecycle
    def acquire_lock(self) -> None:
        fd = os.open(paths.lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise AlreadyRunning("another agentprof collector is running") from exc
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd

    def open(self) -> None:
        store, warning = open_or_recover(paths.db_path())
        self.store = store
        self.ingester = Ingester(
            store, paths.spool_dir(), redact_patterns=self.cfg.privacy.redact_patterns
        )
        if warning:
            store.log("warn", "service", warning)
            rebuilt = self.ingester.rebuild_from_archive()
            store.log("info", "service", "rebuilt jobs from archived spool", {"files": rebuilt})
        store.log("info", "service", "collector started", {"pid": os.getpid()})
        self._settings_at_start()
        try:
            since = clock.utc_from_epoch(time.time() - steward.DAY_S)
            self.steward.load_history([
                {"name": r["name"], "mode": r["mode"], "target": r["target"],
                 "outcome": r["outcome"], "run_id": r["run_id"],
                 "epoch": clock.parse_utc(r["ts_utc"]),
                 "reason": json.loads(r["reason_json"] or "{}")}
                for r in store.actions_since(since)
            ])  # fmt: skip
        except Exception as exc:
            store.log(
                "error", "steward", "could not load action history", {"error": repr(exc)[:200]}
            )
        try:
            done = incidents.backfill_once(store, self.cfg)
            if done is not None:
                store.log("info", "incidents", "backfilled incidents and runaways", done)
        except Exception as exc:
            store.log("error", "incidents", "backfill failed", {"error": repr(exc)[:200]})

    def close(self) -> None:
        if self.store is not None:
            try:
                self.store.log("info", "service", "collector stopped")
            except Exception:
                pass
            self.store.close()
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except OSError:
                pass

    def install_signal_handlers(self) -> None:
        def _stop(_signum, _frame):
            self.stop_requested = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGHUP, _stop)

    # ------------------------------------------------------------------ main loop
    def run(self, *, duration_s: float | None = None, max_cycles: int | None = None) -> int:
        interval = self.cfg.collect.host_interval_s
        deadline = clock.mono_now() + int(duration_s * 1e9) if duration_s else None
        while not self.stop_requested:
            t0 = clock.mono_now()
            self.cycle()
            if max_cycles is not None and self.cycles >= max_cycles:
                break
            if deadline is not None and clock.mono_now() >= deadline:
                break
            next_t = t0 + int(interval * 1e9)
            while not self.stop_requested:
                remaining = (next_t - clock.mono_now()) / 1e9
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.5))
        return 0

    def cycle(self) -> None:
        assert self.store is not None
        store = self.store
        pair = clock.ClockPair.now()
        t_start = clock.mono_now()
        self.cycles += 1
        gaps = self.drift.check(pair)
        self._cycle_gap = bool(gaps)
        cov: dict = {"ts_utc": pair.ts_utc, "mono_ns": pair.mono_ns}

        # Transaction 1: the host sample, gap lines and a coverage row holding the gaps, before
        # anything that can block on a swapping machine. Transaction 2 completes the coverage
        # row; one left with cycle_ms NULL marks a cycle that did not finish.
        host_row: dict | None = None
        host_row_id = cov_id = 0
        try:
            store.begin()
            for g in gaps:
                store.log(
                    "info" if g["kind"] == "gap" else "warn",
                    "service",
                    "sampling gap" if g["kind"] == "gap" else "clock_adjustment",
                    g,
                )
            row = self.host.sample(pair.ts_utc, pair.mono_ns, store.host_id)
            host_row_id = store.insert_host_sample(row)
            cov["gaps_json"] = json.dumps(gaps) if gaps else None
            cov_id = store.insert_coverage(cov)
            store.commit()
            host_row = row
            self.last_sample_utc = pair.ts_utc
        except Exception as exc:
            store.rollback()
            self.selfmon.fail("cycle")
            try:
                store.log("error", "service", "host sample failed", {"error": repr(exc)[:300]})
            except Exception:
                pass

        # Between the transactions: each spool file is ingested in its own transaction.
        # Before the walk, so jobs that started in the last interval are attributable now.
        self.ingester.scan()

        if host_row is not None:
            self._finish_cycle(pair, t_start, host_row, host_row_id, cov_id, cov)
        if self.cycles % INCIDENT_EVERY_CYCLES == 0:
            try:
                incidents.materialize(store, self.cfg)
            except Exception as exc:
                store.log("error", "incidents", "materialize failed", {"error": repr(exc)[:200]})
        self._maybe_prune(pair.mono_ns)
        self._maybe_reload_settings()
        self._write_status(cov)

    def _read_processes(self, pair, host_row: dict) -> tuple:
        """The process walk and the root-process read, taken before transaction 2 opens so a
        slow walk does not hold the database write lock. Returns ``(pst, rows, sys, error,
        proc_ms)``: ``sys`` is None when not due, else ``(rows, recs, ok)``."""
        assert self.store is not None
        host_id, boot_id = self.store.host_id, host_row["boot_id"]
        try:
            jobs = active_jobs_from_rows(self.store.active_jobs())
            t_proc = clock.mono_now()
            rows, pst = self.procs.sample(pair.ts_utc, pair.mono_ns, host_id, boot_id, jobs)
            proc_ms = int((clock.mono_now() - t_proc) / 1e6)
        except Exception as exc:
            return None, [], None, exc, None
        sys_result = None
        if self.sysprocs.due(pair.mono_ns):
            failures_before = self.sysprocs.failures
            pressure = (host_row.get("os_pressure_level") or 0) >= 2
            try:
                srows, recs = self.sysprocs.sample(
                    pair.ts_utc,
                    pair.mono_ns,
                    clock.parse_utc(pair.ts_utc),
                    host_id,
                    boot_id,
                    pressure=pressure,
                )
                # The sampler returns nothing (rather than raising) when ps fails; an empty
                # sample then would look like every watched daemon vanished.
                sys_result = (srows, recs, self.sysprocs.failures == failures_before)
            except Exception as exc:
                sys_result = ([], [], exc)
        return pst, rows, sys_result, None, proc_ms

    def _finish_cycle(
        self, pair, t_start: int, host_row: dict, host_row_id: int, cov_id: int, cov: dict
    ) -> None:
        assert self.store is not None
        store = self.store
        boot_id = host_row["boot_id"]
        read = None
        if pair.mono_ns >= self.next_proc_mono:
            self.next_proc_mono = pair.mono_ns + int(self.cfg.collect.proc_interval_s * 1e9)
            read = self._read_processes(pair, host_row)
        try:
            store.begin()
            proc_rows: list[dict] = []
            if read is not None:
                pst, rows, sys_result, error, proc_ms = read
                if error is not None:
                    self.selfmon.fail("procs")
                    store.log(
                        "error", "procs", "process sampling failed", {"error": repr(error)[:200]}
                    )
                else:
                    proc_rows = rows
                    cov["proc_ms"] = proc_ms
                    partial = pst.truncated_phase == "walk"
                    # A partial process list undercounts: absent, never a misleading low value.
                    if not partial:
                        store.set_host_pytest(host_row_id, pst.pytest_runs, pst.pytest_workers)
                    if pst.truncated:
                        cov["procs_truncated"] = pst.truncated_phase
                        self._log_truncated_walk(pst)
                    sys_recs = self._record_system(pair.ts_utc, sys_result, proc_rows)
                    if not partial:
                        # Groups whose members were not reached would look ended or split.
                        self._observe_runaways(pair.ts_utc, boot_id, pst, sys_recs)
                    # A partial walk undercounts: it may still raise a pile-up, never clear one.
                    self._watch_pileups(pair, pst, partial=partial)
                    cov.update(
                        n_procs_seen=pst.n_seen,
                        n_procs_interesting=pst.n_interesting,
                        uss_attempted=pst.uss_attempted,
                        uss_success=pst.uss_success,
                    )

            store.insert_process_samples(proc_rows)

            if not self.cfg.collect.docker_enabled:
                cov["docker_skipped"] = "disabled"
            elif not self.docker.due(pair.mono_ns):
                cov["docker_skipped"] = "backoff" if self.docker.failures else "not_due"
            else:
                t_dock = clock.mono_now()
                rows = self.docker.sample(pair.ts_utc, pair.mono_ns, store.host_id)
                cov["docker_ms"] = int((clock.mono_now() - t_dock) / 1e6)
                cov["docker_ok"] = 1 if rows is not None else 0
                if rows:
                    store.insert_container_samples(rows)
                for old, new, reason in self.docker.transitions:
                    store.log(
                        "warn" if new == "unavailable" and old == "ok" else "info",
                        "docker",
                        f"docker {old} -> {new}",
                        {"reason": reason, "next_poll_s": self.docker.current_interval()},
                    )
                self.docker.transitions.clear()

            for comp, n in self.host.failures.items():
                # The counts are cumulative: log when one reaches a milestone, not every cycle after.
                if n in (1, 10, 100, 1000) and self._host_fail_logged.get(comp) != n:
                    self._host_fail_logged[comp] = n
                    store.log("warn", "host", "metric unavailable", {"metric": comp, "count": n})
            self._watch_disk(pair)
            cpu, rss = self.selfmon.measure()
            cov.update(
                cycle_ms=int((clock.mono_now() - t_start) / 1e6),
                self_cpu_percent_since_start=cpu,
                self_rss_u64=rss,
            )
            store.update_coverage(cov_id, cov)
            store.commit()
            self.watch.commit()
            self.pileup.commit()
            self.disk.commit()
            self._deferred_logs.clear()
            self._send_notes()
            self._after_disk_commit()
            self._steward_step(host_row)
        except Exception as exc:
            store.rollback()
            self.watch.rollback()
            self.pileup.rollback()
            self.disk.rollback()
            self.pending_notes.clear()
            self._pending_cleanup = None
            self._pending_state = None
            self._inbox_done.clear()
            self.selfmon.fail("cycle")
            try:
                store.log("error", "service", "cycle failed", {"error": repr(exc)[:300]})
            except Exception:
                pass

    def _log_truncated_walk(self, pst) -> None:
        """A process walk hit its time budget; every cut is in collection_coverage, and the
        log gets a line at the 1st, 10th, 100th and 1000th."""
        assert self.store is not None
        self.walks_truncated += 1
        n = self.walks_truncated
        if n in (1, 10, 100, 1000):
            self.store.log(
                "warn",
                "procs",
                "process walk cut short at its time budget",
                {"count": n, "budget_s": self.cfg.collect.proc_budget_s,
                 "phase": pst.truncated_phase, "seen": pst.n_seen, "stored": pst.n_stored},
            )  # fmt: skip

    def _record_system(self, ts_utc: str, sys_result, proc_rows: list[dict]) -> list:
        """Store and watch the root-process read taken by :meth:`_read_processes`; runs inside
        transaction 2. Rows are appended to proc_rows; returns records for runaway tracking."""
        if sys_result is None:
            return []
        rows, recs, ok = sys_result
        if isinstance(ok, Exception):
            self.selfmon.fail("sysprocs")
            assert self.store is not None
            self.store.log(
                "error", "sysprocs", "system process sampling failed", {"error": repr(ok)[:200]}
            )
            return []
        proc_rows.extend(rows)
        if ok:
            self._watch_daemons(ts_utc, recs)
        return recs

    def _watch_daemons(self, ts_utc: str, recs) -> None:
        """Warning lines for named daemons; runs inside the cycle transaction."""
        assert self.store is not None
        try:
            for e in self.watch.observe(ts_utc, recs):
                self.store.log(
                    "info" if e["kind"] == "clear" else "warn",
                    "watch",
                    e["log_message"],
                    {
                        k: e[k]
                        for k in (
                            "kind",
                            "name",
                            "pid",
                            "ctime_ns",
                            "size_u64",
                            "warn_u64",
                            "since_utc",
                        )
                    },
                )
                if e["kind"] != "clear" and self.notify_fn is not None:
                    self.pending_notes.append(Note(e["title"], e["message"], self.notify_fn))
        except Exception as exc:
            self.selfmon.fail("watch")
            self.store.log("error", "watch", "daemon watch failed", {"error": repr(exc)[:200]})

    def _watch_pileups(self, pair, pst, *, partial: bool = False) -> None:
        """Many copies of one program; runs inside the cycle transaction."""
        assert self.store is not None
        if not self.cfg.pileup.enabled:
            return
        try:
            for e in self.pileup.observe(
                pair.ts_utc, pair.mono_ns / 1e9, pst.procs, partial=partial
            ):
                self.store.log(
                    "info" if e["kind"] == "clear" else "warn",
                    "pileup",
                    e["log_message"],
                    {k: e[k] for k in PILEUP_LOG_KEYS},
                )
                if e["kind"] != "clear" and self.pileup_notify_fn is not None:
                    self.pending_notes.append(Note(e["title"], e["message"], self.pileup_notify_fn))
        except Exception as exc:
            self.pileup.rollback()  # no half-updated alert state without its events
            self.selfmon.fail("pileup")
            self.store.log("error", "pileup", "pile-up watch failed", {"error": repr(exc)[:200]})

    def _watch_disk(self, pair) -> None:
        """Free-space lines, cleanup results and the launch decision; runs inside the cycle
        transaction. Results and the reading are guarded separately, so a bad summary file can
        never stop the disk from being watched."""
        assert self.store is not None
        for level, msg, detail in self._deferred_logs:
            self.store.log(level, "disk", msg, detail)
        if not self.cfg.disk.enabled or pair.mono_ns < self.next_disk_mono:
            return
        self.next_disk_mono = pair.mono_ns + int(self.cfg.disk.interval_s * 1e9)
        state = cleanup_ipc.load_state()
        try:
            self._log_cleanup_results(state)
        except Exception as exc:
            self.selfmon.fail("disk")
            self.store.log("error", "disk", "cleanup results failed", {"error": repr(exc)[:200]})
        try:
            reading = self.disk_reader(self.cfg.disk.path)
        except Exception as exc:
            self.selfmon.fail("disk")
            self.disk_read_failures += 1
            if self.disk_read_failures in (1, 10, 100, 1000):
                self.store.log(
                    "error",
                    "disk",
                    "disk read failed",
                    {"path": self.cfg.disk.path, "count": self.disk_read_failures,
                     "error": repr(exc)[:200]},
                )  # fmt: skip
            return
        self.disk_read_failures = 0
        try:
            self._observe_disk(pair, reading, state)
        except Exception as exc:
            self.selfmon.fail("disk")
            self.store.log("error", "disk", "disk watch failed", {"error": repr(exc)[:200]})

    def _log_cleanup_results(self, state: dict) -> None:
        assert self.store is not None
        cleanup_ipc.tidy_inbox()
        seen_ids = set()
        for f, summary in cleanup_ipc.read_inbox():
            if summary is None:
                self.store.log("warn", "disk", "unreadable cleanup summary", {"file": f.name})
                self._inbox_done.append((f, True))
                continue
            seen_ids.add(summary.get("id"))
            self.store.log(
                "warn" if summary.get("error") else "info",
                "disk",
                "cleanup finished",
                _cleanup_detail(summary),
            )
            self._inbox_done.append((f, False))
        run_id = state.get("run_id")
        if not run_id or state.get("reported"):
            return
        if run_id in seen_ids:
            self._pending_state = {**state, "reported": True}
            return
        started = state.get("last_start_epoch")
        if (
            isinstance(started, (int, float))
            and time.time() - started > 120
            and not cleanup_ipc.cleanup_running()
        ):
            self.store.log("warn", "disk", "cleanup ended without summary", {"id": run_id})
            self._pending_state = {**state, "reported": True}

    def _observe_disk(self, pair, reading, state: dict) -> None:
        assert self.store is not None
        for e in self.disk.observe(pair.ts_utc, reading):
            self.store.log(
                "info" if e["kind"] == "clear" else "warn",
                "disk",
                e["log_message"],
                {k: e[k] for k in ("kind", "from_level", "level", "free_u64", "total_u64",
                                   "line_u64")},
            )  # fmt: skip
            if e["kind"] == "worse" and self.disk_notify_fn is not None:
                self.pending_notes.append(Note(e["title"], e["message"], self.disk_notify_fn))
            if e["kind"] == "clear":
                # A fresh drop later should clean at once, not wait out an old cooldown.
                self._last_launch = None
                if state.get("last_level"):
                    base = self._pending_state or state
                    self._pending_state = {**base, "last_level": None, "last_start_epoch": None}
        level = self.disk.level
        running = cleanup_ipc.cleanup_running()
        self.cleanup_status = {
            "running": running,
            "last_start_epoch": state.get("last_start_epoch"),
            "last_level": state.get("last_level"),
        }
        if level not in ("clean", "urgent") or running:
            return
        if not cleanup_ipc.should_launch(self.cfg.disk, level, state, time.time()):
            return
        if self._last_launch is not None:  # the state file may not be writable (full disk)
            mono_s, last_level = self._last_launch
            worse = cleanup_ipc.LEVELS.index(level) > cleanup_ipc.LEVELS.index(last_level)
            if not worse and clock.mono_now() / 1e9 - mono_s < self.cfg.disk.cooldown_h * 3600:
                return
        run_id = cleanup_ipc.new_run_id()
        self.store.log("info", "disk", "cleanup starting", {"level": level, "id": run_id})
        self._pending_cleanup = (level, run_id)

    def _after_disk_commit(self) -> None:
        """Side effects of a committed disk check: remove logged summaries, save state, start
        a cleanup. Failures here are logged in the next transaction."""
        done, self._inbox_done = self._inbox_done, []
        for f, bad in done:
            try:
                if bad:
                    f.replace(f.with_suffix(".bad"))
                else:
                    f.unlink()
            except OSError:
                pass
        state, self._pending_state = self._pending_state, None
        pending, self._pending_cleanup = self._pending_cleanup, None
        if pending is not None:
            level, run_id = pending
            state = {"last_start_epoch": time.time(), "last_level": level, "run_id": run_id,
                     "reported": False}  # fmt: skip
        if state is not None:
            cleanup_ipc.save_state(state)  # before launching: a crash must not launch twice
        if pending is None:
            return
        self._last_launch = (clock.mono_now() / 1e9, level)
        try:
            self.launch_cleanup(level, run_id)
        except Exception as exc:
            self.selfmon.fail("cleanup")
            self._deferred_logs.append(
                ("error", "cleanup launch failed", {"id": run_id, "error": repr(exc)[:200]})
            )

    def _send_notes(self) -> None:
        """Banners go out only after the events they announce are committed."""
        notes, self.pending_notes = self.pending_notes, []
        for note in notes:
            try:
                note.send(note.title, note.message)  # type: ignore[operator]
            except Exception:
                self.selfmon.fail("notify")

    def _observe_runaways(self, ts_utc: str, boot_id: int, pst, sys_recs=()) -> None:
        """Runs inside the cycle transaction; a failure never costs the sample."""
        assert self.store is not None
        try:
            rows, new = self.runaway.observe(
                ts_utc, clock.parse_utc(ts_utc), boot_id, [*pst.procs, *sys_recs], pst.pytest_pids
            )
            self.store.upsert_runaways(rows)
            for r in new:
                self.store.log(
                    "warn",
                    "runaway",
                    f"runaway {r['kind']}: {r['name']} group reached "
                    f"{r['peak_footprint_u64'] / 1024**3:.1f} GiB",
                    {
                        "kind": r["kind"],
                        "root_pid": r["root_pid"],
                        "is_pytest": r["is_pytest"],
                        "label": r["label"],
                        "procs": r["max_procs"],
                    },
                )
        except Exception as exc:
            self.selfmon.fail("runaway")
            self.store.log(
                "error", "runaway", "runaway tracking failed", {"error": repr(exc)[:200]}
            )

    def _maybe_prune(self, mono_ns: int) -> None:
        req = paths.home() / "prune.request"
        if req.exists():
            # `agentprof prune` while we hold the writer lock: honour it here.
            try:
                mode = req.read_text().strip()
                req.unlink()
            except OSError:
                mode = "debounced"
            debounced = self.last_prune_mono and mono_ns - self.last_prune_mono < 3600 * 1e9
            if mode == "now" or not debounced:
                self.last_prune_mono = mono_ns
                prune(self.store, self.cfg, ingester=self.ingester)
            return
        every = self.cfg.storage.prune_every_h * 3600 * 1e9
        if self.last_prune_mono and mono_ns - self.last_prune_mono < every:
            return
        if not self.last_prune_mono:
            self.last_prune_mono = mono_ns  # first prune one period after start
            return
        self.last_prune_mono = mono_ns
        prune(self.store, self.cfg, ingester=self.ingester)

    def _steward_step(self, host_row: dict) -> None:
        """Steward actions, after the cycle committed. ``step`` is cheap: commands run on the
        steward's worker thread and their results are recorded here in a later cycle, each
        decision in its own transaction. A failure here never costs the cycle's sample."""
        assert self.store is not None
        observed = self.watch.last_observed
        try:
            decisions = self.steward.step(
                steward.StepContext(
                    pressure_level=host_row.get("os_pressure_level"),
                    compressor_bytes=host_row.get("compressor_bytes_u64"),
                    daemons=self.watch.snapshot(),
                    daemons_age_s=None if observed is None else time.monotonic() - observed,
                    gap=self._cycle_gap,
                )
            )
        except Exception as exc:
            self.selfmon.fail("steward")
            self.store.log("error", "steward", "steward step failed", {"error": repr(exc)[:300]})
            return
        errors, self.steward.errors = self.steward.errors, []
        for err in errors:
            self.selfmon.fail("steward")
            self.store.log("error", "steward", "steward job failed", {"error": err})
        for d in decisions:
            try:
                self.store.begin()
                row = {k: v for k, v in d.__dict__.items() if k != "note"}
                self.store.insert_action({"ts_utc": clock.utc_now(), **row})
                self.store.log(
                    "warn" if d.outcome in ("failed", "not-verified", "needs-you") else "info",
                    "steward",
                    f"{d.name}: {d.outcome}",
                    {"mode": d.mode, "target": d.target, "run_id": d.run_id,
                     "reason": d.reason, "result": d.result},
                )  # fmt: skip
                self.store.commit()
            except Exception as exc:
                self.store.rollback()
                self.selfmon.fail("steward")
                self.store.log("error", "steward", "could not record action",
                               {"name": d.name, "error": repr(exc)[:200]})  # fmt: skip
            if d.note and self.cfg.steward.notify:
                try:
                    self.steward_notify_fn(*d.note)
                except Exception:
                    self.selfmon.fail("notify")

    def _settings_at_start(self) -> None:
        """Report the settings file's state at start and write guards.env. A file that does not
        parse means the collector runs on defaults (``cli`` loads it with ``load_safe``)."""
        assert self.store is not None
        data, error = settings.read_toml(paths.config_path())
        if error:
            self._settings_broken(error)
        else:
            self.settings_status["problems"] = settings.check_data(data)[:20] if data else []
            if self.settings_status["problems"]:
                self.store.log("warn", "settings", "settings file has problems",
                               {"problems": self.settings_status["problems"]})  # fmt: skip
        self._write_guards_env(first=True)

    def _settings_broken(self, error: str) -> None:
        assert self.store is not None
        self.settings_status["error"] = error[:300]
        self.store.log(
            "error",
            "settings",
            "settings file not loaded; keeping the last good settings",
            {"error": error[:300]},
        )
        try:
            self.settings_notify_fn(
                "agentprof settings not loaded",
                "config.toml has an error; the last good settings stay in force. "
                "Run `agentprof settings check`.",
            )
        except Exception:
            self.selfmon.fail("notify")

    def _write_guards_env(self, *, first: bool = False) -> str:
        """Write guards.env; log the outcome, and at start any limit that differs from the
        guards' built-in defaults (a stale [limiter] value now sets pytest-guard's limit)."""
        assert self.store is not None
        result = settings.write_guards_env(self.cfg)
        self.settings_status["guards_env"] = result
        if result == "error":
            self.selfmon.fail("settings")
            self.store.log("error", "settings", "could not write guards.env",
                           {"path": str(settings.guards_env_path())})  # fmt: skip
        elif first:
            differ = settings.guards_differing_from_defaults(self.cfg)
            self.store.log(
                "warn" if differ else "info",
                "settings",
                "guard limits" + (" differ from the guards' defaults" if differ else ""),
                {"guards_env": result, "differ": {k: list(v) for k, v in differ.items()}},
            )
        return result

    def _maybe_reload_settings(self) -> None:
        """Reload config.toml when it changed. Sections in ``settings.LIVE_SECTIONS`` apply at
        once (and guards.env is rewritten); changes elsewhere are listed as waiting for a
        restart. A file that does not parse is refused: the last good settings stay in force,
        and the log, the status file and one banner per broken version say so. A deleted file
        means the defaults. Never raises: a reload failure costs the reload, not the cycle.

        Live sections are swapped as whole objects, so code that uses one must read it through
        ``self.cfg.<section>`` each time, never keep a reference from start-up."""
        assert self.store is not None
        path = paths.config_path()
        sig = _file_sig(path)
        if sig == self._settings_sig:
            return
        self._settings_sig = sig
        try:
            data, error = settings.read_toml(path)
            if error:
                self._settings_broken(error)
                return
            new = config_mod.from_data(data, str(path) if data is not None else None)
            problems = settings.check_data(data) if data else []
            old = settings.flat(self.cfg)
            fresh = settings.flat(new)
            # Non-live sections of self.cfg still hold the values the collector started with,
            # so this lists every change waiting for a restart, and drops one that was reverted.
            changed = sorted(k for k in fresh if not settings.same(old[k], fresh[k]))
            applied = [k for k in changed if k.split(".", 1)[0] in settings.LIVE_SECTIONS]
            after_restart = [k for k in changed if k not in applied]
            for section in settings.LIVE_SECTIONS:
                setattr(self.cfg, section, getattr(new, section))
            self.settings_status = {
                "error": None,
                "loaded_utc": clock.utc_now(),
                "after_restart": after_restart,
                "problems": problems[:20],
            }
            result = self._write_guards_env()
            self.store.log(
                "warn" if problems else "info",
                "settings",
                "settings file removed; defaults in force" if data is None else "settings reloaded",
                {"applied": applied, "after_restart": after_restart, "problems": problems[:20],
                 "guards_env": result},
            )  # fmt: skip
        except Exception as exc:
            self.selfmon.fail("settings")
            self.settings_status["error"] = f"reload failed: {exc!r}"[:300]
            try:
                self.store.log("error", "settings", "settings reload failed",
                               {"error": repr(exc)[:300]})  # fmt: skip
            except Exception:
                pass

    def _write_status(self, cov: dict) -> None:
        status = {
            "pid": os.getpid(),
            "started_utc": self.started_utc,
            "last_sample_utc": self.last_sample_utc,
            "cycles": self.cycles,
            "docker_state": self.docker.state,
            "docker_last_error": self.docker.last_error,
            "docker_next_poll_s": self.docker.current_interval(),
            "self_cpu_percent": cov.get("self_cpu_percent_since_start"),
            "self_rss_u64": cov.get("self_rss_u64"),
            "last_cycle_ms": cov.get("cycle_ms"),
            "watch": self.watch.snapshot(),
            "pileups": self.pileup.snapshot(),
            "settings": self.settings_status,
            "steward": self.steward.snapshot(),
            "attention": self.health_findings,
            "disk": (
                {
                    **self.disk.snapshot(),
                    "worktrees_configured": bool(self.cfg.disk.worktree_roots),
                    "cleanup": self.cleanup_status,
                }
                if self.cfg.disk.enabled
                else None
            ),
        }
        if self.cycles % HEALTH_EVERY_CYCLES == 0:
            self._assess_health(status)
            status["attention"] = self.health_findings
        tmp = paths.status_file().with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(status))
            tmp.replace(paths.status_file())
        except OSError:
            pass

    def _assess_health(self, status: dict) -> None:
        """Cheap health findings (watchreport.assess) over the last 30 minutes. A new finding
        is logged and announced once; one that cleared is logged. Never raises."""
        assert self.store is not None
        try:
            _, found = watchreport.assess(self.cfg, self.store, status, time.time() - 1800)
        except Exception as exc:
            self.selfmon.fail("health")
            try:
                self.store.log("error", "health", "health check failed", {"error": repr(exc)[:200]})
            except Exception:
                pass
            return
        before = {f["key"] for f in self.health_findings}
        now = time.time()
        for f in found:
            if f.key in before:
                continue
            self.store.log("warn", "health", "finding", {"key": f.key, "message": f.message})
            if not self.cfg.health.banners:
                continue
            if now - self._health_banner_at.get(f.key, -1e18) < HEALTH_REBANNER_S:
                continue  # came back soon after clearing: logged, no second banner
            self._health_banner_at[f.key] = now
            try:
                self.health_notify_fn("agentprof: needs attention", f.message)
            except Exception:
                self.selfmon.fail("notify")
        keys = {f.key for f in found}
        for key in sorted(before - keys):
            self.store.log("info", "health", "cleared", {"key": key})
        self.health_findings = [{"key": f.key, "message": f.message} for f in found]


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _cleanup_detail(summary: dict) -> dict:
    """The parts of a cleanup summary worth keeping in the log; tolerant of odd content."""
    steps = summary.get("steps")
    steps = steps if isinstance(steps, list) else []
    cands = summary.get("worktree_candidates")
    return {
        "id": summary.get("id"),
        "level": summary.get("level"),
        "started_utc": summary.get("started_utc"),
        "finished_utc": summary.get("finished_utc"),
        "freed_u64": summary.get("freed_u64"),
        "free_after_u64": summary.get("free_after_u64"),
        "steps": {s.get("name"): s.get("status") for s in steps if isinstance(s, dict)},
        "worktree_candidates": len(cands) if isinstance(cands, list) else 0,
        "error": summary.get("error"),
    }


def prune(store: Store, cfg: Config, *, ingester: Ingester | None = None) -> dict:
    s = cfg.storage
    stats = store.prune(
        retention_days_samples=s.retention_days_samples,
        retention_days_jobs=s.retention_days_jobs,
        retention_days_log=s.retention_days_log,
        max_db_mb=s.max_db_mb,
        vacuum=True,
    )
    if ingester is not None:
        stats["spool_dirs_removed"] = ingester.cleanup_archive(s.spool_keep_days)
    try:
        from agentprof import backoff

        stats["backoff_files_removed"] = backoff.prune()
    except Exception:
        pass  # leftover back-off files are harmless; never fail the prune for them
    store.log("info", "service", "prune complete", stats)
    return stats


def run_collector(
    cfg: Config, *, duration_s: float | None = None, max_cycles: int | None = None
) -> int:
    """Entry point used by the LaunchAgent and `agentprof start --foreground`."""
    paths.home().mkdir(parents=True, exist_ok=True)
    if paths.disabled_marker().exists():
        print("agentprof collector is disabled after a crash loop; run `agentprof start`.")
        return 0
    if record_start_and_check():
        paths.disabled_marker().write_text(clock.utc_now())
        print("agentprof collector: 5 starts within 10 minutes; disabling itself.")
        return 0
    col = Collector(cfg)
    try:
        col.acquire_lock()
    except AlreadyRunning as exc:
        print(f"agentprof: {exc}")
        return 0
    col.install_signal_handlers()
    try:
        col.open()
        return col.run(duration_s=duration_s, max_cycles=max_cycles)
    finally:
        col.close()
        # A clean run of more than the crash window is not part of a crash loop.
        if time.time() - _parse_start(col.started_utc) > CRASH_WINDOW_S:
            try:
                paths.starts_file().unlink()
            except FileNotFoundError:
                pass


def _parse_start(ts: str) -> float:
    try:
        return clock.parse_utc(ts)
    except Exception:
        return time.time()


def spool_backlog(spool_dir: Path | None = None) -> int:
    d = spool_dir or paths.spool_dir()
    if not d.exists():
        return 0
    return sum(1 for p in d.iterdir() if p.is_file() and p.suffix == ".jsonl")
