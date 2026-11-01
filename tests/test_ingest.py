"""Spool ingestion: partial lines, unknown events, idempotency, orphans (§D.3, §I.6)."""

from __future__ import annotations

import json
import os
import time

from agentprof import paths
from agentprof.ingest import ORPHAN_QUIET_S, Ingester
from agentprof.jobs import events as ev


def _write(spool, jid, events, side=None, tail=b""):
    spool.mkdir(parents=True, exist_ok=True)
    p = spool / ev.spool_filename(jid, side)
    with open(p, "ab") as fh:
        for e, mono, detail in events:
            fh.write(
                ev.encode(jid, e, f"2026-10-31T10:00:{mono:02d}.000000Z", mono * 10**9, detail)
            )
        fh.write(tail)
    return p


def test_full_lifecycle(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    _write(
        spool,
        jid,
        [
            ("requested", 1, {"category": "pytest", "cwd_hash": "abc", "wrapper_pid": 1}),
            ("granted", 4, {"nested": True}),
            ("started", 5, {"pgid": 777}),
            (
                "finished",
                9,
                {
                    "exit_code": 1,
                    "outcome": "failure",
                    "rusage_user_s": 1.5,
                    "rusage_sys_s": 0.5,
                    "rusage_maxrss_bytes": 1000,
                },
            ),
        ],
    )
    Ingester(store, spool).scan()
    j = store.conn.execute("SELECT * FROM job WHERE job_id=?", (jid,)).fetchone()
    assert j["category"] == "pytest" and j["pgid"] == 777 and j["outcome"] == "failure"
    assert j["limiter_wait_s"] == 3.0, "granted - requested when granted exists"
    assert j["rusage_children_user_s"] == 1.5
    assert not list(spool.glob("*.jsonl")), "terminal job archived"
    assert list((spool / "done").rglob(f"{jid}.jsonl"))


def test_incremental_and_partial_lines(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    partial = ev.encode(jid, "started", "t", 5)[:20]
    p = _write(spool, jid, [("requested", 1, {"category": "make"})], tail=partial)
    ing = Ingester(store, spool)
    ing.scan()
    assert store.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 1
    # Complete the line, as a still-running wrapper would.
    with open(p, "ab") as fh:
        fh.write(ev.encode(jid, "started", "t", 5)[20:])
    ing.scan()
    assert store.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 2
    assert store.conn.execute("SELECT started_mono_ns FROM job").fetchone()[0] == 5


def test_unknown_events_and_versions_skipped_and_logged(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    spool.mkdir(parents=True)
    lines = [
        ev.encode(jid, "requested", "t", 1, {"category": "x"}),
        json.dumps(
            {
                "v": 1,
                "job_id": jid,
                "ts_utc": "t",
                "mono_ns": 2,
                "event": "teleported",
                "detail": {},
            }
        ).encode()
        + b"\n",
        json.dumps(
            {"v": 99, "job_id": jid, "ts_utc": "t", "mono_ns": 3, "event": "started", "detail": {}}
        ).encode()
        + b"\n",
        b"garbage\n",
    ]
    (spool / f"{jid}.jsonl").write_bytes(b"".join(lines))
    Ingester(store, spool).scan()
    assert store.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 1
    msgs = [r[0] for r in store.conn.execute("SELECT message FROM collector_log")]
    assert "unknown event type skipped" in msgs
    assert "unknown contract version skipped" in msgs
    assert "bad spool lines skipped" in msgs


def test_orphan_closed_and_truncated_line_logged(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    p = _write(
        spool,
        jid,
        [
            ("requested", 1, {"category": "pytest", "wrapper_pid": 999_999}),
            ("started", 2, {"pgid": 5}),
        ],
        tail=b'{"v":1,"job_',
    )
    old = time.time() - ORPHAN_QUIET_S - 5
    os.utime(p, (old, old))
    Ingester(store, spool, pid_alive=lambda _pid: False).scan()
    j = store.conn.execute("SELECT outcome, finished_ts_utc FROM job").fetchone()
    assert j["outcome"] == "unknown" and j["finished_ts_utc"]
    detail = store.conn.execute(
        "SELECT detail_json FROM job_event WHERE event='finished'"
    ).fetchone()[0]
    assert json.loads(detail)["reason"] == "wrapper_died"
    msgs = [r[0] for r in store.conn.execute("SELECT message FROM collector_log")]
    assert "truncated_line" in msgs


def test_live_job_not_closed_while_controller_alive(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    p = _write(spool, jid, [("requested", 1, {"category": "pytest", "wrapper_pid": os.getpid()})])
    old = time.time() - ORPHAN_QUIET_S - 5
    os.utime(p, (old, old))
    Ingester(store, spool).scan()
    assert store.conn.execute("SELECT outcome FROM job").fetchone()[0] is None
    assert p.exists()


def test_rebuild_from_archive_is_idempotent(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    _write(
        spool,
        jid,
        [
            ("requested", 1, {"category": "pytest"}),
            ("finished", 3, {"exit_code": 0, "outcome": "success"}),
        ],
    )
    ing = Ingester(store, spool)
    ing.scan()
    ing.rebuild_from_archive()
    ing.rebuild_from_archive()
    assert store.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 2


def test_note_side_file_appends_redacted_note(store):
    jid = ev.new_job_id()
    spool = paths.spool_dir()
    _write(spool, jid, [("requested", 1, {"category": "pytest"})])
    p = _write(
        spool, jid, [("note", 2, {"text": "slot 3 of 6; token=supersecretvalue"})], side="note-1"
    )
    old = time.time() - 10
    os.utime(p, (old, old))
    Ingester(store, spool).scan()
    note = store.conn.execute("SELECT queue_note FROM job").fetchone()[0]
    assert "slot 3 of 6" in note and "supersecretvalue" not in note
    assert not p.exists(), "side files archived once settled"
