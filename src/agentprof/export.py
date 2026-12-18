"""``agentprof export``: redacted zip of reports, aggregates and a scrubbed DB copy (§E.1, §H.4).

Always redacted. The DB copy has ``argv_redacted`` and ``cmdline_redacted`` dropped, note
text and event details re-run through the redactor (so a misconfigured opt-in still cannot
leak), and is VACUUMed so dropped values do not survive in free pages. The zip carries a
manifest of exactly what was included.
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from agentprof import __version__, clock
from agentprof.analysis import correlate as cx
from agentprof.analysis import report as rpt
from agentprof.config import Config
from agentprof.redact import hash_value, redact_detail, redact_text

DROPPED_COLUMNS = {"job": ("argv_redacted",), "process_sample": ("cmdline_redacted",)}


def _scrub_db(src: Path, dest: Path) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(dest)
    s.backup(d)
    s.close()
    d.row_factory = sqlite3.Row
    for table, cols in DROPPED_COLUMNS.items():
        for col in cols:
            d.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
    for r in d.execute(
        "SELECT job_id, queue_note FROM job WHERE queue_note IS NOT NULL"
    ).fetchall():
        d.execute(
            "UPDATE job SET queue_note=? WHERE job_id=?",
            (redact_text(r["queue_note"]), r["job_id"]),
        )
    for r in d.execute(
        "SELECT id, detail_json FROM job_event WHERE detail_json IS NOT NULL"
    ).fetchall():
        try:
            detail = json.loads(r["detail_json"])
        except ValueError:
            detail = {}
        detail.pop("argv_redacted", None)
        d.execute(
            "UPDATE job_event SET detail_json=? WHERE id=?",
            (json.dumps(redact_detail(detail), sort_keys=True), r["id"]),
        )
    # Pile-up warnings name the commands involved (command words only); an export keeps the
    # counts and drops the words.
    for r in d.execute(
        "SELECT id, detail_json FROM collector_log WHERE component='pileup' AND detail_json IS NOT NULL"
    ).fetchall():
        try:
            detail = json.loads(r["detail_json"])
        except ValueError:
            detail = {}
        detail.pop("commands", None)
        d.execute(
            "UPDATE collector_log SET detail_json=? WHERE id=?",
            (json.dumps(detail, sort_keys=True), r["id"]),
        )
    # Steward actions and settings/steward log lines can carry folder paths (Spotlight folders,
    # the settings file) and command output: redact them like job details.
    tables = {r[0] for r in d.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "action" in tables:
        for r in d.execute(
            "SELECT id, target, reason_json, settings_json, result_json FROM action"
        ).fetchall():
            d.execute(
                "UPDATE action SET target=?, reason_json=?, settings_json=?, result_json=? "
                "WHERE id=?",
                (_deep_redact(r["target"] or ""),
                 *(_redact_json(r[c]) for c in ("reason_json", "settings_json", "result_json")),
                 r["id"]),
            )  # fmt: skip
    for r in d.execute(
        "SELECT id, detail_json FROM collector_log "
        "WHERE component IN ('steward', 'settings') AND detail_json IS NOT NULL"
    ).fetchall():
        d.execute(
            "UPDATE collector_log SET detail_json=? WHERE id=?",
            (_redact_json(r["detail_json"]), r["id"]),
        )
    d.execute("DELETE FROM ingest_state")
    d.commit()
    d.execute("PRAGMA journal_mode=DELETE")
    d.execute("VACUUM")
    d.close()


def _redact_json(text: str | None) -> str | None:
    """Redact every string at any depth; a value that is a path (absolute or ~/...) becomes a
    hash, so folder names (Spotlight folders, worktrees) never leave the machine."""
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return json.dumps({})
    return json.dumps(_deep_redact(data), sort_keys=True)


def _deep_redact(value):
    if isinstance(value, dict):
        return {str(k)[:64]: _deep_redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_redact(v) for v in value]
    if isinstance(value, str):
        if value.startswith(("/", "~")):
            return f"[path:{hash_value(value)}]"
        return redact_text(value)
    return value


def _csv(rows: list[dict], columns: list[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def export(
    conn: sqlite3.Connection, db_path: Path, cfg: Config, out: Path, *, include_db: bool = True
) -> dict:
    now = datetime.now(UTC)
    manifest: dict = {
        "agentprof_version": __version__,
        "created_utc": clock.utc_now(),
        "redacted": True,
        "files": {},
        "excluded": [
            "raw argv (never stored)",
            "argv_redacted / cmdline_redacted columns (dropped)",
            "environment values, source code, prompts, file contents (never collected)",
        ],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:

        def add(name: str, data: str | bytes, what: str) -> None:
            z.writestr(name, data)
            manifest["files"][name] = what

        daily = rpt.build(conn, cfg, kind="daily", now=now)
        weekly = rpt.build(conn, cfg, kind="weekly", now=now)
        add("reports/daily.md", daily.markdown, "daily Markdown report")
        add("reports/weekly.md", weekly.markdown, "weekly Markdown report")

        w = cx.Window(start_utc="0000", end_utc="9999")
        jobs = cx.load_jobs(conn, w)
        cx.attach_job_resources(conn, jobs)
        for j in jobs:
            j["queue_note"] = redact_text(j.get("queue_note"))
        job_cols = [
            "job_id",
            "host_id",
            "category",
            "repo_label",
            "cwd_hash",
            "claude_session_hash",
            "requested_ts_utc",
            "started_ts_utc",
            "finished_ts_utc",
            "outcome",
            "exit_code",
            "signal_number",
            "queue_s",
            "exec_s",
            "turnaround_s",
            "rusage_cpu_s",
            "rusage_children_maxrss_u64",
            "attributed_cpu_s",
            "peak_rss_sum",
            "coverage",
            "queue_note",
        ]
        add("aggregates/jobs.csv", _csv(jobs, job_cols), "one row per job (no argv)")

        cats: dict[str, list[dict]] = {}
        for j in jobs:
            cats.setdefault(j["category"], []).append(j)
        cat_rows = []
        for c, js in sorted(cats.items()):
            q = [j["queue_s"] for j in js if j.get("queue_s") is not None]
            e = [j["exec_s"] for j in js if j.get("exec_s") is not None]
            cat_rows.append(
                {
                    "category": c,
                    "jobs": len(js),
                    "queue_p50_s": cx.pct(q, 50),
                    "queue_p90_s": cx.pct(q, 90),
                    "exec_p50_s": cx.pct(e, 50),
                    "exec_p90_s": cx.pct(e, 90),
                    "failures": sum(1 for j in js if j.get("outcome") not in ("success", None)),
                }
            )
        add(
            "aggregates/categories.csv",
            _csv(cat_rows, list(cat_rows[0]) if cat_rows else ["category"]),
            "per-category aggregates",
        )

        buckets = cx.host_buckets(conn, w, 3600, cfg.collect.host_interval_s)
        host_rows = [
            {
                "hour_utc": b.start_utc,
                "samples": b.n,
                "cpu_avg": rpt._avg(b.cpu),
                "pressure_index_heuristic_avg": rpt._avg(b.pressure),
                "available_mem_estimate_min": min(b.avail) if b.avail else None,
                "compressor_max": max(b.compressor) if b.compressor else None,
                "swap_activity_in_bytes": b.swapin if b.have_swap_delta else None,
                "swap_activity_out_bytes": b.swapout if b.have_swap_delta else None,
                "swap_occupancy_max": max(b.swap_used) if b.swap_used else None,
                "disk_read_bytes": b.disk_r if b.have_disk_delta else None,
                "disk_write_bytes": b.disk_w if b.have_disk_delta else None,
            }
            for b in buckets
        ]
        add(
            "aggregates/host_hourly.csv",
            _csv(host_rows, list(host_rows[0]) if host_rows else ["hour_utc"]),
            "host metrics bucketed hourly",
        )

        conf = cfg.to_dict()
        add(
            "config.json",
            json.dumps(conf, indent=2, sort_keys=True),
            "effective configuration (contains no secrets)",
        )

        if include_db:
            tmpdir = Path(tempfile.mkdtemp(prefix="agentprof-export-"))
            try:
                dest = tmpdir / "agentprof-redacted.db"
                _scrub_db(db_path, dest)
                z.write(dest, "agentprof-redacted.db")
                manifest["files"]["agentprof-redacted.db"] = (
                    "SQLite copy; argv_redacted/cmdline_redacted dropped; notes and details re-redacted; vacuumed"
                )
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
        z.writestr("MANIFEST.json", json.dumps(manifest, indent=2))
    return manifest
