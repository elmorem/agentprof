"""Process sampler: attribution, PID reuse (§I.4a), thresholds, absent-vs-zero."""

from __future__ import annotations

import ast
from pathlib import Path

from agentprof.sampler import procs as procs_mod
from agentprof.sampler.procs import ActiveJob, FastMacWalker, ProcessSampler, is_docker_vm
from fakes import FakeProc, FakePsutilProcs, proc_info

T0 = 1_800_000_000.0
JOB = ActiveJob(job_id="job-1", pgid=100, requested_epoch=T0)


def sampler(plist, pgids, **kw):
    # Fake pids must never be looked up in the real kernel: a live process that happens to
    # have the same pid would make footprint-based thresholds machine-dependent.
    kw.setdefault("footprint_fn", lambda _pid: None)
    return ProcessSampler(
        psutil_mod=FakePsutilProcs(plist),
        getpgid=lambda pid: pgids[pid],
        uid=501,
        fast_path=False,
        **kw,
    )


def rows_by_pid(rows):
    return {r["pid"]: r for r in rows}


def test_pgid_attribution_and_descendant_walk():
    plist = [
        FakeProc(proc_info(100, 1, T0 + 0.1)),  # job leader
        FakeProc(proc_info(101, 100, T0 + 0.2)),  # same pgid (xdist worker)
        FakeProc(proc_info(102, 101, T0 + 0.3)),  # setsid'd daemon: own pgid, still a descendant
        FakeProc(proc_info(200, 1, T0 - 500, rss=500 * 2**20)),  # unrelated, big
    ]
    pg = {100: 100, 101: 100, 102: 102, 200: 200}
    rows, st = sampler(plist, pg).sample("t", 1, "h", 1, [JOB])
    r = rows_by_pid(rows)
    assert r[100]["attribution"] == "pgid" and r[101]["job_id"] == "job-1"
    assert r[102]["attribution"] == "descendant-walk" and r[102]["job_id"] == "job-1"
    assert r[200]["job_id"] is None and r[200]["attribution"] == "none"
    assert st.n_seen == 4


def test_pid_reuse_never_attributed():
    """A process in the job's pgid number but created before the job request is a reused
    pid (or pgid) and must not be attributed (identity = (pid, ctime))."""
    plist = [
        FakeProc(proc_info(100, 1, T0 - 3600)),  # old process that happens to have pgid 100
        FakeProc(proc_info(150, 100, T0 + 1)),  # child of the *old* pid 100
    ]
    rows, _ = sampler(plist, {100: 100, 150: 150}, min_rss_mb=0).sample("t", 1, "h", 1, [JOB])
    r = rows_by_pid(rows)
    assert r[100]["job_id"] is None
    assert r[150]["job_id"] is None, "descendant of a pre-job process with a reused pid"


def test_other_users_processes_not_detailed():
    plist = [FakeProc(proc_info(300, 1, T0, uid=0, rss=900 * 2**20))]
    rows, st = sampler(plist, {300: 300}).sample("t", 1, "h", 1, [])
    assert rows == [] and st.n_seen == 1 and st.n_own == 0


def test_interesting_thresholds_and_cpu_delta():
    small = proc_info(400, 1, T0, rss=10 * 2**20, cpu=(1.0, 0.0))
    p = FakeProc(small)
    s = sampler([p], {400: 400}, min_cpu_percent=5.0, min_rss_mb=200)
    rows, _ = s.sample("t", 1_000_000_000, "h", 1, [])
    assert rows == [], "idle, small, unattributed -> not stored"
    small["cpu_times"].user = 2.0  # +1 s CPU over 1 s -> 100 %
    rows, _ = s.sample("t", 2_000_000_000, "h", 1, [])
    assert [r["pid"] for r in rows] == [400]


def test_docker_vm_always_interesting():
    p = FakeProc(proc_info(500, 1, T0, rss=1, name="com.docker.virtualization"))
    rows, _ = sampler([p], {500: 500}).sample("t", 1, "h", 1, [])
    assert rows and is_docker_vm(rows[0]["name"])
    assert is_docker_vm("com.apple.Virtualization.VirtualMachine")
    assert not is_docker_vm("python3")


def test_uss_absent_not_zero_and_not_retried():
    p = FakeProc(proc_info(600, 1, T0, rss=900 * 2**20), uss=None)
    s = sampler([p], {600: 600}, uss_every_n=1)
    rows, st = s.sample("t", 1, "h", 1, [])
    assert rows[0]["uss_u64"] is None and rows[0]["uss_sampled"] == 0
    assert st.uss_attempted == 1 and st.uss_success == 0
    _, st2 = s.sample("t", 2, "h", 1, [])
    assert st2.uss_attempted == 0, "denied identities are not retried"


def test_cmdline_only_with_opt_in_and_redacted():
    p = FakeProc(proc_info(700, 1, T0, rss=900 * 2**20))
    rows, _ = sampler([p], {700: 700}).sample("t", 1, "h", 1, [])
    assert rows[0]["cmdline_redacted"] is None
    rows, _ = sampler([p], {700: 700}, store_cmdline=True).sample("t", 1, "h", 1, [])
    assert "sekrit123456" not in rows[0]["cmdline_redacted"]


def test_exe_is_hashed_never_raw():
    p = FakeProc(proc_info(800, 1, T0, rss=900 * 2**20), exe="/Users/me/secret/project/bin/tool")
    rows, _ = sampler([p], {800: 800}).sample("t", 1, "h", 1, [])
    assert len(rows[0]["exe_hash"]) == 12 and "/Users" not in rows[0]["exe_hash"]


def test_no_per_process_disk_io_anywhere():
    """§B.2: per-process disk I/O is unsupported on macOS; never call or store it."""
    src = Path(procs_mod.__file__).read_text()
    tree = ast.parse(src)
    calls = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "io_counters" not in calls
    from agentprof.store import PROCESS_SAMPLE_COLUMNS

    assert not any("io" in c and "disk" in c for c in PROCESS_SAMPLE_COLUMNS)


def test_fast_walker_rejects_mismatch(monkeypatch):
    """create() validates the private C extension against psutil's public API."""
    import types

    import psutil

    class BadCext:
        def proc_kinfo_oneshot(self, pid):
            return (0, 0, 0, 0, 0, 0, 0, 0, 0.0, 0, "wrong")

        def proc_pidtaskinfo_oneshot(self, pid):
            return (0, 0, 0, 0, 0, 0, 0)

    monkeypatch.setattr(
        psutil, "_psosx", types.SimpleNamespace(cext=BadCext(), PROC_STATUSES={}), raising=False
    )
    assert FastMacWalker.create(psutil, 501) is None


def test_fast_walker_matches_public_api_on_this_machine():
    import os
    import sys

    import psutil
    import pytest

    if sys.platform != "darwin":
        pytest.skip("macOS only")
    w = FastMacWalker.create(psutil, os.getuid())
    assert w is not None, "fast path validation failed on this psutil version"
    mine = {pid: info for pid, info in w.iter() if pid == os.getpid()}
    info = mine[os.getpid()]
    me = psutil.Process()
    assert info["ppid"] == me.ppid() and info["name"] == me.name()
    assert abs(info["memory_info"].rss - me.memory_info().rss) < 64 * 2**20


def test_idle_large_processes_stored_at_reduced_cadence():
    big_idle = proc_info(900, 1, T0, rss=900 * 2**20, cpu=(1.0, 0.0))
    busy = proc_info(901, 1, T0, rss=10 * 2**20, cpu=(1.0, 0.0))
    s = sampler([FakeProc(big_idle), FakeProc(busy)], {900: 900, 901: 901}, idle_every_n=3)
    stored = []
    for cycle in range(1, 7):
        busy["cpu_times"].user += 1.0  # 100 % of a core every cycle
        rows, st = s.sample("t", cycle * 1_000_000_000, "h", 1, [])
        stored.append(sorted(r["pid"] for r in rows))
        assert st.n_interesting == (1 if cycle == 1 else 2)
    # idle-large: first sighting (cycle 1) and every 3rd cycle; busy: every cycle once active
    assert stored == [[900], [901], [900, 901], [901], [901], [900, 901]]


def test_fast_walker_extends_truncated_names(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    import time

    import psutil
    import pytest

    if sys.platform != "darwin":
        pytest.skip("macOS only")
    # Apple platform binaries (e.g. /bin/sleep) hide their argv, so psutil's public name()
    # stays truncated for them too; use a long-named link to a non-platform interpreter.
    # (Framework Python re-execs as "Python", so use ruff's native binary instead.)
    ruff = os.path.join(os.path.dirname(sys.executable), "ruff")
    if not os.path.exists(ruff):
        pytest.skip("ruff binary not available")
    exe = tmp_path / "averyveryverylongprocessname"
    shutil.copy(ruff, exe)  # a copy, not a symlink: the kernel names symlinked execs by target
    p = subprocess.Popen(
        [str(exe), "server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.3)
    try:
        w = FastMacWalker.create(psutil, os.getuid())
        names = {pid: info["name"] for pid, info in w.iter()}
        assert names[p.pid] == psutil.Process(p.pid).name() == "averyveryverylongprocessname"
    finally:
        p.kill()
        p.wait()


def test_compressed_process_is_visible_through_footprint():
    """A leaking xdist worker can have ~60 MB resident but ~13 GB of footprint (compressed
    and swapped memory). It must be stored and reported to runaway detection."""
    gib = 1024**3
    plist = [
        FakeProc(proc_info(30, 1, T0, cpu=(0.0, 0.0), rss=60 * 2**20, name="Python")),
        FakeProc(proc_info(31, 30, T0, cpu=(0.0, 0.0), rss=60 * 2**20, name="Python")),
    ]
    fps = {30: 19 * gib, 31: 13 * gib}
    s = ProcessSampler(
        psutil_mod=FakePsutilProcs(plist),
        getpgid=lambda pid: 30,
        uid=501,
        fast_path=False,
        footprint_fn=fps.get,
    )
    rows, st = s.sample("t", 1, "h", 1, [])
    r = rows_by_pid(rows)
    assert set(r) == {30, 31}, "stored because footprint exceeds the resident threshold"
    assert r[31]["phys_footprint_u64"] == 13 * gib
    assert {p.pid: p.footprint for p in st.procs} == fps
    assert st.procs[1].ppid == 30 and st.procs[1].ctime_ns == int(T0 * 1e9)


def _counting_clock():
    """A monotonic clock that advances 1 s per read: the sampler reads it once per process in
    each loop, so a budget of N seconds is a budget of about N clock reads."""
    n = {"t": -1}

    def mono():
        n["t"] += 1
        return float(n["t"])

    return mono


def _twenty_big():
    plist = [FakeProc(proc_info(1000 + i, 1, T0, rss=900 * 2**20)) for i in range(20)]
    return plist, {1000 + i: 1000 + i for i in range(20)}


def test_walk_cut_short_keeps_state_and_next_walk_resumes_where_it_stopped():
    plist, pgids = _twenty_big()
    s = sampler(plist, pgids, mono_fn=_counting_clock())
    _rows, st = s.sample("t", 1, "h", 1, [])  # no budget yet: a full walk fills the caches
    assert not st.truncated and st.n_seen == 20
    full_stored, full_cpu = set(s._prev_stored), set(s._prev_cpu)
    assert len(full_stored) == 20

    s.budget_s = 6.5  # the deadline passes after 6 processes of the walk
    _rows, st = s.sample("t", 2, "h", 1, [])
    assert st.truncated_phase == "walk"
    assert st.n_seen == 6 and [r.pid for r in st.procs] == list(range(1000, 1006))
    assert s._prev_stored == full_stored and set(s._prev_cpu) == full_cpu, (
        "identities the cut walk never reached are not forgotten"
    )

    _rows, st = s.sample("t", 3, "h", 1, [])
    assert [r.pid for r in st.procs] == list(range(1006, 1012)), "resumes at the next pid"
    _rows, st = s.sample("t", 4, "h", 1, [])
    assert [r.pid for r in st.procs] == list(range(1012, 1018))
    _rows, st = s.sample("t", 5, "h", 1, [])
    assert [r.pid for r in st.procs] == [1018, 1019, 1000, 1001, 1002, 1003], "wraps around"

    s.budget_s = None
    _rows, st = s.sample("t", 9, "h", 1, [])
    assert not st.truncated and st.n_seen == 20 and s._resume_pid == 0


def test_rows_phase_cut_keeps_complete_counts():
    plist, pgids = _twenty_big()
    # 1 read to set the deadline + 20 in the walk; the row loop then gets 5 more.
    s = sampler(plist, pgids, budget_s=25.5, mono_fn=_counting_clock())
    rows, st = s.sample("t", 1, "h", 1, [])
    assert st.truncated_phase == "rows"
    assert st.n_seen == 20 and len(st.procs) == 20, "the process list itself is complete"
    assert len(rows) == 5
    assert s._resume_pid == 0, "a complete walk starts from the beginning next time"


def test_no_budget_means_no_limit():
    clock_reads = []
    s = sampler([FakeProc(proc_info(1100, 1, T0))], {1100: 1100}, budget_s=0,
                mono_fn=lambda: clock_reads.append(1) or 0.0)  # fmt: skip
    _rows, st = s.sample("t", 1, "h", 1, [])
    assert not st.truncated and st.n_seen == 1 and clock_reads == []


def test_rotate_from():
    assert procs_mod.rotate_from([1, 3, 5, 7], 0, key=int) == [1, 3, 5, 7]
    assert procs_mod.rotate_from([1, 3, 5, 7], 4, key=int) == [5, 7, 1, 3]
    assert procs_mod.rotate_from([1, 3, 5, 7], 5, key=int) == [5, 7, 1, 3]
    assert procs_mod.rotate_from([1, 3, 5, 7], 9, key=int) == [1, 3, 5, 7]
