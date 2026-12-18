from agentprof.sampler.docker import DockerSampler, parse_size, stats_to_row, strip_image_tag
from fakes import FakeDocker


def make(fake=None, **kw):
    fake = fake or FakeDocker()
    return DockerSampler(
        transport_factory=fake.factory,
        sockets=["/fake.sock"],
        socket_exists=lambda p: True,
        cli_runner=lambda cmd: (_ for _ in ()).throw(OSError("no cli")),
        **kw,
    ), fake


def test_stats_row_memory_and_counters():
    _, fake = make()
    fake.get("/x/stats")
    row = stats_to_row(
        "abc123def4567890", "/pg", "postgis/postgis:16@sha256:x", fake.get("/x/stats")
    )
    assert row["mem_usage_u64"] == 200 * 2**20, "usage - inactive_file"
    assert row["container_name"] == "pg" and row["image"] == "postgis/postgis"
    assert row["container_id"] == "abc123def456"
    assert row["blk_read_bytes_cum_u64"] == 5 and row["net_tx_bytes_cum_u64"] == 20


def test_cpu_percent_from_deltas():
    d, _ = make()
    first = d.sample("t", 1, "h")
    assert first[0]["cpu_percent"] is None, "no previous poll yet"
    second = d.sample("t", 2, "h")
    # delta cpu 0.5e9 / delta system 10e9 * 4 cpus * 100 = 20 %
    assert second[0]["cpu_percent"] == 20.0


def test_image_tag_stripping():
    assert strip_image_tag("localhost:5000/team/app:1.2") == "localhost:5000/team/app"
    assert strip_image_tag("redis") == "redis"
    assert strip_image_tag("x/y@sha256:abc") == "x/y"


def _write_context(d, current, contexts):
    import json

    (d / "contexts" / "meta").mkdir(parents=True)
    (d / "config.json").write_text(json.dumps({"currentContext": current}))
    for i, (name, host) in enumerate(contexts):
        (d / "contexts" / "meta" / f"h{i}").mkdir()
        meta = {"Name": name, "Endpoints": {"docker": {"Host": host}}}
        (d / "contexts" / "meta" / f"h{i}" / "meta.json").write_text(json.dumps(meta))


def test_current_context_socket_follows_docker_context_use(tmp_path):
    from agentprof.sampler.docker import current_context_socket

    _write_context(
        tmp_path,
        "dockerbox",
        [
            ("desktop-linux", "unix:///u/.docker/run/docker.sock"),
            ("dockerbox", "unix:///u/.dockerbox/docker.sock"),
        ],
    )
    assert current_context_socket(tmp_path) == "/u/.dockerbox/docker.sock"


def test_current_context_socket_ignores_default_ssh_and_missing(tmp_path):
    from agentprof.sampler.docker import current_context_socket

    assert current_context_socket(tmp_path) is None, "no config.json"
    _write_context(tmp_path, "remote", [("remote", "ssh://box")])
    assert current_context_socket(tmp_path) is None, "not a unix socket"
    (tmp_path / "config.json").write_text('{"currentContext": "default"}')
    assert current_context_socket(tmp_path) is None


def test_candidate_sockets_put_current_context_before_well_known_paths(monkeypatch):
    from agentprof.sampler import docker

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(docker, "current_context_socket", lambda: "/ctx.sock")
    socks = docker.candidate_sockets()
    assert socks[0] == "/ctx.sock" and len(socks) == len(set(socks))


def test_parse_size():
    assert parse_size("1.5GiB") == int(1.5 * 2**30)
    assert parse_size("10MB") == 10_000_000
    assert parse_size("0B") == 0
    assert parse_size("garbage") is None
