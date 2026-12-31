from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def ap_home(tmp_path, monkeypatch):
    """Every test gets its own AGENTPROF_HOME; the real data directory is never touched."""
    home = tmp_path / "aphome"
    home.mkdir()
    monkeypatch.setenv("AGENTPROF_HOME", str(home))
    monkeypatch.delenv("AGENTPROF_CONFIG", raising=False)
    monkeypatch.delenv("AGENTPROF_JOB_ID", raising=False)
    monkeypatch.delenv("AGENTPROF_DEBUG", raising=False)
    for k in ("AGENTPROF_INTERVAL_HOST", "AGENTPROF_INTERVAL_PROC", "AGENTPROF_INTERVAL_DOCKER"):
        monkeypatch.delenv(k, raising=False)
    # Session names are looked up in Claude Code's transcripts; never read the real ones.
    projects = tmp_path / "claude-projects"
    projects.mkdir()
    monkeypatch.setenv("AGENTPROF_CLAUDE_PROJECTS", str(projects))
    from agentprof import sessions

    sessions._cache.clear()
    return home


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Spec §H.1: no network calls anywhere. Unix-domain sockets (Docker) stay allowed."""
    real_socket = socket.socket

    class GuardedSocket(real_socket):
        def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise AssertionError("network socket opened during tests (spec §H.1)")
            super().__init__(family, type, proto, fileno)

    monkeypatch.setattr(socket, "socket", GuardedSocket)

    def _no_conn(*_a, **_k):
        raise AssertionError("network connection attempted during tests (spec §H.1)")

    monkeypatch.setattr(socket, "create_connection", _no_conn)
    yield


@pytest.fixture
def write_config(ap_home):
    def _write(text: str) -> Path:
        p = ap_home / "config.toml"
        p.write_text(text)
        return p

    return _write


@pytest.fixture
def store(ap_home):
    from agentprof import paths
    from agentprof.store import Store

    s = Store.open(paths.db_path(), host_id="test-host")
    yield s
    s.close()


@pytest.fixture
def spool_events(ap_home):
    def _read() -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        spool = ap_home / "spool"
        for p in sorted(spool.rglob("*.jsonl")) if spool.exists() else []:
            for line in p.read_text().splitlines():
                obj = json.loads(line)
                out.setdefault(obj["job_id"], []).append(obj)
        return out

    return _read


def pytest_collection_modifyitems(config, items):
    if sys.platform != "darwin":
        skip = pytest.mark.skip(reason="macOS-only behaviour")
        for item in items:
            if "macos" in item.keywords:
                item.add_marker(skip)


os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
