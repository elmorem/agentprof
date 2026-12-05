"""Cleanup: cache steps (busy skips, missing tools, freed bytes) and worktree selection/removal
against real throwaway git repositories."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from agentprof import cleanup, cli, paths
from agentprof.config import DiskConfig
from agentprof.sampler.diskwatch import DiskReading

GIB = 1024**3


# ------------------------------------------------------------------------------- cache steps
class FakeRun:
    """Records argv; ``ps`` returns ``ps_out``; other commands succeed unless listed."""

    def __init__(self, ps_out: str = "", fail: dict | None = None):
        self.ps_out, self.fail, self.calls = ps_out, fail or {}, []

    def __call__(self, argv, *, timeout, cwd=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "/bin/ps":
            return subprocess.CompletedProcess(argv, 0, self.ps_out, "")
        key = argv[0]
        if key in self.fail:
            exc = self.fail[key]
            if isinstance(exc, BaseException):
                raise exc
            return subprocess.CompletedProcess(argv, 1, "", f"{key} broke\nlast line")
        return subprocess.CompletedProcess(argv, 0, "", "")


class Reader:
    """Free space grows by 1 GiB after every step that ran."""

    def __init__(self):
        self.free = 10 * GIB
        self.n = 0

    def __call__(self, _path):
        self.n += 1
        if self.n % 2 == 0:
            self.free += GIB
        return DiskReading(self.free, 100 * GIB)


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setattr(cleanup, "which", lambda t: f"/fake/{t}")
    cleared = []
    monkeypatch.setitem(cleanup._ACTIONS, "vscode_vsix", lambda: cleared.append(1))
    return cleared


def test_all_steps_run_and_measure_what_they_freed(tools):
    run = FakeRun()
    res = cleanup.run_cache_steps("~", run=run, reader=Reader(), docker_up=lambda: True)
    assert [x.status for x in res] == ["done"] * len(cleanup.STEPS)
    assert all(x.freed_u64 == GIB for x in res)
    ran = [c for c in run.calls if c[0] != "/bin/ps"]
    assert ["npm", "cache", "clean", "--force"] in ran
    assert ["dotnet", "nuget", "locals", "all", "--clear"] in ran
    assert ["uv", "cache", "prune"] in ran
    assert not any("volume" in " ".join(c) for c in ran)  # Docker volumes are never pruned
    assert tools == [1]


def test_busy_tools_are_skipped(tools):
    ps = "/opt/homebrew/bin/dotnet build Datum.Tests.csproj\nnode /usr/bin/npm install\n"
    res = {
        x.name: x.status
        for x in cleanup.run_cache_steps(
            "~", run=FakeRun(ps), reader=Reader(), docker_up=lambda: True
        )
    }
    assert res["nuget"] == "skipped_busy" and res["npm"] == "skipped_busy"
    assert res["uv"] == "done" and res["brew"] == "done"


def test_missing_tools_and_stopped_docker_are_skipped(monkeypatch, tools):
    monkeypatch.setattr(cleanup, "which", lambda t: None if t in ("brew", "uv") else f"/x/{t}")
    res = {
        x.name: (x.status, x.detail)
        for x in cleanup.run_cache_steps(
            "~", run=FakeRun(), reader=Reader(), docker_up=lambda: False
        )
    }
    assert res["brew"] == ("skipped_missing", "brew not found")
    assert res["docker_images"] == ("skipped_missing", "docker not running")
    assert res["npm"][0] == "done"


def test_failures_and_timeouts_are_recorded_and_do_not_stop_later_steps(tools):
    run = FakeRun(fail={"npm": True, "uv": subprocess.TimeoutExpired("uv", 300)})
    res = {
        x.name: x
        for x in cleanup.run_cache_steps("~", run=run, reader=Reader(), docker_up=lambda: True)
    }
    assert res["npm"].status == "failed" and res["npm"].detail == "last line"
    assert res["uv"].status == "failed" and "timed out" in res["uv"].detail
    assert res["docker_images"].status == "done"


def test_dry_run_changes_nothing(tools):
    run = FakeRun()
    res = cleanup.run_cache_steps(
        "~", dry_run=True, run=run, reader=Reader(), docker_up=lambda: True
    )
    assert {x.status for x in res} == {"would_run"}
    assert all(c[0] == "/bin/ps" for c in run.calls) and tools == []


def test_vscode_action_clears_contents_only(tmp_path, monkeypatch):
    d = tmp_path / "vsix"
    (d / "sub").mkdir(parents=True)
    (d / "a.vsix").write_text("x")
    (d / "sub" / "b.vsix").write_text("y")
    cleanup._clear_dir_contents(str(d))
    assert d.is_dir() and list(d.iterdir()) == []
    cleanup._clear_dir_contents(str(tmp_path / "missing"))  # no error


def test_auto_run_writes_inbox_and_notifies(tools, monkeypatch):
    monkeypatch.setattr(cleanup, "read_disk", lambda _p: DiskReading(40 * GIB, 100 * GIB))
    monkeypatch.setattr(cleanup, "_docker_up", lambda run=None: False)
    sent = []
    s = cleanup.run_auto(
        DiskConfig(), "clean", run=FakeRun(), notify=lambda t, m: sent.append((t, m))
    )
    assert s["level"] == "clean" and "worktree_candidates" not in s
    inbox = cleanup.read_inbox()
    assert len(inbox) == 1 and inbox[0][1]["id"] == s["id"]
    assert sent and sent[0][0].startswith("Disk cleanup freed")


def test_auto_note_mentions_skips_and_worktrees():
    title, msg = cleanup.auto_note(
        {
            "freed_u64": 12 * GIB,
            "free_after_u64": 60 * GIB,
            "steps": [{"name": "nuget", "status": "skipped_busy"}],
            "worktree_candidates": ["a", "b"],
            "worktree_candidates_u64": 30 * GIB,
        }
    )
    assert title == "Disk cleanup freed 12.0 GB (60 GB free)"
    assert "nuget" in msg and "2 old worktree(s) (30 GB)" in msg and "--worktrees" in msg


def test_cleanup_lock_prevents_overlap():
    with cleanup.CleanupLock():
        assert cleanup.cleanup_running()
        with pytest.raises(cleanup.Locked):
            with cleanup.CleanupLock():
                pass
    assert not cleanup.cleanup_running()


# ------------------------------------------------------------------------------- worktrees
OLD = "2026-01-01T00:00:00+0000"


def git(*args, cwd, date: str = OLD):
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """root/main (clone of a local bare remote) plus worktrees in several states."""
    monkeypatch.setattr(cleanup, "in_use_dirs", lambda run=None: [])
    root = tmp_path / "root"
    root.mkdir()
    remote = tmp_path / "remote.git"
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    main = root / "main"
    git("clone", str(remote), str(main), cwd=tmp_path)
    (main / "f").write_text("1")
    git("add", "f", cwd=main)
    git("commit", "-m", "init", cwd=main)
    git("push", "origin", "HEAD:main", cwd=main)

    def wt(name: str, *, push=True, dirty=False, unpushed=False, date=OLD):
        git("worktree", "add", "-b", name, str(root / name), cwd=main)
        p = root / name
        (p / name).write_text(name)
        git("add", name, cwd=p)
        git("commit", "-m", name, cwd=p, date=date)
        if push:
            git("push", "origin", name, cwd=p)
        if unpushed:
            (p / "more").write_text("x")
            git("add", "more", cwd=p)
            git("commit", "-m", "more", cwd=p, date=date)
        if dirty:
            (p / "scratch").write_text("x")
        return p

    wt("done-old")
    wt("dirty", dirty=True)
    wt("ahead", unpushed=True)
    wt("never-pushed", push=False)
    wt("recent", date=time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime()))
    wt("kept")
    wt("busy")
    paths.worktree_keep_file().write_text("kept  # pinned by a script\n")
    (root / "notes").mkdir()  # a plain folder is ignored
    return root


def _cfg(root: Path) -> DiskConfig:
    return DiskConfig(worktree_roots=[str(root)], worktree_min_age_days=7)


def test_only_old_clean_pushed_unused_unpinned_worktrees_are_candidates(repo, monkeypatch):
    monkeypatch.setattr(
        cleanup, "in_use_dirs", lambda run=None: [str((repo / "busy" / "src").resolve())]
    )
    found = {w.name: w for w in cleanup.find_worktrees(_cfg(repo))}
    assert set(found) == {"done-old", "dirty", "ahead", "never-pushed", "recent", "kept", "busy"}
    assert found["done-old"].reasons == [] and found["done-old"].size_u64 > 0
    assert found["dirty"].reasons == ["uncommitted changes"]
    assert found["ahead"].reasons == ["1 unpushed commit(s)"]
    assert found["never-pushed"].reasons == ["1 unpushed commit(s)"]
    assert found["recent"].reasons == ["recent commit"]
    assert found["kept"].reasons == ["on keep list"]
    assert found["busy"].reasons == ["in use"]  # a process inside it counts
    assert found["done-old"].main_repo == str(repo / "main")


def test_remove_rechecks_and_never_forces(repo):
    cfg = _cfg(repo)
    res = {r["name"]: r for r in cleanup.remove_worktrees(cfg, ["done-old", "dirty", "nope"])}
    assert res["done-old"]["status"] == "removed" and res["done-old"]["freed_u64"] > 0
    assert not (repo / "done-old").exists()
    assert res["dirty"] == {"name": "dirty", "status": "skipped", "detail": "uncommitted changes"}
    assert (repo / "dirty" / "scratch").exists()
    assert res["nope"]["status"] == "skipped"
    out = subprocess.run(
        ["git", "-C", str(repo / "main"), "branch", "--list", "done-old"],
        capture_output=True,
        text=True,
    ).stdout
    assert "done-old" in out  # the branch stays


def test_cli_worktrees_dry_run_then_yes(repo, monkeypatch, capsys):
    cfg_file = paths.home() / "config.toml"
    cfg_file.write_text(f'[disk]\nworktree_roots = ["{repo}"]\n')
    monkeypatch.setenv("AGENTPROF_CONFIG", str(cfg_file))
    assert cli.main(["cleanup", "--worktrees", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "2 can be removed" in out and "done-old" in out and "1 on keep list" in out
    assert (repo / "done-old").exists()
    monkeypatch.setattr("builtins.input", lambda _p: "n")
    assert cli.main(["cleanup", "--worktrees"]) == 0
    assert "nothing removed" in capsys.readouterr().out and (repo / "done-old").exists()
    assert cli.main(["cleanup", "--worktrees", "--yes"]) == 0
    assert "removed 2 worktree(s)" in capsys.readouterr().out
    assert not (repo / "done-old").exists()


def test_cli_cache_dry_run(monkeypatch, capsys, tools):
    monkeypatch.setattr(cleanup, "_docker_up", lambda run=None: False)
    assert cli.main(["cleanup", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would_run" in out and "npm download cache" in out and tools == []
