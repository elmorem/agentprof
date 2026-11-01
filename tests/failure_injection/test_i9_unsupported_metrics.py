"""§I.9 Partial or unsupported metrics: absent (NULL / "unsupported"), never zero."""

from __future__ import annotations

from agentprof.analysis import pressure
from agentprof.sampler.host import HostSampler
from fakes import FakePsutilHost, fake_run


def test_failing_metrics_are_null_not_zero(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    ps = FakePsutilHost(
        cpu_percent=NotImplementedError(),
        disk_io_counters=AttributeError("busy_time"),
        swap_memory=RuntimeError("x"),
    )
    h = HostSampler(run_cmd=fake_run(), psutil_mod=ps)
    row = h.sample("t", 1, "h")
    for key in (
        "cpu_percent",
        "cpu_percent_max_core",
        "disk_read_bytes_cum_u64",
        "disk_write_ms_cum_u64",
    ):
        assert row.get(key) is None, f"{key} must be absent, not zero"
    assert row["disk_busy_available"] == 0
    assert h.failures["cpu_percent"] == 1 and h.failures["disk_io_counters"] == 1


def test_vm_stat_failure_degrades_pressure_source(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    h = HostSampler(run_cmd=fake_run(fail=("vm_stat",)), psutil_mod=FakePsutilHost())
    row = h.sample("t", 1, "h")
    assert row.get("compressor_bytes_u64") is None and row.get("swapin_bytes_cum_u64") is None
    assert row["pressure_source"] == pressure.SOURCE_DEGRADED
    assert row["pressure_index"] is not None


def test_no_memory_info_means_no_pressure_index(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    h = HostSampler(run_cmd=fake_run(), psutil_mod=FakePsutilHost(virtual_memory=OSError()))
    row = h.sample("t", 1, "h")
    assert row["pressure_index"] is None and row["pressure_source"] is None


def test_report_says_unsupported_for_absent_metrics(store):
    from agentprof import config
    from agentprof.analysis import report

    rep = report.build(store.conn, config.load(), kind="daily")
    assert "Per-process disk I/O | unsupported on macOS — absent, not zero" in rep.markdown
    assert "CPU pressure stall (PSI) | unsupported" in rep.markdown
