from agentprof.analysis import pressure
from agentprof.sampler.host import HostSampler, parse_swapusage, parse_vm_stat
from fakes import SWAPUSAGE, VM_STAT, FakePsutilHost, fake_run


def test_parse_vm_stat():
    d = parse_vm_stat(VM_STAT)
    assert d["page_size"] == 16384
    assert d["Pages occupied by compressor"] == 725419
    assert d["Swapins"] == 6564042 and d["Translation faults"] == 65895326813


def test_parse_swapusage():
    total, used = parse_swapusage(SWAPUSAGE)
    assert total == 9216 * 2**20 and abs(used - 8137.56 * 2**20) < 1


def test_host_sample_fields(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    h = HostSampler(run_cmd=fake_run(), psutil_mod=FakePsutilHost())
    row = h.sample("2026-01-01T00:00:00.000000Z", 1, "h")
    assert row["cpu_percent"] == 25.0 and row["cpu_percent_max_core"] == 50.0
    assert row["compressor_bytes_u64"] == 725419 * 16384
    assert row["swapin_bytes_cum_u64"] == 6564042 * 16384, "swap activity from vm_stat Swapins"
    assert row["pagein_cum_u64"] == 319077154, "page-ins stored separately from swap"
    assert row["swap_total_u64"] == 9216 * 2**20
    assert row["disk_busy_available"] == 0, "busy_time unsupported on macOS"
    assert row["pressure_source"] == pressure.SOURCE_FULL
    assert 0 <= row["pressure_index"] <= 100


def test_pressure_index_rises_with_swap_activity():
    base = {
        "mem_total_u64": 100,
        "mem_available_u64": 40,
        "compressor_bytes_u64": 10,
        "compress_cum_u64": 0,
        "swapin_bytes_cum_u64": 0,
        "swapout_bytes_cum_u64": 0,
    }
    quiet = {**base}
    busy = {**base, "swapin_bytes_cum_u64": 200 * 2**20, "compress_cum_u64": 100_000}
    i_quiet, _ = pressure.compute(quiet, base, 5.0, 16384)
    i_busy, _ = pressure.compute(busy, base, 5.0, 16384)
    assert i_busy > i_quiet
    # A counter going backwards (reboot) is unknown, not negative.
    i_reset, _ = pressure.compute(base, busy, 5.0, 16384)
    assert i_reset >= 0
