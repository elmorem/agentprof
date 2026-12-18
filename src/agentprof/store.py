"""SQLite store (spec §D.1): open, migrate, write (daemon only), prune, recover.

* The collector daemon is the only writer. ``Store.open_readonly`` is used by the CLI
  (``report``/``export``/``status``) via ``file:...?mode=ro``.
* ``journal_mode=WAL``, ``synchronous=NORMAL``, ``busy_timeout=5000``.
* Migrations live in ``agentprof/migrations/NNN_*.sql`` and are applied in order
  according to ``PRAGMA user_version``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path

from agentprof import clock
from agentprof.redact import hash_value

_MIGRATION_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
_SAMPLE_TABLES = ("process_sample", "host_sample", "container_sample", "collection_coverage")

HOST_SAMPLE_COLUMNS = (
    "ts_utc",
    "mono_ns",
    "seq",
    "host_id",
    "boot_id",
    "cpu_percent",
    "cpu_percent_max_core",
    "load1",
    "load5",
    "load15",
    "mem_total_u64",
    "mem_available_u64",
    "mem_free_u64",
    "mem_active_u64",
    "mem_inactive_u64",
    "mem_wired_u64",
    "swap_total_u64",
    "swap_used_u64",
    "swapin_bytes_cum_u64",
    "swapout_bytes_cum_u64",
    "compressor_bytes_u64",
    "compress_cum_u64",
    "decompress_cum_u64",
    "pagein_cum_u64",
    "pageout_cum_u64",
    "disk_read_bytes_cum_u64",
    "disk_write_bytes_cum_u64",
    "disk_read_ms_cum_u64",
    "disk_write_ms_cum_u64",
    "disk_busy_available",
    "pressure_index",
    "pressure_source",
    "os_pressure_level",
    "pytest_runs",
    "pytest_workers",
)

PROCESS_SAMPLE_COLUMNS = (
    "ts_utc",
    "mono_ns",
    "host_id",
    "boot_id",
    "pid",
    "ctime_mono_ns",
    "ppid",
    "pgid",
    "name",
    "exe_hash",
    "cmdline_redacted",
    "state",
    "cpu_user_s",
    "cpu_system_s",
    "rss_u64",
    "vms_u64",
    "uss_u64",
    "uss_sampled",
    "num_threads",
    "job_id",
    "attribution",
    "phys_footprint_u64",
)

CONTAINER_SAMPLE_COLUMNS = (
    "ts_utc",
    "mono_ns",
    "host_id",
    "container_id",
    "container_name",
    "image",
    "cpu_percent",
    "cpu_cum_ns_u64",
    "mem_usage_u64",
    "mem_limit_u64",
    "pids",
    "net_rx_bytes_cum_u64",
    "net_tx_bytes_cum_u64",
    "blk_read_bytes_cum_u64",
    "blk_write_bytes_cum_u64",
)

COVERAGE_COLUMNS = (
    "ts_utc",
    "mono_ns",
    "cycle_ms",
    "n_procs_seen",
    "n_procs_interesting",
    "uss_success",
    "uss_attempted",
    "docker_ok",
    "docker_skipped",
    "self_cpu_percent_since_start",
    "self_rss_u64",
    "gaps_json",
    "proc_ms",
    "docker_ms",
    "procs_truncated",
)


def _insert_sql(table: str, columns: tuple[str, ...]) -> str:
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})"


RUNAWAY_COLUMNS = (
    "host_id",
    "boot_id",
    "root_pid",
    "root_ctime_ns",
    "name",
    "kind",
    "is_pytest",
    "label",
    "cwd_hash",
    "first_seen_ts",
    "flagged_ts",
    "peak_ts",
    "last_seen_ts",
    "start_footprint_u64",
    "peak_footprint_u64",
    "last_footprint_u64",
    "max_procs",
    "max_threads",
    "source",
)

_RUNAWAY_UPSERT = (
    _insert_sql("runaway", RUNAWAY_COLUMNS)
    + """ ON CONFLICT(host_id, root_pid, root_ctime_ns) DO UPDATE SET
  start_footprint_u64 = CASE WHEN excluded.first_seen_ts < runaway.first_seen_ts
                             THEN excluded.start_footprint_u64 ELSE runaway.start_footprint_u64 END,
  first_seen_ts = MIN(runaway.first_seen_ts, excluded.first_seen_ts),
  flagged_ts = MIN(runaway.flagged_ts, excluded.flagged_ts),
  peak_ts = CASE WHEN excluded.peak_footprint_u64 > runaway.peak_footprint_u64
                 THEN excluded.peak_ts ELSE runaway.peak_ts END,
  peak_footprint_u64 = MAX(runaway.peak_footprint_u64, excluded.peak_footprint_u64),
  last_seen_ts = MAX(runaway.last_seen_ts, excluded.last_seen_ts),
  last_footprint_u64 = CASE WHEN excluded.last_seen_ts >= runaway.last_seen_ts
                            THEN excluded.last_footprint_u64 ELSE runaway.last_footprint_u64 END,
  max_procs = MAX(runaway.max_procs, excluded.max_procs),
  max_threads = MAX(runaway.max_threads, excluded.max_threads),
  is_pytest = COALESCE(MAX(runaway.is_pytest, excluded.is_pytest), runaway.is_pytest,
                       excluded.is_pytest),
  label = COALESCE(runaway.label, excluded.label),
  cwd_hash = COALESCE(runaway.cwd_hash, excluded.cwd_hash),
  kind = CASE WHEN excluded.kind = 'spike' THEN 'spike' ELSE runaway.kind END"""
)

INCIDENT_COLUMNS = (
    "host_id",
    "boot_id",
    "start_ts",
    "end_ts",
    "duration_s",
    "span_s",
    "max_level",
    "critical_s",
    "worst_ts",
    "min_available_u64",
    "max_compressor_u64",
    "swapin_bytes_u64",
    "swapout_bytes_u64",
    "max_pytest_runs",
    "max_pytest_workers",
    "refusals_memory_pressure",
    "refusals_total",
    "top_groups_json",
    "runaway_ids_json",
    "pattern",
    "trigger",
    "warning_s",
    "max_cpu_avg",
)


def migrations() -> list[tuple[int, str, str]]:
    """Return ``[(version, name, sql), ...]`` sorted by version."""
    out = []
    pkg = resources.files("agentprof.migrations")
    for entry in pkg.iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text(encoding="utf-8")))
    out.sort()
    return out


def latest_version() -> int:
    migs = migrations()
    return migs[-1][0] if migs else 0


def _machine_uuid() -> str | None:
    try:
        out = subprocess.run(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
        return m.group(1) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _machine_model() -> str | None:
    try:
        return (
            subprocess.run(
                ["sysctl", "-n", "hw.model"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        return None


class Store:
    def __init__(self, conn: sqlite3.Connection, path: Path, readonly: bool) -> None:
        self.conn = conn
        self.path = path
        self.readonly = readonly
        self.host_id = "local"
        if not readonly or self._has_table("meta"):
            row = conn.execute("SELECT value FROM meta WHERE key='host_id'").fetchone()
            if row and row[0]:
                self.host_id = row[0]

    # ------------------------------------------------------------------ opening
    @classmethod
    def open(cls, path: Path, *, host_id: str | None = None) -> Store:
        """Open (creating if needed) for writing and apply pending migrations."""
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        # FULL, not the spec's NORMAL: freezes on this machine end in a forced restart, which
        # behaves like power loss; NORMAL may drop the last commits - the most valuable ones.
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        migrate(conn)
        _init_meta(conn, host_id)
        return cls(conn, path, readonly=False)

    @classmethod
    def open_readonly(cls, path: Path) -> Store:
        if not path.exists():
            raise FileNotFoundError(str(path))
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return cls(conn, path, readonly=True)

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def _has_table(self, name: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------ transactions
    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass

    # ------------------------------------------------------------------ writes
    def insert_host_sample(self, row: dict) -> int:
        """Insert one host sample; returns its row id."""
        row = {**row, "host_id": row.get("host_id") or self.host_id}
        cur = self.conn.execute(
            _insert_sql("host_sample", HOST_SAMPLE_COLUMNS),
            tuple(
                row.get(c) if c != "disk_busy_available" else int(row.get(c) or 0)
                for c in HOST_SAMPLE_COLUMNS
            ),
        )
        return int(cur.lastrowid or 0)

    def set_host_pytest(self, row_id: int, runs: int | None, workers: int | None) -> None:
        """Fill in a committed host sample's pytest counts once the process walk is done."""
        self.conn.execute(
            "UPDATE host_sample SET pytest_runs = ?, pytest_workers = ? WHERE id = ?",
            (runs, workers, row_id),
        )

    def insert_process_samples(self, rows: Iterable[dict]) -> int:
        data = [
            tuple(
                (r.get(c) if c != "host_id" else (r.get(c) or self.host_id))
                for c in PROCESS_SAMPLE_COLUMNS
            )
            for r in rows
        ]
        if data:
            self.conn.executemany(_insert_sql("process_sample", PROCESS_SAMPLE_COLUMNS), data)
        return len(data)

    def insert_container_samples(self, rows: Iterable[dict]) -> int:
        data = [
            tuple(
                (r.get(c) if c != "host_id" else (r.get(c) or self.host_id))
                for c in CONTAINER_SAMPLE_COLUMNS
            )
            for r in rows
        ]
        if data:
            self.conn.executemany(_insert_sql("container_sample", CONTAINER_SAMPLE_COLUMNS), data)
        return len(data)

    def insert_coverage(self, row: dict) -> int:
        """Insert a coverage row; returns its rowid."""
        cur = self.conn.execute(
            _insert_sql("collection_coverage", COVERAGE_COLUMNS),
            tuple(row.get(c) for c in COVERAGE_COLUMNS),
        )
        return int(cur.lastrowid or 0)

    def update_coverage(self, row_id: int, row: dict) -> None:
        """Complete a coverage row written earlier in the cycle (its time and gaps stay)."""
        cols = [c for c in COVERAGE_COLUMNS if c not in ("ts_utc", "mono_ns", "gaps_json")]
        self.conn.execute(
            f"UPDATE collection_coverage SET {', '.join(f'{c} = ?' for c in cols)} WHERE rowid = ?",
            (*(row.get(c) for c in cols), row_id),
        )

    def upsert_runaways(self, rows: Iterable[dict]) -> int:
        """Insert or merge runaway rows by root identity.

        Merging keeps the earliest first-seen/flagged time and start size and the highest
        peak, so a collector restart mid-runaway (which starts a fresh tracker) extends the
        existing record instead of replacing it.
        """
        data = [
            tuple(
                (r.get(c) if c != "host_id" else (r.get(c) or self.host_id))
                for c in RUNAWAY_COLUMNS
            )
            for r in rows
        ]
        if data:
            self.conn.executemany(_RUNAWAY_UPSERT, data)
        return len(data)

    def upsert_incident(self, row: dict) -> None:
        row = {**row, "host_id": row.get("host_id") or self.host_id}
        cols = INCIDENT_COLUMNS
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("host_id", "start_ts"))
        self.conn.execute(
            f"{_insert_sql('pressure_incident', cols)} "
            f"ON CONFLICT(host_id, start_ts) DO UPDATE SET {updates}",
            tuple(row.get(c) for c in cols),
        )

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def log(self, level: str, component: str, message: str, detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO collector_log (ts_utc, level, component, message, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                clock.utc_now(),
                level,
                component,
                message,
                json.dumps(detail, sort_keys=True) if detail else None,
            ),
        )

    def insert_action(self, row: dict) -> None:
        """One steward decision (migration 010)."""
        self.conn.execute(
            "INSERT INTO action (host_id, ts_utc, run_id, name, target, mode, outcome, "
            "duration_ms, reason_json, settings_json, result_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.host_id,
                row["ts_utc"],
                row["run_id"],
                row["name"],
                row.get("target") or "",
                row["mode"],
                row["outcome"],
                row.get("duration_ms"),
                json.dumps(row.get("reason") or {}, sort_keys=True),
                json.dumps(row.get("settings") or {}, sort_keys=True),
                json.dumps(row.get("result") or {}, sort_keys=True),
            ),
        )

    # ------------------------------------------------------------------ reads
    def actions_since(self, ts_utc: str) -> list[sqlite3.Row]:
        if not self._has_table("action"):
            return []
        return list(
            self.conn.execute(
                "SELECT id, ts_utc, run_id, name, target, mode, outcome, duration_ms, reason_json, "
                "settings_json, result_json FROM action WHERE ts_utc >= ? ORDER BY ts_utc, id",
                (ts_utc,),
            )
        )

    def active_jobs(self) -> list[sqlite3.Row]:
        """Jobs that have started (pgid known) and not finished."""
        return self.conn.execute(
            "SELECT job_id, pgid, requested_ts_utc, started_ts_utc, controller_pid "
            "FROM job WHERE finished_ts_utc IS NULL AND pgid IS NOT NULL"
        ).fetchall()

    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return total

    def integrity_ok(self) -> bool:
        try:
            row = self.conn.execute("PRAGMA quick_check").fetchone()
            return bool(row) and row[0] == "ok"
        except sqlite3.DatabaseError:
            return False

    # ------------------------------------------------------------------ retention
    def prune(
        self,
        *,
        retention_days_samples: int,
        retention_days_jobs: int,
        retention_days_log: int,
        max_db_mb: int,
        now: datetime | None = None,
        vacuum: bool = True,
    ) -> dict:
        """Apply retention windows, then the size cap (oldest samples first).

        Manages its own transactions; must not be called inside one. The size cap is only
        enforced when ``vacuum`` is true, because deleted rows shrink the file only after
        VACUUM - without it the cap loop would see no progress.
        """
        now = now or datetime.now(UTC)

        def cutoff(days: int) -> str:
            return clock.format_utc(int((now - timedelta(days=days)).timestamp() * 1e9))

        stats: dict[str, int] = {}
        s_cut = cutoff(retention_days_samples)
        j_cut = cutoff(retention_days_jobs)
        old_jobs = (
            "SELECT job_id FROM job WHERE COALESCE(finished_ts_utc, started_ts_utc, "
            "requested_ts_utc, '') < ?"
        )
        self.begin()
        try:
            for table in _SAMPLE_TABLES:
                cur = self.conn.execute(f"DELETE FROM {table} WHERE ts_utc < ?", (s_cut,))
                stats[table] = cur.rowcount
            cur = self.conn.execute(f"DELETE FROM job_event WHERE job_id IN ({old_jobs})", (j_cut,))
            stats["job_event"] = cur.rowcount
            cur = self.conn.execute(f"DELETE FROM job WHERE job_id IN ({old_jobs})", (j_cut,))
            stats["job"] = cur.rowcount
            cur = self.conn.execute("DELETE FROM gate_event WHERE ts_utc < ?", (j_cut,))
            stats["gate_event"] = cur.rowcount
            cur = self.conn.execute(
                "DELETE FROM collector_log WHERE ts_utc < ?", (cutoff(retention_days_log),)
            )
            stats["collector_log"] = cur.rowcount
            self.commit()
        except Exception:
            self.rollback()
            raise

        capped_rounds = 0
        if vacuum:
            self._compact()
            cap = max_db_mb * 1024 * 1024
            while self.size_bytes() > cap and capped_rounds < 400:
                oldest = self.conn.execute(
                    "SELECT MIN(t) FROM (SELECT MIN(ts_utc) AS t FROM process_sample "
                    "UNION ALL SELECT MIN(ts_utc) FROM host_sample "
                    "UNION ALL SELECT MIN(ts_utc) FROM container_sample "
                    "UNION ALL SELECT MIN(ts_utc) FROM collection_coverage)"
                ).fetchone()[0]
                if not oldest:
                    break
                # Six hours of the oldest samples at a time; jobs are never capped.
                boundary = clock.format_utc(int((clock.parse_utc(oldest) + 6 * 3600) * 1e9))
                self.begin()
                try:
                    for table in _SAMPLE_TABLES:
                        cur = self.conn.execute(
                            f"DELETE FROM {table} WHERE ts_utc < ?", (boundary,)
                        )
                        stats[f"cap_{table}"] = stats.get(f"cap_{table}", 0) + cur.rowcount
                    self.commit()
                except Exception:
                    self.rollback()
                    raise
                self._compact()
                capped_rounds += 1
        stats["size_bytes"] = self.size_bytes()
        stats["cap_rounds"] = capped_rounds
        return stats

    def _compact(self) -> None:
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.conn.execute("VACUUM")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def migrate(conn: sqlite3.Connection) -> int:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, _name, sql in migrations():
        if version <= current:
            continue
        conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        current = version
    return current


def _init_meta(conn: sqlite3.Connection, host_id: str | None) -> None:
    existing = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM meta")}
    updates: dict[str, str] = {}
    if "host_id" not in existing:
        if host_id is None:
            uuid = _machine_uuid()
            host_id = f"local-{hash_value(uuid)}" if uuid else "local"
        updates["host_id"] = host_id
    if "machine_model" not in existing:
        updates["machine_model"] = _machine_model() or "unknown"
    updates["logical_cpus"] = str(os.cpu_count() or 1)
    if "created_at" not in existing:
        updates["created_at"] = clock.utc_now()
    updates["schema_version"] = str(conn.execute("PRAGMA user_version").fetchone()[0])
    for k, v in updates.items():
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, v))


def quarantine_corrupt(path: Path) -> Path:
    """Move a corrupt DB (and its WAL/SHM) aside; returns the new base path."""
    stamp = time.strftime("%Y%m%dT%H%M%S")
    dest = path.with_name(f"{path.name}.corrupt-{stamp}")
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(path) + suffix)
        if src.exists():
            src.rename(Path(str(dest) + suffix))
    return dest


def open_or_recover(path: Path) -> tuple[Store, str | None]:
    """Open the DB for writing; if it is corrupt, quarantine it and start fresh.

    Returns ``(store, warning)``; the caller rebuilds job data from archived spool files.
    """
    try:
        store = Store.open(path)
        if store.integrity_ok():
            return store, None
        store.close()
    except sqlite3.DatabaseError:
        pass
    moved = quarantine_corrupt(path)
    store = Store.open(path)
    return store, f"database was corrupt; moved to {moved.name} and re-created"
