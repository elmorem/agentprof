"""§I.8 Docker unavailable: backoff, logging, no crash, resume."""

from __future__ import annotations

from agentprof import config
from agentprof.collector import Collector
from agentprof.sampler.docker import DockerAPIError, DockerSampler
from fakes import FakeDocker

S = 1_000_000_000


def make(fake, sockets_exist=True):
    return DockerSampler(
        interval_s=15,
        max_backoff_s=300,
        transport_factory=fake.factory,
        sockets=["/fake.sock"],
        socket_exists=lambda p: sockets_exist,
        cli_runner=lambda cmd: (_ for _ in ()).throw(OSError("docker CLI unavailable")),
    )


def test_backoff_schedule_and_resume():
    fake = FakeDocker()
    fake.down = ConnectionRefusedError("daemon down")
    d = make(fake)
    t = 0
    intervals = []
    for _ in range(7):
        assert d.due(t)
        assert d.sample("t", t, "h") is None
        intervals.append((d.next_due_mono - t) / S)
        t = d.next_due_mono
    assert intervals == [30, 60, 120, 240, 300, 300, 300]
    assert not d.due(t - 1)
    fake.down = None
    rows = d.sample("t", t, "h")
    assert rows and d.state == "ok" and d.failures == 0
    assert (d.next_due_mono - t) / S == 15


def test_missing_socket_and_api_errors_are_not_fatal():
    d = make(FakeDocker(), sockets_exist=False)
    assert d.sample("t", 0, "h") is None and d.state == "unavailable"
    fake = FakeDocker()
    fake.down = DockerAPIError("HTTP 500")
    d = make(fake)
    assert d.sample("t", 0, "h") is None


def test_collector_logs_transitions_and_keeps_running():
    fake = FakeDocker()
    fake.down = FileNotFoundError("socket missing")
    cfg = config.load()
    col = Collector(cfg, docker=make(fake))
    col.open()
    try:
        col.cycle()
        cov = col.store.conn.execute("SELECT docker_ok FROM collection_coverage").fetchall()
        assert cov[-1][0] == 0
        col.docker.next_due_mono = 0
        fake.down = None
        col.cycle()
        assert col.store.conn.execute("SELECT COUNT(*) FROM container_sample").fetchone()[0] == 1
        logs = col.store.conn.execute(
            "SELECT level, message FROM collector_log WHERE component='docker'"
        ).fetchall()
        msgs = [m for _, m in logs]
        assert "docker unknown -> unavailable" in msgs and "docker unavailable -> ok" in msgs
        assert all(lvl != "error" for lvl, _ in logs), (
            "Docker absence is a normal state, not an error"
        )
        assert col.store.conn.execute("SELECT COUNT(*) FROM host_sample").fetchone()[0] == 2
    finally:
        col.close()


def test_docker_disabled_is_skipped():
    cfg = config.load()
    cfg.collect.docker_enabled = False
    fake = FakeDocker()
    col = Collector(cfg, docker=make(fake))
    col.open()
    try:
        col.cycle()
        assert fake.calls == 0
        assert (
            col.store.conn.execute("SELECT docker_skipped FROM collection_coverage").fetchone()[0]
            == "disabled"
        )
    finally:
        col.close()
