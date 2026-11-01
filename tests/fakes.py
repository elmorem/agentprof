"""Fake psutil / Docker objects for sampler tests."""

from __future__ import annotations

from types import SimpleNamespace

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   155464.
Pages active:                                1461207.
Pages inactive:                              1403189.
Pages speculative:                             56671.
Pages wired down:                             329417.
"Translation faults":                    65895326813.
Pages stored in compressor:                  2168335.
Pages occupied by compressor:                 725419.
Decompressions:                           5236719570.
Compressions:                             9272316650.
Pageins:                                   319077154.
Pageouts:                                    1658851.
Swapins:                                     6564042.
Swapouts:                                    8573906.
"""
SWAPUSAGE = "vm.swapusage: total = 9216.00M  used = 8137.56M  free = 1078.44M  (encrypted)"


class FakePsutilHost:
    """Configurable psutil stand-in for HostSampler; set attributes to exceptions to fail."""

    def __init__(self, **fail):
        self.fail = fail

    def _maybe(self, name, value):
        exc = self.fail.get(name)
        if exc is not None:
            raise exc
        return value

    def boot_time(self):
        return self._maybe("boot_time", 1_700_000_000.0)

    def cpu_percent(self, percpu=False):
        return self._maybe("cpu_percent", [10.0, 50.0, 30.0, 10.0])

    def virtual_memory(self):
        return self._maybe(
            "virtual_memory",
            SimpleNamespace(
                total=64 * 2**30,
                available=24 * 2**30,
                free=2 * 2**30,
                active=22 * 2**30,
                inactive=21 * 2**30,
                wired=5 * 2**30,
            ),
        )

    def swap_memory(self):
        return self._maybe(
            "swap_memory", SimpleNamespace(total=9 * 2**30, used=8 * 2**30, sin=1, sout=2)
        )

    def disk_io_counters(self):
        # macOS shape: no busy_time attribute.
        return self._maybe(
            "disk_io_counters",
            SimpleNamespace(read_bytes=1000, write_bytes=2000, read_time=10, write_time=20),
        )


def fake_run(vm_stat=VM_STAT, swapusage=SWAPUSAGE, fail=()):
    def _run(cmd):
        if cmd[0] in fail:
            raise OSError("boom")
        if cmd[0] == "vm_stat":
            return vm_stat
        if cmd[:2] == ["sysctl", "vm.swapusage"]:
            return swapusage
        raise AssertionError(f"unexpected command {cmd}")

    return _run


class FakeProc:
    def __init__(self, info, uss=None, exe="/usr/bin/x"):
        self.info = info
        self.pid = info["pid"]
        self._uss = uss
        self._exe = exe

    def exe(self):
        return self._exe

    def cmdline(self):
        return [self._exe, "--token=sekrit123456"]

    def create_time(self):
        return self.info["create_time"]

    def memory_full_info(self):
        if self._uss is None:
            import psutil

            raise psutil.AccessDenied(self.pid)
        return SimpleNamespace(uss=self._uss)


def proc_info(pid, ppid, ctime, *, uid=501, cpu=(1.0, 0.5), rss=50 * 2**20, name="python3"):
    return {
        "pid": pid,
        "ppid": ppid,
        "name": name,
        "create_time": ctime,
        "status": "running",
        "num_threads": 4,
        "cpu_times": SimpleNamespace(user=cpu[0], system=cpu[1]),
        "memory_info": SimpleNamespace(rss=rss, vms=rss * 4),
        "uids": SimpleNamespace(real=uid),
    }


class FakePsutilProcs:
    def __init__(self, procs: list[FakeProc]):
        self.procs = {p.pid: p for p in procs}

    def process_iter(self, attrs=None, ad_value=None):
        return iter(list(self.procs.values()))

    def Process(self, pid):
        if pid not in self.procs:
            import psutil

            raise psutil.NoSuchProcess(pid)
        return self.procs[pid]


class FakeDocker:
    """Transport stand-in: set ``down=True`` or an exception to simulate outages."""

    def __init__(self):
        self.down: Exception | None = None
        self.cpu = 1_000_000_000
        self.system = 100_000_000_000
        self.calls = 0

    def factory(self, _path):
        return self

    def get(self, path):
        self.calls += 1
        if self.down is not None:
            raise self.down
        if path.endswith("/_ping"):
            return "OK"
        if path.endswith("/containers/json"):
            return [
                {
                    "Id": "abc123def4567890",
                    "Names": ["/pg-test"],
                    "Image": "postgis/postgis:16-3.4@sha256:dead",
                }
            ]
        self.cpu += 500_000_000
        self.system += 10_000_000_000
        return {
            "cpu_stats": {
                "cpu_usage": {"total_usage": self.cpu},
                "system_cpu_usage": self.system,
                "online_cpus": 4,
            },
            "memory_stats": {
                "usage": 300 * 2**20,
                "limit": 8 * 2**30,
                "stats": {"inactive_file": 100 * 2**20},
            },
            "pids_stats": {"current": 12},
            "networks": {"eth0": {"rx_bytes": 10, "tx_bytes": 20}},
            "blkio_stats": {
                "io_service_bytes_recursive": [
                    {"op": "read", "value": 5},
                    {"op": "write", "value": 7},
                ]
            },
        }
