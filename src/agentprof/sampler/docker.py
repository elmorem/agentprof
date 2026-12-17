"""Docker container sampler (spec §B.2, §E.3, decision #10).

* Talks to the Docker Engine API over its **Unix socket** using only the standard library
  (``http.client`` over ``AF_UNIX``); falls back to ``docker stats --no-stream``.
* ``/_ping`` is the cheap liveness probe. On failure the poll interval backs off
  exponentially (base -> 2x -> 4x ... capped at ``max_backoff_s``). Docker being absent or
  stopped (or paused by Resource Saver) is a normal state: logged on state *changes* only.
* CPU% is computed client-side from raw counter deltas between polls (``one-shot=true``
  returns no ``precpu_stats``). Memory used = usage - inactive_file (cgroup v2; v1 uses
  total_inactive_file).
* Container numbers overlap the Docker VM's host-process numbers. They are stored in a
  separate table and **never summed** with host process data.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path

API_VERSION = "v1.41"  # first version with one-shot stats

_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([kKMGTP]?i?B)?\s*$")
_SIZE_UNITS = {
    None: 1,
    "B": 1,
    "kB": 1000,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "KiB": 1024,
    "kiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
}


def current_context_socket(docker_dir: Path | None = None) -> str | None:
    """Unix socket of the docker CLI's current context (``docker context use``), if any.

    Without this the sampler missed a context whose socket is not at a well-known path (here
    ``dockerbox``, a remote engine forwarded to ~/.dockerbox/docker.sock) and fell back to
    ``docker stats --no-stream`` every poll. Over that forwarded socket each such call left one
    connection open on the engine's side: 4 a minute, which filled the box's sshd to its 256
    open-file limit and froze every Docker call there (2026-12-14..17). Reads the CLI's own
    files; never runs ``docker``."""
    d = docker_dir or Path.home() / ".docker"
    try:
        name = json.loads((d / "config.json").read_text()).get("currentContext")
    except (OSError, ValueError):
        return None
    if not name or name == "default":
        return None
    for meta in (d / "contexts" / "meta").glob("*/meta.json"):
        try:
            m = json.loads(meta.read_text())
        except (OSError, ValueError):
            continue
        if m.get("Name") == name:
            host = ((m.get("Endpoints") or {}).get("docker") or {}).get("Host") or ""
            return host[len("unix://") :] if host.startswith("unix://") else None
    return None


def candidate_sockets() -> list[str]:
    out: list[str] = []
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        out.append(host[len("unix://") :])
    ctx = current_context_socket()
    if ctx:
        out.append(ctx)
    home = Path.home()
    for p in (
        home / ".docker" / "run" / "docker.sock",
        Path("/var/run/docker.sock"),
        home / ".orbstack" / "run" / "docker.sock",
        home / ".colima" / "default" / "docker.sock",
        home / ".colima" / "docker.sock",
        home / ".rd" / "docker.sock",
    ):
        out.append(str(p))
    seen: set[str] = set()
    return [p for p in out if not (p in seen or seen.add(p))]


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP over a local Unix-domain socket. Never opens a network (AF_INET) socket."""

    def __init__(self, socket_path: str, timeout: float = 3.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class DockerAPIError(Exception):
    pass


class SocketTransport:
    def __init__(self, socket_path: str, timeout: float = 3.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def get(self, path: str):
        conn = UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            # Connection: close so the engine ends its side too; a kept-alive connection through
            # a forwarded socket stays open on the far end after we close ours.
            conn.request("GET", path, headers={"Host": "docker", "Connection": "close"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status >= 400:
                raise DockerAPIError(f"HTTP {resp.status} for {path.split('?')[0]}")
            if path.endswith("/_ping"):
                return body.decode(errors="replace")
            return json.loads(body)
        finally:
            conn.close()


def strip_image_tag(image: str | None) -> str | None:
    """``registry:5000/team/app:1.2@sha256:..`` -> ``registry:5000/team/app``."""
    if not image:
        return image
    image = image.split("@", 1)[0]
    slash = image.rfind("/")
    colon = image.rfind(":")
    if colon > slash:
        image = image[:colon]
    if image.startswith("sha256:"):
        return "sha256"
    return image


def parse_size(text: str | None) -> int | None:
    if not text:
        return None
    m = _SIZE_RE.match(text)
    if not m:
        return None
    unit = m.group(2)
    mult = _SIZE_UNITS.get(unit, _SIZE_UNITS.get(unit.upper() if unit else None, 1))
    return int(float(m.group(1)) * mult)


def stats_to_row(cid: str, name: str | None, image: str | None, s: dict) -> dict:
    """Map one Engine API stats document to a container_sample row (raw counters)."""
    cpu = (s.get("cpu_stats") or {}).get("cpu_usage") or {}
    mem = s.get("memory_stats") or {}
    mstats = mem.get("stats") or {}
    usage = mem.get("usage")
    inactive = mstats.get("inactive_file", mstats.get("total_inactive_file"))
    used = usage - inactive if (usage is not None and inactive is not None) else usage
    rx = tx = None
    nets = s.get("networks")
    if isinstance(nets, dict):
        rx = sum(int(n.get("rx_bytes", 0)) for n in nets.values())
        tx = sum(int(n.get("tx_bytes", 0)) for n in nets.values())
    rd = wr = None
    blk = (s.get("blkio_stats") or {}).get("io_service_bytes_recursive")
    if isinstance(blk, list):
        rd = sum(int(e.get("value", 0)) for e in blk if str(e.get("op", "")).lower() == "read")
        wr = sum(int(e.get("value", 0)) for e in blk if str(e.get("op", "")).lower() == "write")
    return {
        "container_id": cid[:12],
        "container_name": (name or "").lstrip("/") or None,
        "image": strip_image_tag(image),
        "cpu_percent": None,  # filled from deltas by DockerSampler
        "cpu_cum_ns_u64": cpu.get("total_usage"),
        "mem_usage_u64": used,
        "mem_limit_u64": mem.get("limit"),
        "pids": (s.get("pids_stats") or {}).get("current"),
        "net_rx_bytes_cum_u64": rx,
        "net_tx_bytes_cum_u64": tx,
        "blk_read_bytes_cum_u64": rd,
        "blk_write_bytes_cum_u64": wr,
        "_system_cpu": (s.get("cpu_stats") or {}).get("system_cpu_usage"),
        "_online_cpus": (s.get("cpu_stats") or {}).get("online_cpus")
        or len(cpu.get("percpu_usage") or []),
    }


class DockerSampler:
    def __init__(
        self,
        *,
        interval_s: float = 15.0,
        max_backoff_s: float = 300.0,
        transport_factory: Callable[[str], SocketTransport] | None = None,
        sockets: list[str] | None = None,
        cli_runner: Callable[[list[str]], str] | None = None,
        socket_exists: Callable[[str], bool] = os.path.exists,
    ) -> None:
        self.interval_s = interval_s
        self.max_backoff_s = max_backoff_s
        self.transport_factory = transport_factory or SocketTransport
        self.sockets = sockets if sockets is not None else candidate_sockets()
        self.cli_runner = cli_runner or _run_cli
        self.socket_exists = socket_exists
        self.failures = 0
        self.next_due_mono: int = 0
        self.state = "unknown"  # unknown | ok | unavailable
        self.last_error: str | None = None
        self.socket_path: str | None = None
        self._prev: dict[str, tuple[int, int | None, int]] = {}
        self.transitions: list[tuple[str, str, str | None]] = []  # (old, new, reason)

    # ----------------------------------------------------------------- scheduling
    def current_interval(self) -> float:
        if self.failures == 0:
            return self.interval_s
        return min(self.interval_s * (2 ** (self.failures - 1)) * 2, self.max_backoff_s)

    def due(self, mono_ns: int) -> bool:
        return mono_ns >= self.next_due_mono

    def _set_state(self, new: str, reason: str | None) -> None:
        if new != self.state:
            self.transitions.append((self.state, new, reason))
            self.state = new

    # ----------------------------------------------------------------- sampling
    def sample(self, ts_utc: str, mono_ns: int, host_id: str) -> list[dict] | None:
        """Poll once. Returns rows, or None when Docker is unavailable (backoff applied)."""
        try:
            rows = self._sample_socket(mono_ns)
        except Exception as exc:  # socket missing, daemon down, API error, timeout
            rows = None
            self.last_error = type(exc).__name__ + (f": {exc}" if str(exc) else "")
        if rows is None:
            try:
                rows = self._sample_cli()
            except Exception as exc:
                rows = None
                self.last_error = self.last_error or type(exc).__name__
        if rows is None:
            self.failures += 1
            self.next_due_mono = mono_ns + int(self.current_interval() * 1e9)
            self._set_state("unavailable", self.last_error)
            return None
        self.failures = 0
        self.last_error = None
        self.next_due_mono = mono_ns + int(self.interval_s * 1e9)
        self._set_state("ok", None)
        for r in rows:
            r.update({"ts_utc": ts_utc, "mono_ns": mono_ns, "host_id": host_id})
        return rows

    def _find_socket(self) -> str | None:
        if self.socket_path and self.socket_exists(self.socket_path):
            return self.socket_path
        for p in self.sockets:
            if self.socket_exists(p):
                self.socket_path = p
                return p
        return None

    def _sample_socket(self, mono_ns: int) -> list[dict] | None:
        path = self._find_socket()
        if path is None:
            raise FileNotFoundError("no docker socket")
        t = self.transport_factory(path)
        t.get(f"/{API_VERSION}/_ping")
        containers = t.get(f"/{API_VERSION}/containers/json")
        rows = []
        for c in containers or []:
            cid = c.get("Id", "")
            names = c.get("Names") or []
            try:
                s = t.get(f"/{API_VERSION}/containers/{cid}/stats?stream=false&one-shot=true")
            except DockerAPIError:
                continue  # container exited between list and stats
            row = stats_to_row(cid, names[0] if names else None, c.get("Image"), s)
            self._cpu_from_delta(row, mono_ns)
            rows.append(row)
        return rows

    def _cpu_from_delta(self, row: dict, mono_ns: int) -> None:
        cid = row["container_id"]
        cum = row.get("cpu_cum_ns_u64")
        sys_cpu = row.pop("_system_cpu", None)
        ncpu = row.pop("_online_cpus", None) or 1
        prev = self._prev.get(cid)
        if cum is not None:
            self._prev[cid] = (cum, sys_cpu, mono_ns)
        if prev is None or cum is None:
            return
        d_cpu = cum - prev[0]
        if d_cpu < 0:
            return  # container restarted
        if sys_cpu is not None and prev[1] is not None and sys_cpu > prev[1]:
            row["cpu_percent"] = round(100.0 * d_cpu / (sys_cpu - prev[1]) * ncpu, 2)
        elif mono_ns > prev[2]:
            row["cpu_percent"] = round(100.0 * d_cpu / (mono_ns - prev[2]), 2)

    def _sample_cli(self) -> list[dict] | None:
        out = self.cli_runner(
            ["docker", "stats", "--no-stream", "--no-trunc", "--format", "{{json .}}"]
        )
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            used, _, limit = (d.get("MemUsage") or "").partition("/")
            rd, _, wr = (d.get("BlockIO") or "").partition("/")
            rx, _, tx = (d.get("NetIO") or "").partition("/")
            pct = (d.get("CPUPerc") or "").rstrip("%")
            rows.append(
                {
                    "container_id": (d.get("ID") or d.get("Container") or "")[:12],
                    "container_name": d.get("Name"),
                    "image": None,
                    "cpu_percent": float(pct) if pct.replace(".", "", 1).isdigit() else None,
                    "cpu_cum_ns_u64": None,
                    "mem_usage_u64": parse_size(used),
                    "mem_limit_u64": parse_size(limit),
                    "pids": int(d["PIDs"]) if str(d.get("PIDs", "")).isdigit() else None,
                    "net_rx_bytes_cum_u64": parse_size(rx),
                    "net_tx_bytes_cum_u64": parse_size(tx),
                    "blk_read_bytes_cum_u64": parse_size(rd),
                    "blk_write_bytes_cum_u64": parse_size(wr),
                }
            )
        return rows


def _run_cli(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=True).stdout
