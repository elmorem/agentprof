"""Spool ingestion (spec §D.1, §D.3): JSONL spool files -> SQLite, crash-tolerant.

* Incremental: each file's ingested byte offset is stored in ``ingest_state`` in the same
  transaction as the events it covers.
* Partial trailing lines are left for the next pass; if the file is finalized with a
  partial line remaining, ``truncated_line`` is logged.
* Unknown event types / contract versions are logged and skipped (forward compatibility).
* Files are archived to ``spool/done/<date>/`` once their job is terminal (or the file is a
  side file). Orphaned jobs (wrapper SIGKILLed) are closed as ``outcome=unknown`` with
  ``reason=wrapper_died`` once the controller pid is gone and the file has gone quiet.
* ``rebuild_from_archive`` re-ingests archived files into a fresh database (idempotent:
  ``job_event`` has a unique (job_id, event, mono_ns) index).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentprof import clock
from agentprof.jobs import events as ev
from agentprof.redact import redact_detail, redact_text
from agentprof.store import Store

ORPHAN_QUIET_S = 60.0
SIDE_FILE_SETTLE_S = 2.0


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class Ingester:
    def __init__(
        self,
        store: Store,
        spool_dir: Path,
        *,
        redact_patterns: list[str] | None = None,
        pid_alive=_pid_alive,
        now=time.time,
    ) -> None:
        self.store = store
        self.spool_dir = spool_dir
        self.done_dir = spool_dir / "done"
        self.redact_patterns = redact_patterns or []
        self.pid_alive = pid_alive
        self.now = now
        self.stats = {"events": 0, "files": 0, "archived": 0, "orphans": 0, "skipped": 0}

    # ------------------------------------------------------------------ public
    def scan(self) -> dict:
        """One ingestion pass over the live spool directory. Never raises."""
        if not self.spool_dir.exists():
            return self.stats
        try:
            names = sorted(
                (p for p in self.spool_dir.iterdir() if p.is_file() and p.suffix == ".jsonl"),
                key=lambda p: (ev.is_side_file(p.name), p.name),  # job files before side files
            )
        except OSError as exc:
            self._log("warn", "spool directory unreadable", {"error": type(exc).__name__})
            return self.stats
        for path in names:
            try:
                self._ingest_file(path, archive=True)
            except Exception as exc:
                self._log(
                    "error",
                    "ingest failed for spool file",
                    {"file": path.name, "error": type(exc).__name__},
                )
        return self.stats

    def rebuild_from_archive(self) -> int:
        """Re-ingest every archived spool file (used after DB re-creation)."""
        n = 0
        if not self.done_dir.exists():
            return 0
        files = sorted(
            self.done_dir.rglob("*.jsonl"), key=lambda p: (ev.is_side_file(p.name), p.name)
        )
        for path in files:
            try:
                self._ingest_file(path, archive=False, from_start=True)
                n += 1
            except Exception as exc:
                self._log(
                    "error", "rebuild failed for file", {"file": path.name, "error": str(exc)}
                )
        return n

    def cleanup_archive(self, keep_days: int) -> int:
        if not self.done_dir.exists():
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        removed = 0
        for d in self.done_dir.iterdir():
            if d.is_dir() and d.name < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        return removed

    # ------------------------------------------------------------------ internals
    def _log(self, level: str, msg: str, detail: dict | None = None) -> None:
        try:
            self.store.log(level, "ingest", msg, detail)
        except Exception:
            pass

    def _offset(self, key: str) -> int:
        row = self.store.conn.execute(
            "SELECT offset FROM ingest_state WHERE path=?", (key,)
        ).fetchone()
        return int(row[0]) if row else 0

    def _ingest_file(self, path: Path, *, archive: bool, from_start: bool = False) -> None:
        key = path.name
        start = 0 if from_start else self._offset(key)
        size = path.stat().st_size
        data = b""
        if size > start:
            with open(path, "rb") as fh:
                fh.seek(start)
                data = fh.read()
        res = ev.decode(data)
        if res.events or res.bad_lines or res.consumed:
            self.store.begin()
            try:
                for obj in res.events:
                    self._apply(obj)
                if res.bad_lines:
                    self._log(
                        "warn", "bad spool lines skipped", {"file": key, "count": res.bad_lines}
                    )
                if not from_start:
                    self.store.conn.execute(
                        "INSERT OR REPLACE INTO ingest_state (path, offset, updated_ts_utc) "
                        "VALUES (?, ?, ?)",
                        (key, start + res.consumed, clock.utc_now()),
                    )
                self.store.commit()
            except Exception:
                self.store.rollback()
                raise
            self.stats["files"] += 1
        if archive:
            self._maybe_finalize(path, key, trailing_partial=res.trailing_partial)

    def _apply(self, obj: dict) -> None:
        if obj.get("v") != ev.CONTRACT_VERSION:
            self._log("warn", "unknown contract version skipped", {"v": obj.get("v")})
            self.stats["skipped"] += 1
            return
        event = obj["event"]
        job_id = obj["job_id"]
        if not ev.is_valid_job_id(job_id):
            self._log("warn", "invalid job_id skipped")
            self.stats["skipped"] += 1
            return
        if event not in ev.KNOWN_EVENTS:
            self._log("info", "unknown event type skipped", {"event": event[:32]})
            self.stats["skipped"] += 1
            return
        detail = redact_detail(obj.get("detail") or {}, extra_patterns=self.redact_patterns)
        ts, mono = obj["ts_utc"], int(obj["mono_ns"])
        conn = self.store.conn
        if event == ev.REJECTED:
            self._apply_rejected(job_id, ts, mono, detail)
            return
        cur = conn.execute(
            "INSERT OR IGNORE INTO job_event (job_id, ts_utc, mono_ns, event, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, ts, mono, event, json.dumps(detail, sort_keys=True)),
        )
        if cur.rowcount == 0:
            return  # duplicate (re-ingest)
        self.stats["events"] += 1
        self._ensure_job(job_id, detail.get("category"))
        if event == ev.REQUESTED:
            conn.execute(
                "UPDATE job SET requested_ts_utc=?, requested_mono_ns=?, category=?, "
                "argv_redacted=?, cwd_hash=?, repo_label=?, claude_session_hash=?, "
                "controller_pid=? WHERE job_id=?",
                (
                    ts,
                    mono,
                    detail.get("category") or "other",
                    detail.get("argv_redacted"),
                    detail.get("cwd_hash"),
                    detail.get("repo_label"),
                    detail.get("claude_session_hash"),
                    detail.get("wrapper_pid"),
                    job_id,
                ),
            )
            self._update_wait(job_id)
        elif event == ev.STARTED:
            conn.execute(
                "UPDATE job SET started_ts_utc=?, started_mono_ns=?, pgid=? WHERE job_id=?",
                (ts, mono, detail.get("pgid") or detail.get("child_pid"), job_id),
            )
            self._update_wait(job_id)
        elif event == ev.GRANTED:
            self._update_wait(job_id)
        elif event in ev.TERMINAL_EVENTS:
            outcome = detail.get("outcome") or ("cancelled" if event == ev.CANCELLED else "unknown")
            conn.execute(
                "UPDATE job SET finished_ts_utc=?, finished_mono_ns=?, outcome=?, exit_code=?, "
                "signal_number=?, rusage_children_user_s=?, rusage_children_sys_s=?, "
                "rusage_children_maxrss_u64=? WHERE job_id=?",
                (
                    ts,
                    mono,
                    outcome,
                    detail.get("exit_code"),
                    detail.get("signal_number"),
                    detail.get("rusage_user_s"),
                    detail.get("rusage_sys_s"),
                    detail.get("rusage_maxrss_bytes"),
                    job_id,
                ),
            )
        elif event == ev.NOTE:
            text = redact_text(
                (obj.get("detail") or {}).get("text"), extra_patterns=self.redact_patterns
            )
            if text:
                conn.execute(
                    "UPDATE job SET queue_note = CASE WHEN queue_note IS NULL THEN ? "
                    "ELSE substr(queue_note || ' | ' || ?, 1, 2000) END WHERE job_id=?",
                    (text, text, job_id),
                )

    def _apply_rejected(self, attempt_id: str, ts: str, mono: int, detail: dict) -> None:
        """A limiter rejection: recorded in gate_event; never creates a job row."""
        cur = self.store.conn.execute(
            "INSERT OR IGNORE INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, "
            "reason, category, claude_session_hash, cwd_hash, running, limit_value, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                attempt_id,
                self.store.host_id,
                ts,
                mono,
                detail.get("decision") or "rejected",
                (detail.get("reason") or "unspecified")[:40],
                detail.get("category") or "other",
                detail.get("claude_session_hash"),
                detail.get("cwd_hash"),
                detail.get("running") if isinstance(detail.get("running"), int) else None,
                detail.get("limit") if isinstance(detail.get("limit"), int) else None,
                (detail.get("source") or "")[:80] or None,
            ),
        )
        if cur.rowcount:
            self.stats["events"] += 1

    def _ensure_job(self, job_id: str, category: str | None) -> None:
        self.store.conn.execute(
            "INSERT OR IGNORE INTO job (job_id, host_id, category) VALUES (?, ?, ?)",
            (job_id, self.store.host_id, category or "other"),
        )

    def _update_wait(self, job_id: str) -> None:
        """limiter_wait_s = (granted, else started) - requested, from monotonic clocks."""
        conn = self.store.conn
        row = conn.execute(
            "SELECT requested_mono_ns, started_mono_ns FROM job WHERE job_id=?", (job_id,)
        ).fetchone()
        if not row or row["requested_mono_ns"] is None:
            return
        granted = conn.execute(
            "SELECT MIN(mono_ns) FROM job_event WHERE job_id=? AND event='granted'", (job_id,)
        ).fetchone()[0]
        end = granted if granted is not None else row["started_mono_ns"]
        if end is None:
            return
        wait = (end - row["requested_mono_ns"]) / 1e9
        conn.execute("UPDATE job SET limiter_wait_s=? WHERE job_id=?", (max(0.0, wait), job_id))

    def _maybe_finalize(self, path: Path, key: str, *, trailing_partial: bool) -> None:
        job_id = ev.job_id_from_filename(path.name)
        try:
            st = path.stat()
        except FileNotFoundError:
            return
        offset = self._offset(key)
        fully_read = offset >= st.st_size
        quiet_s = self.now() - st.st_mtime
        if ev.is_side_file(path.name):
            if quiet_s >= SIDE_FILE_SETTLE_S:
                if not fully_read and trailing_partial:
                    self._log("warn", "truncated_line", {"file": key})
                self._archive(path, key)
            return
        if job_id is None:
            self._archive(path, key)
            return
        row = self.store.conn.execute(
            "SELECT finished_ts_utc, controller_pid FROM job WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None and quiet_s < ORPHAN_QUIET_S:
            return
        if row is not None and row["finished_ts_utc"] is not None and fully_read:
            self._archive(path, key)
            return
        controller = row["controller_pid"] if row is not None else None
        if quiet_s >= ORPHAN_QUIET_S and not self.pid_alive(controller):
            if trailing_partial:
                self._log("warn", "truncated_line", {"file": key})
            if row is not None and row["finished_ts_utc"] is None:
                self._close_orphan(job_id)
            self._archive(path, key)

    def _close_orphan(self, job_id: str) -> None:
        now = clock.ClockPair.now()
        self.store.begin()
        try:
            self.store.conn.execute(
                "INSERT OR IGNORE INTO job_event (job_id, ts_utc, mono_ns, event, detail_json) "
                "VALUES (?, ?, ?, 'finished', ?)",
                (
                    job_id,
                    now.ts_utc,
                    now.mono_ns,
                    json.dumps(
                        {"outcome": "unknown", "reason": "wrapper_died", "synthesized": True}
                    ),
                ),
            )
            self.store.conn.execute(
                "UPDATE job SET outcome='unknown', finished_ts_utc=?, finished_mono_ns=? "
                "WHERE job_id=? AND finished_ts_utc IS NULL",
                (now.ts_utc, now.mono_ns, job_id),
            )
            self.store.log("warn", "ingest", "orphaned job closed", {"reason": "wrapper_died"})
            self.store.commit()
        except Exception:
            self.store.rollback()
            raise
        self.stats["orphans"] += 1

    def _archive(self, path: Path, key: str) -> None:
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        dest_dir = self.done_dir / day
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            path.rename(dest_dir / path.name)
        except FileNotFoundError:
            return
        self.store.conn.execute("DELETE FROM ingest_state WHERE path=?", (key,))
        self.stats["archived"] += 1
