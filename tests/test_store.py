"""Migrations, WAL, read-only access, retention (§I.11)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from agentprof import clock, paths
from agentprof.store import Store, latest_version, open_or_recover


def ts(days_ago: float, now: datetime) -> str:
    return clock.format_utc(int((now - timedelta(days=days_ago)).timestamp() * 1e9))


def test_migrations_and_pragmas(store):
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == latest_version() >= 3
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "meta",
        "host_sample",
        "process_sample",
        "container_sample",
        "job",
        "job_event",
        "collector_log",
        "collection_coverage",
        "ingest_state",
    } <= tables
    assert store.meta("host_id") == "test-host"
    assert store.meta("logical_cpus")


def test_reopen_is_idempotent(store):
    store.close()
    s2 = Store.open(paths.db_path())
    assert s2.host_id == "test-host"
    s2.close()


def test_readonly_cannot_write(store):
    ro = Store.open_readonly(paths.db_path())
    with pytest.raises(sqlite3.OperationalError):
        ro.conn.execute("INSERT INTO meta VALUES ('x', 'y')")
    ro.close()


def _fill(store, now, days_ago, n=1):
    for i in range(n):
        t = ts(days_ago, now)
        store.insert_host_sample({"ts_utc": t, "mono_ns": i, "seq": i, "boot_id": 1})
        store.insert_process_samples(
            [
                {
                    "ts_utc": t,
                    "mono_ns": i,
                    "boot_id": 1,
                    "pid": i,
                    "ctime_mono_ns": i,
                    "pgid": i,
                    "name": "x" * 200,
                    "attribution": "none",
                    "uss_sampled": 0,
                }
            ]
        )
        store.insert_coverage({"ts_utc": t, "mono_ns": i})


def test_retention_windows_jobs_outlive_samples(store):
    now = datetime.now(UTC)
    _fill(store, now, 20)
    _fill(store, now, 1)
    for jid, age in (
        ("a" * 8 + "-0000-4000-8000-" + "0" * 12, 30),
        ("b" * 8 + "-0000-4000-8000-" + "0" * 12, 100),
    ):
        store.conn.execute(
            "INSERT INTO job (job_id, host_id, category, requested_ts_utc, finished_ts_utc) VALUES (?, 'h', 'pytest', ?, ?)",
            (jid, ts(age, now), ts(age, now)),
        )
        store.conn.execute(
            "INSERT INTO job_event (job_id, ts_utc, mono_ns, event) VALUES (?, ?, 1, 'requested')",
            (jid, ts(age, now)),
        )
    store.log("info", "service", "old")
    stats = store.prune(
        retention_days_samples=14,
        retention_days_jobs=90,
        retention_days_log=30,
        max_db_mb=2000,
        now=now,
    )
    assert store.conn.execute("SELECT COUNT(*) FROM host_sample").fetchone()[0] == 1
    assert store.conn.execute("SELECT COUNT(*) FROM process_sample").fetchone()[0] == 1
    jobs = [r[0][0] for r in store.conn.execute("SELECT job_id FROM job")]
    assert jobs == ["a"], "30-day-old job kept (90 d), 100-day-old job pruned"
    assert store.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 1
    assert stats["host_sample"] == 1


def test_size_cap_prunes_oldest_samples_first(store):
    now = datetime.now(UTC)
    store.begin()
    for day in range(10, 0, -1):
        for i in range(300):
            t = clock.format_utc(int((now - timedelta(days=day, seconds=i)).timestamp() * 1e9))
            store.insert_process_samples(
                [
                    {
                        "ts_utc": t,
                        "mono_ns": i,
                        "boot_id": 1,
                        "pid": i,
                        "ctime_mono_ns": i,
                        "pgid": i,
                        "name": "y" * 1500,
                        "attribution": "none",
                        "uss_sampled": 0,
                    }
                ]
            )
    store.commit()
    store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = store.size_bytes()
    cap_mb = max(1, int(before / 1024 / 1024 / 2))
    store.prune(
        retention_days_samples=14,
        retention_days_jobs=90,
        retention_days_log=30,
        max_db_mb=cap_mb,
        now=now,
    )
    assert store.size_bytes() <= cap_mb * 1024 * 1024
    oldest = store.conn.execute("SELECT MIN(ts_utc) FROM process_sample").fetchone()[0]
    assert oldest is not None, "cap must not delete everything"
    assert oldest > ts(10, now), "oldest samples removed first"


def test_file_bounded_after_churn(store):
    now = datetime.now(UTC)
    for _ in range(3):
        _fill(store, now, 30, n=500)
        store.prune(
            retention_days_samples=14,
            retention_days_jobs=90,
            retention_days_log=30,
            max_db_mb=2000,
            now=now,
        )
    assert store.size_bytes() < 2 * 1024 * 1024
    assert store.conn.execute("SELECT COUNT(*) FROM process_sample").fetchone()[0] == 0


def test_open_or_recover_quarantines_corrupt_db(ap_home):
    db = paths.db_path()
    db.write_bytes(b"this is not a sqlite database" * 100)
    s, warning = open_or_recover(db)
    assert warning and "corrupt" in warning
    assert s.integrity_ok()
    assert list(ap_home.glob("agentprof.db.corrupt-*"))
    s.close()
