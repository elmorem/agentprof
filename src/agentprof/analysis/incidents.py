"""Memory-pressure incidents and their surroundings, kept durably.

An *incident* is a stretch of samples at macOS pressure level >= warning, or with host CPU
averaging >= ``incident_cpu_percent`` over the trailing ``incident_cpu_window_s`` (macOS can
report "normal" while a runaway daemon pins the machine); stretches less than
``incident_merge_gap_s`` apart (same boot) are one incident. For each incident we record how
long and how bad it was, swap activity across it, pytest concurrency, limiter refusals, the
largest process groups at its worst moment, and which runaway groups (see
``sampler.runaway``) overlapped it. The resulting *pattern* is a label for what was present,
not a claim about what produced the pressure.

The collector materializes closed incidents into ``pressure_incident`` every few minutes, so
they outlive the 14-day sample retention. Reports merge stored incidents with any detected
from samples that are not stored yet (e.g. one still in progress).
"""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from dataclasses import dataclass, field

from agentprof import clock
from agentprof.config import Config
from agentprof.sampler.runaway import ProcRec, RunawayTracker

WARNING = 2
CRITICAL = 4
RUNAWAY_LOOKBACK_S = 300  # a runaway that ended up to 5 min before an incident still counts
REFUSAL_GRACE_S = 60
TOP_GROUPS = 5
TEST_LOAD_RUNS = 4

_SAMPLE_COLS = (
    "ts_utc, boot_id, os_pressure_level, mem_available_u64, compressor_bytes_u64, "
    "swapin_bytes_cum_u64, swapout_bytes_cum_u64, pytest_runs, pytest_workers, cpu_percent"
)


@dataclass
class _Open:
    boot_id: int | None
    start_ts: str
    start_epoch: float
    base: sqlite3.Row | None  # last sample before the incident (swap baseline)
    last_ts: str = ""
    last_epoch: float = 0.0
    last_row: sqlite3.Row | None = None
    n_stress: int = 0
    n_warn: int = 0
    n_hot: int = 0
    max_cpu_avg: float | None = None
    n_crit: int = 0
    max_level: int = 0
    worst_ts: str | None = None
    min_avail: int | None = None
    max_comp: int | None = None
    max_runs: int | None = None
    max_workers: int | None = None
    extra: dict = field(default_factory=dict)


def _max(a, b):
    return b if a is None else (a if b is None else max(a, b))


def _delta(end: sqlite3.Row | None, base: sqlite3.Row | None, col: str) -> int | None:
    if end is None or base is None or end["boot_id"] != base["boot_id"]:
        return None
    a, b = end[col], base[col]
    if a is None or b is None or a < b:
        return None
    return int(a - b)


def detect(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    after_utc: str | None = None,
    until_utc: str | None = None,
) -> list[dict]:
    """Incidents from ``host_sample`` with ``after_utc < ts_utc <= until_utc``.

    Each dict has the ``pressure_incident`` columns plus ``closed`` (no warning sample within
    the merge gap before the newest sample considered, so the incident cannot grow).
    """
    interval = cfg.collect.host_interval_s
    rc = cfg.runaway
    gap = rc.incident_merge_gap_s
    window = rc.incident_cpu_window_s
    # Read one CPU window before `after_utc` so the rolling mean is warm at the boundary;
    # incidents still only start after it.
    lead = _shift(after_utc, -window) if after_utc else ""
    q = f"SELECT {_SAMPLE_COLS} FROM host_sample WHERE ts_utc > ? AND ts_utc <= ? ORDER BY ts_utc"
    rows = conn.execute(q, (lead, until_utc or "9999")).fetchall()
    out: list[dict] = []
    cur: _Open | None = None
    prev: sqlite3.Row | None = None
    newest_epoch = 0.0
    cpu_q: deque[tuple[float, float]] = deque()
    cpu_sum = 0.0
    min_n = max(1, int(window / interval * 0.8))  # need most of the window to judge
    for r in rows:
        ep = clock.parse_utc(r["ts_utc"])
        newest_epoch = ep
        level = r["os_pressure_level"] or 0
        if prev is not None and prev["boot_id"] != r["boot_id"]:
            cpu_q.clear()
            cpu_sum = 0.0
        cpu = r["cpu_percent"]
        if cpu is not None:
            cpu_q.append((ep, cpu))
            cpu_sum += cpu
        while cpu_q and ep - cpu_q[0][0] >= window:
            cpu_sum -= cpu_q.popleft()[1]
        cpu_avg = cpu_sum / len(cpu_q) if len(cpu_q) >= min_n else None
        hot = cpu_avg is not None and cpu_avg >= rc.incident_cpu_percent
        in_range = after_utc is None or r["ts_utc"] > after_utc
        if level >= WARNING or hot:
            if cur is not None and (cur.boot_id != r["boot_id"] or ep - cur.last_epoch > gap):
                out.append(_finish(cur, interval))
                cur = None
            if cur is None and not in_range:
                prev = r
                continue
            if cur is None:
                base = prev if prev is not None and prev["boot_id"] == r["boot_id"] else None
                cur = _Open(boot_id=r["boot_id"], start_ts=r["ts_utc"], start_epoch=ep, base=base)
            cur.last_ts, cur.last_epoch, cur.last_row = r["ts_utc"], ep, r
            cur.n_stress += 1
            cur.n_warn += 1 if level >= WARNING else 0
            cur.n_hot += 1 if hot else 0
            cur.max_cpu_avg = _max(cur.max_cpu_avg, cpu_avg)
            cur.n_crit += 1 if level >= CRITICAL else 0
            cur.max_level = max(cur.max_level, level)
            avail = r["mem_available_u64"]
            if avail is not None and (cur.min_avail is None or avail < cur.min_avail):
                cur.min_avail, cur.worst_ts = avail, r["ts_utc"]
            if cur.worst_ts is None:
                cur.worst_ts = r["ts_utc"]
            cur.max_comp = _max(cur.max_comp, r["compressor_bytes_u64"])
            cur.max_runs = _max(cur.max_runs, r["pytest_runs"])
            cur.max_workers = _max(cur.max_workers, r["pytest_workers"])
        elif cur is not None and (cur.boot_id != r["boot_id"] or ep - cur.last_epoch > gap):
            out.append(_finish(cur, interval))
            cur = None
        prev = r
    if cur is not None:
        out.append(_finish(cur, interval))
    for inc in out:
        inc["closed"] = newest_epoch - clock.parse_utc(inc["end_ts"]) > gap
    return out


def _finish(c: _Open, interval: float) -> dict:
    return {
        "boot_id": c.boot_id,
        "start_ts": c.start_ts,
        "end_ts": c.last_ts,
        "duration_s": c.n_stress * interval,
        "warning_s": c.n_warn * interval,
        "trigger": "+".join(t for t, n in (("pressure", c.n_warn), ("cpu", c.n_hot)) if n),
        "max_cpu_avg": round(c.max_cpu_avg, 1) if c.max_cpu_avg is not None else None,
        "span_s": c.last_epoch - c.start_epoch,
        "max_level": c.max_level,
        "critical_s": c.n_crit * interval,
        "worst_ts": c.worst_ts,
        "min_available_u64": c.min_avail,
        "max_compressor_u64": c.max_comp,
        "swapin_bytes_u64": _delta(c.last_row, c.base, "swapin_bytes_cum_u64"),
        "swapout_bytes_u64": _delta(c.last_row, c.base, "swapout_bytes_cum_u64"),
        "max_pytest_runs": c.max_runs,
        "max_pytest_workers": c.max_workers,
    }


def has_tables(conn: sqlite3.Connection) -> bool:
    """False on a database the collector has not migrated yet (reports open read-only)."""
    n = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('runaway', 'pressure_incident')"
    ).fetchone()[0]
    return n == 2


TOP_GROUPS_WINDOW_S = 120


def _shift(ts: str, seconds: float) -> str:
    return clock.format_utc(int((clock.parse_utc(ts) + seconds) * 1e9))


def enrich(conn: sqlite3.Connection, inc: dict) -> dict:
    """Add refusals, top groups at the worst moment, overlapping runaways and the pattern."""
    start, end = inc["start_ts"], inc["end_ts"]
    end_grace = _shift(end, REFUSAL_GRACE_S)
    r = conn.execute(
        "SELECT COUNT(*), SUM(reason = 'memory_pressure') FROM gate_event "
        "WHERE decision = 'rejected' AND ts_utc >= ? AND ts_utc <= ?",
        (start, end_grace),
    ).fetchone()
    inc["refusals_total"] = int(r[0] or 0)
    inc["refusals_memory_pressure"] = int(r[1] or 0)

    top: list[dict] = []
    worst = inc.get("worst_ts")
    if worst:
        # The newest full process scan at or before the worst moment. System daemons are
        # stored at their own times (pgid -1, sysprocs.py); a scan made only of them must not
        # stand in for the whole machine (12-22: an incident listed mds_stores alone). Full
        # scans can be a minute or more apart under load, hence the wider window.
        t = conn.execute(
            "SELECT MAX(ts_utc) FROM process_sample WHERE ts_utc <= ? AND ts_utc >= ? "
            "AND pgid != -1",
            (worst, _shift(worst, -TOP_GROUPS_WINDOW_S)),
        ).fetchone()[0]
        if t:
            for name, fp, n in conn.execute(
                # System daemons (sampled every few cycles via ps) may lack a footprint; their
                # resident size stands in. Their latest row within 30 s is used.
                "SELECT name, SUM(COALESCE(phys_footprint_u64, rss_u64)) AS fp, COUNT(*) "
                "FROM process_sample WHERE (ts_utc = ? OR (pgid = -1 AND ts_utc IN ("
                "  SELECT MAX(ts_utc) FROM process_sample WHERE pgid = -1 AND ts_utc <= ? "
                "  AND ts_utc >= ?))) "
                "AND COALESCE(phys_footprint_u64, rss_u64) IS NOT NULL "
                "GROUP BY name ORDER BY fp DESC LIMIT ?",
                (t, worst, _shift(worst, -TOP_GROUPS_WINDOW_S), TOP_GROUPS),
            ):
                top.append({"name": name, "footprint_u64": int(fp or 0), "n": int(n)})
    inc["top_groups_json"] = json.dumps(top)

    ids, kinds = [], set()
    overlapping = (
        conn.execute(
            "SELECT id, kind FROM runaway WHERE first_seen_ts <= ? AND last_seen_ts >= ? "
            "ORDER BY first_seen_ts",
            (end, _shift(start, -RUNAWAY_LOOKBACK_S)),
        )
        if has_tables(conn)
        else []
    )
    for rid, kind in overlapping:
        ids.append(int(rid))
        kinds.add(kind)
    inc["runaway_ids_json"] = json.dumps(ids)
    if "spike" in kinds:
        inc["pattern"] = "runaway-spike"
    elif "leak" in kinds:
        inc["pattern"] = "runaway-leak"
    elif inc.get("max_pytest_runs") is None:
        # No complete process walk in the window (each was cut short under swap, or failed):
        # the test load is unknown, not low.
        inc["pattern"] = "unknown-load"
    elif inc["max_pytest_runs"] >= TEST_LOAD_RUNS:
        inc["pattern"] = "test-load"
    else:
        inc["pattern"] = "many-processes"
    return inc


def materialize(store, cfg: Config) -> int:
    """Store every closed incident newer than the last stored one. Own transaction."""
    conn = store.conn
    last = conn.execute(
        "SELECT MAX(end_ts) FROM pressure_incident WHERE host_id = ?", (store.host_id,)
    ).fetchone()[0]
    found = [i for i in detect(conn, cfg, after_utc=last) if i["closed"]]
    if not found:
        return 0
    store.begin()
    try:
        for inc in found:
            store.upsert_incident(enrich(conn, inc))
        store.commit()
    except Exception:
        store.rollback()
        raise
    return len(found)


def backfill_runaways(store, cfg: Config) -> int:
    """Replay stored process samples through the runaway tracker (one-time, at upgrade).

    Only processes that were stored (interesting) are visible, so group sizes are lower
    bounds and ``is_pytest`` is unknown. Rows are marked ``source = 'backfill'``.
    """
    conn = store.conn
    tracker = RunawayTracker(cfg.runaway, source="backfill")
    found: dict[tuple[int, int], dict] = {}
    batch: list[ProcRec] = []
    cur_ts, cur_boot = None, None

    def flush() -> None:
        if cur_ts is None:
            return
        rows, _ = tracker.observe(cur_ts, clock.parse_utc(cur_ts), cur_boot, batch, None)
        for row in rows:
            found[(row["root_pid"], row["root_ctime_ns"])] = row

    q = (
        "SELECT ts_utc, boot_id, pid, ppid, ctime_mono_ns, name, phys_footprint_u64, "
        "num_threads FROM process_sample WHERE phys_footprint_u64 IS NOT NULL "
        "ORDER BY ts_utc, id"
    )
    for r in conn.execute(q):
        if r["ts_utc"] != cur_ts:
            flush()
            batch = []
            cur_ts, cur_boot = r["ts_utc"], r["boot_id"]
        batch.append(
            ProcRec(
                pid=r["pid"],
                ppid=r["ppid"] or 0,
                ctime_ns=r["ctime_mono_ns"] or 0,
                name=r["name"] or "?",
                footprint=r["phys_footprint_u64"],
                threads=r["num_threads"],
            )
        )
    flush()
    if found:
        store.begin()
        try:
            store.upsert_runaways(found.values())
            store.commit()
        except Exception:
            store.rollback()
            raise
    return len(found)


BACKFILL_META_KEY = "incidents_backfilled"


def backfill_once(store, cfg: Config) -> dict | None:
    """Run the one-time backfill if it has not run on this database yet."""
    if store.meta(BACKFILL_META_KEY):
        return None
    runaways = backfill_runaways(store, cfg)
    incidents = materialize(store, cfg)
    store.set_meta(BACKFILL_META_KEY, clock.utc_now())
    return {"runaways": runaways, "incidents": incidents}


def load(conn: sqlite3.Connection, cfg: Config, start_utc: str, end_utc: str) -> list[dict]:
    """Stored incidents in the window, plus any detected from samples but not stored yet."""
    out: dict[str, dict] = {}
    stored = (
        conn.execute(
            "SELECT * FROM pressure_incident WHERE start_ts >= ? AND start_ts <= ? "
            "ORDER BY start_ts",
            (start_utc, end_utc),
        )
        if has_tables(conn)
        else []
    )
    for r in stored:
        d = dict(r)
        d["closed"] = True
        out[d["start_ts"]] = d
    last = max((d["end_ts"] for d in out.values()), default=None)
    after = max(filter(None, [last, _shift(start_utc, -1e-6)]))
    for inc in detect(conn, cfg, after_utc=after, until_utc=end_utc):
        if inc["start_ts"] not in out:
            out[inc["start_ts"]] = enrich(conn, inc)
    return [out[k] for k in sorted(out)]


def load_runaways(conn: sqlite3.Connection, start_utc: str, end_utc: str) -> list[dict]:
    if not has_tables(conn):
        return []
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM runaway WHERE last_seen_ts >= ? AND first_seen_ts <= ? "
            "ORDER BY first_seen_ts",
            (start_utc, end_utc),
        )
    ]
