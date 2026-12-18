"""Cleanup: cache steps (busy re-checks, missing tools, failures, freed bytes) and worktree
selection/removal against real throwaway git repositories."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from agentprof import cleanup, cleanup_ipc, cli, paths
from agentprof.config import DiskConfig
from agentprof.sampler.diskwatch import DiskReading

GIB = 1024**3
STEP = {s.name: s for s in cleanup.STEPS}


# ------------------------------------------------------------------------------- cache steps
class FakeRun:
    """Records argv; ``ps`` answers come from ``ps_seq`` in turn (the last one repeats)."""

    def __init__(self, ps_seq: list[str] | None = None, fail: dict | None = None):
        self.ps_seq, self.fail, self.calls = list(ps_seq or [""]), fail or {}, []

    def __call__(self, argv, *, timeout, cwd=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "/bin/ps":
            out = self.ps_seq.pop(0) if len(self.ps_seq) > 1 else self.ps_seq[0]
            return subprocess.CompletedProcess(argv, 0, out, "")
        exc = self.fail.get(argv[0])
        if isinstance(exc, BaseException):
            raise exc
        if exc:
            return subprocess.CompletedProcess(argv, 1, "", f"{argv[0]} broke\nlast line")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def ran(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] != "/bin/ps"]


class Reader:
    """Free space grows by 1 GiB across every step that ran (two reads per step)."""

    def __init__(self):
        self.free, self.n = 10 * GIB, 0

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


def steps(run, **kw):
    kw.setdefault("docker_up", lambda: True)
    return {x.name: x for x in cleanup.run_cache_steps("~", run=run, reader=Reader(), **kw)}


def test_all_steps_run_and_measure_what_they_freed(tools):
    run = FakeRun()
    res = steps(run)
    assert {x.status for x in res.values()} == {"done"} and len(res) == len(cleanup.STEPS)
    assert all(x.freed_u64 == GIB for x in res.values())
    assert ["npm", "cache", "clean", "--force"] in run.ran()
    assert ["dotnet", "nuget", "locals", "all", "--clear"] in run.ran()
    assert ["uv", "cache", "prune"] in run.ran()
    assert not any("volume" in " ".join(c) for c in run.ran())  # never Docker volumes
    assert tools == [1]


@pytest.mark.parametrize(
    "step,line,busy",
    [
        ("brew", "/bin/bash -p /opt/homebrew/Library/Homebrew/brew.sh install jq", True),
        ("brew", "ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade", True),
        ("brew", "/opt/homebrew/bin/brew services list", False),
        ("npm", "node /opt/homebrew/bin/npm install", True),
        ("npm", "node /x/npm-cli.js ci", True),
        ("npm", "node /usr/local/bin/yarn.js add react", True),
        ("npm", "npm exec @playwright/mcp", False),
        ("nuget", "/opt/homebrew/Cellar/dotnet/10.0.401/libexec/dotnet build Datum.Tests", True),
        ("nuget", "dotnet watch run", True),
        ("nuget", "/usr/local/share/dotnet/dotnet bin/Debug/net8.0/Api.dll", True),
        ("nuget", "/x/dotnet exec /x/testhost.dll --port 1", True),
        (
            "nuget",
            "/x/.vscode/extensions/ms-dotnettools.csharp/.roslyn/"
            "Microsoft.CodeAnalysis.LanguageServer --logLevel Information",
            False,
        ),
        ("docker_builder", "docker compose up --build", True),
        ("docker_builder", "docker-compose build web", True),
        ("docker_builder", "docker buildx bake", True),
        ("docker_builder", "docker ps", False),
        ("docker_images", "docker pull postgres:16", True),
        ("docker_images", "docker logs api", False),
    ],
)
def test_busy_patterns_match_real_ps_lines(step, line, busy):
    assert cleanup.is_busy(STEP[step], f"/sbin/launchd\n{line}\n/usr/bin/login") is busy


def test_busy_is_rechecked_before_each_step(tools):
    # Idle when brew and npm run; a dotnet build starts before the NuGet step.
    run = FakeRun(["", "", "dotnet build App.csproj"])
    res = steps(run)
    assert res["brew"].status == "done" and res["npm"].status == "done"
    assert res["nuget"].status == "skipped_busy"
    assert sum(1 for c in run.calls if c[0] == "/bin/ps") == len(cleanup.STEPS)


def test_missing_tools_and_stopped_docker_are_skipped(monkeypatch, tools):
    monkeypatch.setattr(cleanup, "which", lambda t: None if t in ("brew", "uv") else f"/x/{t}")
    res = steps(FakeRun(), docker_up=lambda: False)
    assert (res["brew"].status, res["brew"].detail) == ("skipped_missing", "brew not found")
    assert res["docker_images"].detail == "docker not running" and res["npm"].status == "done"


def test_failures_and_timeouts_are_recorded_and_later_steps_still_run(tools):
    run = FakeRun(fail={"npm": True, "uv": subprocess.TimeoutExpired("uv", 300)})
    res = steps(run)
    assert res["npm"].status == "failed" and res["npm"].detail == "last line"
    assert res["uv"].status == "failed" and "timed out" in res["uv"].detail
    assert res["docker_images"].status == "done"


def test_unreadable_free_space_reports_zero_not_a_crash(tools):
    def reader(_p):
        raise OSError("statvfs")

    res = cleanup.run_cache_steps("~", run=FakeRun(), reader=reader, docker_up=lambda: True)
    assert {x.status for x in res} == {"done"} and {x.freed_u64 for x in res} == {0}


def test_dry_run_changes_nothing(tools):
    run = FakeRun()
    res = steps(run, dry_run=True)
    assert {x.status for x in res.values()} == {"would_run"}
    assert run.ran() == [] and tools == []


def test_git_variables_are_not_passed_to_tools(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/index")
    env = cleanup._env()
    assert not any(k.startswith("GIT_") for k in env) and "/opt/homebrew/bin" in env["PATH"]


def test_vscode_action_clears_contents_only(tmp_path):
    d = tmp_path / "vsix"
    (d / "sub").mkdir(parents=True)
    (d / "a.vsix").write_text("x")
    (d / "sub" / "b.vsix").write_text("y")
    cleanup._clear_dir_contents(str(d))
    assert d.is_dir() and list(d.iterdir()) == []
    cleanup._clear_dir_contents(str(tmp_path / "missing"))  # no error


# ------------------------------------------------------------------------------- automatic run
def test_auto_run_writes_inbox_and_notifies(tools, monkeypatch):
    monkeypatch.setattr(cleanup, "read_disk", lambda _p: DiskReading(40 * GIB, 100 * GIB))
    monkeypatch.setattr(cleanup, "_docker_up", lambda run=None: False)
    sent = []
    s = cleanup.run_auto(
        DiskConfig(), "clean", run_id="r1", run=FakeRun(), notify=lambda t, m: sent.append(t)
    )
    assert s["id"] == "r1" and s["error"] is None and "worktree_candidates" not in s
    assert len(s["steps"]) == len(cleanup.STEPS)
    inbox = cleanup_ipc.read_inbox()
    assert [d["id"] for _, d in inbox] == ["r1"]
    assert sent and sent[0].startswith("Disk cleanup freed about")


def test_auto_run_that_fails_midway_still_reports(tools, monkeypatch):
    monkeypatch.setattr(cleanup, "read_disk", lambda _p: DiskReading(40 * GIB, 100 * GIB))
    monkeypatch.setattr(cleanup, "_docker_up", lambda run=None: True)

    def boom():
        raise RuntimeError("disk vanished")

    monkeypatch.setitem(cleanup._ACTIONS, "vscode_vsix", boom)
    sent = []
    s = cleanup.run_auto(
        DiskConfig(), "clean", run_id="r2", run=FakeRun(), notify=lambda *a: sent.append(a)
    )
    assert "disk vanished" in s["error"]
    assert [x["name"] for x in s["steps"]] == ["brew", "npm", "nuget", "uv"]  # partial steps kept
    assert cleanup_ipc.read_inbox()[0][1]["error"] == s["error"]
    assert sent == []  # no "freed" banner for a failed run; the collector logs it


def test_auto_run_respects_auto_clean_turned_off_since_launch(tools, monkeypatch):
    monkeypatch.setattr(cleanup, "read_disk", lambda _p: DiskReading(40 * GIB, 100 * GIB))
    run = FakeRun()
    s = cleanup.run_auto(DiskConfig(auto_clean=False), "urgent", run_id="r3", run=run)
    assert "turned off" in s["error"] and run.calls == []


def test_auto_note_mentions_skips_and_worktrees():
    title, msg = cleanup.auto_note(
        {
            "freed_u64": 12 * GIB,
            "free_after_u64": 60 * GIB,
            "steps": [{"name": "nuget", "status": "skipped_busy"}],
            "worktree_candidates": ["a", "b"],
        }
    )
    assert title == "Disk cleanup freed about 12.0 GB (60 GB free)"
    assert "nuget" in msg and "2 old worktree(s)" in msg and "--worktrees" in msg


def test_cli_auto_when_locked_leaves_an_error_summary():
    with cleanup_ipc.CleanupLock():
        assert cli.main(["cleanup", "--auto", "--level", "clean", "--run-id", "r9"]) == 1
    (_, data) = cleanup_ipc.read_inbox()[0]
    assert data["id"] == "r9" and data["error"] == "another cleanup was running"


# ------------------------------------------------------------------------------- worktrees
OLD = "2026-01-01T00:00:00+0000"
MONTH_AGO = time.time() - 30 * 86400


def git(*args, cwd, date: str = OLD):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_DATE=date,
        GIT_COMMITTER_DATE=date,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
    )
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def age(main: Path, name: str, when: float = MONTH_AGO) -> None:
    """Make a worktree's own HEAD/reflog/index look untouched since ``when``."""
    gd = main / ".git" / "worktrees" / name
    for f in ("HEAD", "logs/HEAD", "index"):
        if (gd / f).exists():
            os.utime(gd / f, (when, when))


def test_last_reflog_epoch_reads_the_entry_time_not_the_file_date(tmp_path):
    z = "0" * 40
    log = tmp_path / "HEAD"
    log.write_text(
        f"{z} {'a' * 40} A B <a@x> 1700000000 -0800\tcommit: one\n"
        f"{'a' * 40} {'b' * 40} A <b@x> 1700000500 +0000\trebase (finish): returning to x\n\n"
    )
    os.utime(log, (time.time(), time.time()))  # housekeeping touched the file just now
    assert cleanup._last_reflog_epoch(log) == 1700000500.0
    assert cleanup._last_reflog_epoch(tmp_path / "missing") is None
    log.write_text("not a reflog line\n")
    assert cleanup._last_reflog_epoch(log) is None


def test_activity_falls_back_to_file_dates_without_a_readable_reflog(tmp_path):
    (tmp_path / "HEAD").write_text("ref: refs/heads/x\n")
    os.utime(tmp_path / "HEAD", (1700000000, 1700000000))
    assert cleanup._activity_epoch(tmp_path, None) == 1700000000.0
    assert cleanup._activity_epoch(tmp_path, 1800000000.0) == 1800000000.0
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "HEAD").write_text(f"{'0' * 40} {'a' * 40} A <a@x> 1600000000 +0000\tx\n")
    # A readable entry wins over HEAD's newer file date, and the index is never consulted.
    (tmp_path / "index").write_text("")
    assert cleanup._activity_epoch(tmp_path, None) == 1600000000.0


class Box:
    value: list[str] | None = []


@pytest.fixture
def busy_dirs(monkeypatch):
    """What in_use_dirs reports; set ``.value`` to a list (or None for an lsof failure)."""
    box = Box()
    box.value = []
    monkeypatch.setattr(cleanup, "in_use_dirs", lambda cfg, run=None: box.value)
    return box


@pytest.fixture
def repo(tmp_path, busy_dirs):
    """root/main (clone of a local bare remote) plus worktrees in several states."""
    root = tmp_path / "root"
    root.mkdir()
    remote = tmp_path / "remote.git"
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    main = root / "main"
    git("clone", str(remote), str(main), cwd=tmp_path)
    (main / "f").write_text("1")
    (main / ".gitignore").write_text("node_modules/\n.env\n*.sqlite\n")
    git("add", "f", ".gitignore", cwd=main)
    git("commit", "-m", "init", cwd=main)
    git("push", "origin", "HEAD:main", cwd=main)

    def wt(name, *, push=True, dirty=False, unpushed=False, date=OLD, aged=True, files=(),
           checkout=None):  # fmt: skip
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
        for f in files:
            (p / f).parent.mkdir(parents=True, exist_ok=True)
            (p / f).write_text("x")
        if checkout:  # switch away and back at ``checkout``: two reflog entries dated then
            git("checkout", "-q", "--detach", cwd=p, date=checkout)
            git("checkout", "-q", name, cwd=p, date=checkout)
        if aged:
            age(main, name)
        return p

    wt("done-old", files=["node_modules/left-pad/index.js"])  # rebuildable ignored files are fine
    wt("dirty", dirty=True)
    wt("ahead", unpushed=True)
    wt("never-pushed", push=False)
    wt("recent-commit", date=time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime()))
    now = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime())
    wt("fresh-checkout", aged=False, checkout=now)  # old commit, but checked out just now
    # Old commit and old reflog entries, but housekeeping (git gc / reflog expire / status)
    # just rewrote logs/HEAD, HEAD and index: file dates alone must not make it look active.
    wt("rewritten-reflog", aged=False)
    wt("has-env", files=[".env"])
    wt("has-db", files=["data/local.sqlite"])
    wt("kept")
    wt("Kept-Case")
    wt("root-kept")
    wt("busy")
    wt("locked")
    git("worktree", "lock", str(root / "locked"), cwd=main)
    paths.worktree_keep_file().write_text("kept  # pinned by a script\nkept-case\n")
    (root / ".worktree-keep").write_text("root-kept\n")
    (root / "notes").mkdir()  # a plain folder is ignored
    return root


def _cfg(root: Path) -> DiskConfig:
    return DiskConfig(worktree_roots=[str(root)], worktree_min_age_days=7)


def test_only_old_clean_pushed_unused_unpinned_worktrees_are_candidates(repo, busy_dirs):
    busy_dirs.value = [os.path.realpath(repo / "busy" / "src").casefold()]
    found = {w.name: w for w in cleanup.find_worktrees(_cfg(repo))}
    assert "notes" not in found and "main" not in found
    assert found["done-old"].reasons == [] and found["done-old"].size_u64 > 0
    assert found["done-old"].main_repo == str(repo / "main")
    assert found["dirty"].reasons == ["uncommitted changes"]
    assert found["ahead"].reasons == ["1 unpushed commit(s)"]
    assert found["never-pushed"].reasons == ["1 unpushed commit(s)"]
    assert found["recent-commit"].reasons == ["recent activity"]
    assert found["fresh-checkout"].reasons == ["recent activity"]
    assert found["rewritten-reflog"].reasons == []
    assert found["has-env"].reasons == ["ignored files: .env"]
    assert found["has-db"].reasons == ["ignored files: data/"]
    assert found["kept"].reasons == ["on keep list"]
    assert found["Kept-Case"].reasons == ["on keep list"]  # APFS ignores case; so do we
    assert found["root-kept"].reasons == ["on keep list"]
    assert found["busy"].reasons == ["in use"]  # a process inside it counts
    assert found["locked"].reasons == ["locked"]


def test_lsof_failure_keeps_everything(repo, busy_dirs):
    busy_dirs.value = None
    found = cleanup.find_worktrees(_cfg(repo), sizes=False)
    assert found and all("could not check use" in w.reasons for w in found)


def test_quick_mode_skips_git_checks_once_a_reason_is_known(repo):
    found = {w.name: w for w in cleanup.find_worktrees(_cfg(repo), sizes=False, quick=True)}
    assert found["kept"].reasons == ["on keep list"]
    assert found["dirty"].reasons == ["uncommitted changes"]  # cheap checks passed: full check


def test_relative_gitdir_is_resolved_against_the_worktree(repo):
    wt = repo / "done-old"
    (wt / ".git").write_text("gitdir: ../main/.git/worktrees/done-old\n")
    w = {w.name: w for w in cleanup.find_worktrees(_cfg(repo))}["done-old"]
    assert w.reasons == [] and w.main_repo == str(repo / "main")


def test_in_use_dirs_parses_lsof_and_sessions(tmp_path):
    sess = tmp_path / "sessions"
    sess.mkdir()
    (sess / "1.json").write_text('{"cwd": "/work/a"}')
    (sess / "2.json").write_text("not json")
    (sess / "3.json").write_text("[1, 2]")

    def run(argv, *, timeout, cwd=None):
        return subprocess.CompletedProcess(argv, 0, "p12\nfcwd\nn/work/b\np13\nn/work/c d\n", "")

    dirs = cleanup.in_use_dirs(DiskConfig(session_dirs=[str(sess)]), run)
    assert dirs is not None and {os.path.basename(d) for d in dirs} == {"a", "b", "c d"}

    def broken(argv, *, timeout, cwd=None):
        raise subprocess.TimeoutExpired(argv, timeout)

    def empty(argv, *, timeout, cwd=None):
        return subprocess.CompletedProcess(argv, 1, "", "")

    assert cleanup.in_use_dirs(DiskConfig(), broken) is None
    assert cleanup.in_use_dirs(DiskConfig(), empty) is None


def test_remove_rechecks_each_path_and_never_forces(repo):
    cfg = _cfg(repo)
    targets = [str(repo / n) for n in ("done-old", "dirty", "has-env")]
    res = {
        r["name"]: r for r in cleanup.remove_worktrees(cfg, [*targets, "/etc", str(repo / "nope")])
    }
    assert res["done-old"]["status"] == "removed" and res["done-old"]["freed_u64"] > 0
    assert not (repo / "done-old").exists()
    assert res["dirty"]["detail"] == "uncommitted changes"
    assert (repo / "dirty" / "scratch").exists()
    assert res["has-env"]["detail"] == "ignored files: .env"
    assert (repo / "has-env" / ".env").exists()
    assert res["etc"]["detail"] == "not under a root" and res["nope"]["status"] == "skipped"
    branches = subprocess.run(
        ["git", "-C", str(repo / "main"), "branch", "--list", "done-old"],
        capture_output=True,
        text=True,
    ).stdout
    assert "done-old" in branches  # the branch stays


def test_remove_sees_a_session_that_started_after_listing(repo, busy_dirs):
    cfg = _cfg(repo)
    assert "done-old" in [w.name for w in cleanup.find_worktrees(cfg) if not w.reasons]
    busy_dirs.value = [os.path.realpath(repo / "done-old").casefold()]  # someone cd'd in since
    res = cleanup.remove_worktrees(cfg, [str(repo / "done-old")])
    assert res[0]["status"] == "skipped" and res[0]["detail"] == "in use"
    assert (repo / "done-old").exists()


def test_cli_worktrees_dry_run_then_yes(repo, busy_dirs, monkeypatch, capsys):
    busy_dirs.value = [os.path.realpath(repo / "busy").casefold()]
    cfg_file = paths.home() / "config.toml"
    cfg_file.write_text(f'[disk]\nworktree_roots = ["{repo}"]\n')
    monkeypatch.setenv("AGENTPROF_CONFIG", str(cfg_file))
    assert cli.main(["cleanup", "--worktrees", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "2 can be removed" in out and "done-old" in out and "3 on keep list" in out
    assert "2 ignored files" in out and "not detected" in out
    assert (repo / "done-old").exists()
    monkeypatch.setattr("builtins.input", lambda _p: "n")
    assert cli.main(["cleanup", "--worktrees"]) == 0
    assert "nothing removed" in capsys.readouterr().out and (repo / "done-old").exists()
    assert cli.main(["cleanup", "--worktrees", "--yes"]) == 0
    assert "removed 2 worktree(s)" in capsys.readouterr().out
    assert not (repo / "done-old").exists() and not (repo / "rewritten-reflog").exists()


def test_cli_cache_dry_run(monkeypatch, capsys, tools):
    monkeypatch.setattr(cleanup, "_docker_up", lambda run=None: False)
    assert cli.main(["cleanup", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "npm download cache" in out and tools == []
