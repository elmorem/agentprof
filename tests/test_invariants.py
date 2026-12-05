"""Static invariants: local-only (§H.1), observe-never-act (§A.4), redaction choke point."""

from __future__ import annotations

import ast
from pathlib import Path

import agentprof

SRC = Path(agentprof.__file__).parent
PY_FILES = sorted(SRC.rglob("*.py"))

FORBIDDEN_IMPORTS = {
    "urllib.request",
    "requests",
    "httpx",
    "aiohttp",
    "smtplib",
    "ftplib",
    "telnetlib",
    "xmlrpc.client",
    "ssl",
}
FORBIDDEN_ATTRS = {"AF_INET", "AF_INET6", "create_connection", "HTTPSConnection", "urlopen"}
# §A.4: agentprof observes; it never acts on other processes or limits.
FORBIDDEN_CALLS = {"setrlimit", "nice", "renice", "suspend", "resume", "terminate", "kill_tree"}


def _tree(p: Path) -> ast.AST:
    return ast.parse(p.read_text(), filename=str(p))


def test_no_network_apis():
    for p in PY_FILES:
        t = _tree(p)
        for node in ast.walk(t):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name not in FORBIDDEN_IMPORTS, f"{p.name} imports {a.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module not in FORBIDDEN_IMPORTS, f"{p.name} imports from {node.module}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_ATTRS, f"{p.name} uses {node.attr}"


def test_http_client_only_in_docker_sampler_over_unix_socket():
    users = [p.name for p in PY_FILES if "http.client" in p.read_text()]
    assert users == ["docker.py"]
    src = (SRC / "sampler" / "docker.py").read_text()
    assert "AF_UNIX" in src


def test_never_acts_on_processes_or_limits():
    for p in PY_FILES:
        for node in ast.walk(_tree(p)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in FORBIDDEN_CALLS, f"{p.name} calls {node.func.attr}"
    # os.kill / killpg appear only in the wrapper (signal forwarding to its own child),
    # in liveness probes (signal 0), and in the overhead observer (none).
    killers = {p.name for p in PY_FILES if "killpg(" in p.read_text()}
    assert killers == {"wrapper.py"}


def test_only_cleanup_deletes_anything():
    """`agentprof cleanup` is the one exception to observe-only: deleting anything outside
    agentprof's own data directory (worktrees, tool caches) happens only there."""
    markers = ('"worktree", "remove"', 'prune", "-af', '"cache", "clean"', '"locals", "all"')
    deleters = {p.name for p in PY_FILES if any(s in p.read_text() for s in markers)}
    assert deleters == {"cleanup.py"}
    from agentprof.cleanup import STEPS

    for step in STEPS:  # Docker volumes hold user data; never pruned
        assert "volume" not in " ".join(step.argv) and "--volumes" not in step.argv
    src = (SRC / "cleanup.py").read_text()
    assert '["git", "-C", w.main_repo, "worktree", "remove", w.path]' in src  # never --force


def test_persistence_paths_use_redactor():
    """Every module that writes argv/cmdline/notes imports the redactor."""
    for name in (
        "jobs/wrapper.py",
        "sampler/procs.py",
        "ingest.py",
        "notes.py",
        "export.py",
        "discovery.py",
    ):
        assert (
            "agentprof.redact" in (SRC / name).read_text()
            or "from agentprof import redact" in (SRC / name).read_text()
        ), name
