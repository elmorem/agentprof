"""Process roles: real command lines from many ecosystems, look-alikes, inheritance, rules."""

from __future__ import annotations

import json

import pytest

from agentprof import config, roles
from agentprof.roles import Classifier, rule_from_dict
from helpers import ap

C = Classifier.default()
DN = "/opt/homebrew/Cellar/dotnet/10.0.401/libexec"


@pytest.mark.parametrize(
    ("argv", "role", "eco"),
    [
        # python
        (["python3", "-m", "pytest", "tests", "-x"], "test-run", "python"),
        (["/repo/.venv/bin/python", "/repo/.venv/bin/pytest", "-n", "2"], "test-run", "python"),
        (["uv", "run", "pytest", "-k", "x"], "test-run", "python"),
        (["poetry", "run", "pytest"], "test-run", "python"),
        (["tox", "-e", "py312"], "test-run", "python"),
        (["python", "manage.py", "test"], "test-run", "python"),
        (["python", "manage.py", "runserver"], "dev-server", "python"),
        (["uv", "sync", "--frozen"], "install", "python"),
        (["pip", "install", "-r", "req.txt"], "install", "python"),
        (["uvicorn", "app:app", "--reload"], "dev-server", "python"),
        (
            ["node", "/ext/ms-python.vscode-pylance/dist/server.bundle.js"],
            "language-server",
            "python",
        ),
        # node
        (["node", "/p/node_modules/jest/bin/jest.js", "--ci"], "test-run", "node"),
        (["node", "/p/node_modules/vitest/vitest.mjs", "run"], "test-run", "node"),
        (["npx", "vitest", "run"], "test-run", "node"),
        (["npm", "test"], "test-run", "node"),
        (["pnpm", "run", "test:unit"], "test-run", "node"),
        (["node", "/p/node_modules/@angular/cli/bin/ng.js", "test"], "test-run", "node"),
        (["npm", "ci"], "install", "node"),
        (["node", "/p/node_modules/typescript/bin/tsc", "--noEmit"], "compile", "node"),
        (["node", "/p/node_modules/typescript/lib/tsserver.js"], "language-server", "node"),
        (["node", "/p/node_modules/vite/bin/vite.js"], "dev-server", "node"),
        (["node", "/p/node_modules/vite/bin/vite.js", "build"], "build", "node"),
        (["pnpm", "run", "build"], "build", "node"),
        (["npm", "run", "dev"], "dev-server", "node"),
        (["node", "/p/node_modules/nx/src/daemon/server/start.js"], "build-server", "node"),
        # dotnet
        (["dotnet", "test", "X.sln", "--filter", "A"], "test-run", "dotnet"),
        (
            [
                f"{DN}/dotnet",
                "exec",
                "--runtimeconfig",
                "t.json",
                "--depsfile",
                "t.deps.json",
                "/r/testhost.dll",
                "--port",
                "1",
            ],
            "test-run",
            "dotnet",
        ),
        (["dotnet", "build", "-c", "Release"], "build", "dotnet"),
        (
            [f"{DN}/dotnet", f"{DN}/sdk/10.0.401/Roslyn/bincore/VBCSCompiler.dll", "-pipename:x"],
            "build-server",
            "dotnet",
        ),
        (
            [f"{DN}/sdk/10.0.401/Roslyn/bincore/VBCSCompiler", "-pipename:x"],
            "build-server",
            "dotnet",
        ),
        (
            [
                f"{DN}/dotnet",
                f"{DN}/sdk/10.0.401/MSBuild.dll",
                "/nologo",
                "/nodemode:1",
                "/nodeReuse:true",
            ],
            "build-server",
            "dotnet",
        ),
        ([f"{DN}/dotnet", f"{DN}/sdk/10.0.401/MSBuild.dll", "Api.csproj"], "build", "dotnet"),
        (
            [f"{DN}/dotnet", f"{DN}/sdk/10.0.401/Roslyn/bincore/csc.dll", "/noconfig"],
            "compile",
            "dotnet",
        ),
        (["dotnet", "restore"], "install", "dotnet"),
        (["dotnet", "run", "--project", "Api"], "dev-server", "dotnet"),
        # go
        (["go", "test", "./..."], "test-run", "go"),
        (["/tmp/go-build123/b001/pkg.test", "-test.v"], "test-run", "go"),
        (["/opt/go/pkg/tool/darwin_arm64/compile", "-o", "x.a"], "compile", "go"),
        (["go", "build", "-o", "bin/app"], "build", "go"),
        (["go", "mod", "download"], "install", "go"),
        (["gopls", "serve"], "language-server", "go"),
        # rust
        (["cargo", "test", "--workspace"], "test-run", "rust"),
        (["cargo", "+nightly", "test"], "test-run", "rust"),
        (["cargo", "nextest", "run"], "test-run", "rust"),
        (["cargo", "build", "--release"], "build", "rust"),
        (["rustc", "--crate-name", "foo", "src/lib.rs"], "compile", "rust"),
        (["/u/.rustup/toolchains/stable/bin/rust-analyzer"], "language-server", "rust"),
        (["sccache"], "build-server", "rust"),
        # jvm
        (["./gradlew", "test"], "test-run", "jvm"),
        (["mvn", "verify"], "test-run", "jvm"),
        (["./gradlew", "assemble"], "build", "jvm"),
        (
            [
                "java",
                "-Xmx2g",
                "-cp",
                "g.jar",
                "org.gradle.launcher.daemon.bootstrap.GradleDaemon",
                "8.5",
            ],
            "build-server",
            "jvm",
        ),
        (
            ["java", "-cp", "k.jar", "org.jetbrains.kotlin.daemon.KotlinCompileDaemon"],
            "build-server",
            "jvm",
        ),
        (
            [
                "java",
                "-jar",
                "/jdtls/plugins/org.eclipse.equinox.launcher_1.6.900.jar",
                "-data",
                "x",
            ],
            "language-server",
            "jvm",
        ),
        # ruby, php, elixir, swift, c, generic runners
        (["bundle", "exec", "rspec", "spec/x_spec.rb"], "test-run", "ruby"),
        (["bundle", "install"], "install", "ruby"),
        (["vendor/bin/phpunit"], "test-run", "php"),
        (["mix", "test"], "test-run", "elixir"),
        (["make", "test"], "test-run", ""),
        (["make", "-j8"], "build", ""),
        (["cmake", "--build", "build"], "build", "c"),
        (["swift", "test"], "test-run", "swift"),
        (["/usr/bin/clang", "-c", "x.c"], "compile", "c"),
        # agents
        (["/Users/m/.local/share/claude/versions/2.1.341", "--resume"], "agent", ""),
        (["claude"], "agent", ""),
        (["codex", "exec", "fix it"], "agent", ""),
        (["node", "/usr/local/lib/node_modules/@openai/codex/bin/codex.js"], "agent", ""),
        # tools, containers, system
        (["rg", "-l", "foo", "src"], "search", ""),
        (["/opt/homebrew/bin/grep", "-rn", "x", "."], "search", ""),
        (
            [
                "/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
                "com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine"
            ],
            "container-vm",
            "",
        ),
        (["/usr/sbin/fseventsd"], "system", ""),
        (["brew", "upgrade"], "install", ""),
    ],
)
def test_real_command_lines(argv, role, eco):
    c = C.classify(argv)
    assert (c.role, c.ecosystem) == (role, eco), (argv, c)


@pytest.mark.parametrize(
    "argv",
    [
        ["grep", "pytest", "Makefile"],  # a search that mentions a test runner (seen 12-20/21)
        ["/bin/zsh", "-c", "grep -E 'pytest|xdist' f"],  # a shell: never read by its script text
        ["bash", "-c", "cargo test"],  # the shell itself; its child cargo is classified
        ["vim", "pytest-notes.md"],
        ["less", "go.test.log"],
        ["cat", "/x/VBCSCompiler.dll"],
        ["python", "-c", "import pytest"],
        ["node", "server.js"],
        ["dotnet", "--info"],
        ["git", "commit", "-m", "make test pass"],
    ],
)
def test_look_alikes_are_not_what_they_mention(argv):
    c = C.classify(argv)
    assert c.role not in ("test-run", "build-server", "compile"), (argv, c)


def test_children_inherit_test_run_and_build_but_not_agent():
    procs = {
        1: (0, ["launchd"], "launchd"),
        10: (1, ["/u/.local/share/claude/versions/2.1.341"], "2.1.341"),
        11: (10, ["/bin/zsh", "-c", "uv run pytest -n 2"], "zsh"),
        12: (11, ["python3", "-m", "pytest", "-n", "2"], "python3"),
        13: (12, ["python3", "-c", "import sys;exec(eval(sys.stdin.readline()))"], "python3"),
        14: (13, ["python3", "-c", "worker"], "python3"),
        20: (1, ["cargo", "build"], "cargo"),
        21: (20, ["rustc", "--crate-name", "x"], "rustc"),
        22: (20, ["/target/debug/build/x/build-script-build"], "build-script-build"),
        30: (10, ["/bin/zsh", "-c", "ls"], "zsh"),
    }
    r = C.classify_tree(procs)
    assert r[12].role == "test-run" and r[12].rule == "python.test-run.pytest"
    assert (r[13].role, r[13].rule) == ("test-run", "inherited:12")
    assert (r[14].role, r[14].rule) == ("test-run", "inherited:12")  # through another worker
    assert r[21].role == "compile"  # a classified child keeps its own role
    assert (r[22].role, r[22].ecosystem) == ("build", "rust")
    assert r[11].role == "other" and r[30].role == "other"  # shells under an agent stay other
    assert r[10].role == "agent"


def test_inheritance_handles_cycles_and_missing_parents():
    procs = {5: (6, ["python3", "-c", "x"], "python3"), 6: (5, ["python3", "-c", "y"], "python3"),
             7: (999, ["python3", "-c", "z"], "python3")}  # fmt: skip
    r = C.classify_tree(procs)
    assert {p: c.role for p, c in r.items()} == {5: "other", 6: "other", 7: "other"}


def test_empty_or_name_only_processes():
    assert C.classify([], "kernel_task").role == "system"
    assert C.classify(None, None).role == "other"


def test_user_rules_come_first_and_invalid_ones_are_dropped():
    good = rule_from_dict({"role": "test-run", "programs": ["ward"], "ecosystem": "python"})
    over = rule_from_dict({"role": "other", "programs": ["rg"]})  # override a pack rule
    assert rule_from_dict({"role": "nonsense", "programs": ["x"]}) is None
    assert rule_from_dict({"role": "test-run"}) is None  # no programs or paths
    clf = Classifier.default([good, over])
    assert clf.classify(["ward", "--path", "tests"]).role == "test-run"
    assert clf.classify(["rg", "x"]).role == "other"
    path_rule = rule_from_dict({"role": "build-server", "paths": ["/my/daemon/"]})
    assert Classifier.default([path_rule]).classify(["/opt/my/daemon/run"]).role == "build-server"


def test_rules_from_settings(write_config):
    write_config('[[roles.rules]]\nrole = "test-run"\nprograms = ["ward"]\n'
                 '[[roles.rules]]\nrole = "bogus"\nprograms = ["x"]\n')  # fmt: skip
    clf = roles.classifier_from_config(config.load())
    assert clf.classify(["ward"]).role == "test-run"
    assert len([r for r in clf.rules if r.id.startswith("user.")]) == 1


def test_explain_shows_how_a_command_is_read():
    out = roles.explain(C, ["uv", "run", "python", "-m", "pytest", "-x"])
    assert out["program"] == "pytest" and out["role"] == "test-run"
    assert out["looked_through"] == ["uv run", "python"]
    assert out["rule"] == "python.test-run.pytest"


def test_scan_runs_on_this_machine():
    rows = roles.scan(C)
    assert rows and {"pid", "role", "program", "bytes"} <= set(rows[0])
    summary = roles.summarize(rows)
    assert [s["role"] for s in summary] == [
        r for r in roles.ROLES if r in {s["role"] for s in summary}
    ]


def test_cli_roles_summary_explain_and_json():
    r = ap("roles")
    assert r.returncode == 0 and r.stdout.startswith("role")
    r = ap("roles", "explain", "--", "cargo", "test")
    assert "role: test-run (rust)" in r.stdout
    data = json.loads(ap("roles", "--json").stdout)
    assert isinstance(data, list) and "processes" in data[0]
    assert ap("roles", "explain").returncode == 2


@pytest.mark.parametrize(
    ("cmd", "role"),
    [
        # wrappers with their own options (review of PR #16)
        ("timeout 600 pytest", "test-run"),
        ("timeout -s KILL 30 pytest", "test-run"),
        ("nice -n 10 cargo test", "test-run"),
        ("sudo -u x pytest", "test-run"),
        ("env -u FOO pytest", "test-run"),
        ("env -C dir A=1 pytest", "test-run"),
        ("flock /tmp/l pytest", "test-run"),
        ("uvx --from x pytest", "test-run"),
        ("xcrun --sdk macosx clang -c x.c", "compile"),
        ("time -p make", "build"),
        ("xargs -n 1 rg foo", "search"),
        # a tool's own options before its subcommand
        ("pnpm -C dir test", "test-run"),
        ("pnpm --filter a test", "test-run"),
        ("npm --prefix dir test", "test-run"),
        ("go -C dir test", "test-run"),
        ("cargo --manifest-path x test", "test-run"),
        ("mvn -pl x test", "test-run"),
        ("mvn -T 4 test", "test-run"),
        ("make -C dir check", "test-run"),
        ("make -f Makefile test", "test-run"),
        ("xcodebuild -scheme X test", "test-run"),
        ("gradle :app:test", "test-run"),
        # more runners and short forms
        ("cargo t", "test-run"),
        ("bun test", "test-run"),
        ("bun install", "install"),
        ("bun run dev", "dev-server"),
        ("dotnet watch test", "test-run"),
        ("bazel test //...", "test-run"),
        ("node --test", "test-run"),
        ("npm run-script test", "test-run"),
        ("yarn workspace a test", "test-run"),
        ("hatch test", "test-run"),
        ("pipx run pytest", "test-run"),
        ("node /p/node_modules/@playwright/test/cli.js test", "test-run"),
        ("node -r ts-node/register /p/node_modules/jest/bin/jest.js", "test-run"),
        ("python -m py.test", "test-run"),
        ("pytest-3", "test-run"),
        ("claude-code", "agent"),
        ("/Applications/Docker.app/Contents/MacOS/com.docker.backend", "container-vm"),
        # look-alikes that a guard must not refuse
        ("uv run --with pytest python app.py", "other"),
        ("npx --package jest eslint .", "other"),
        ("command -v pytest", "other"),
        ("python app.py -m pytest", "other"),
        ("gradle build -x test", "build"),
        ("npm run lint -- tests/", "other"),
        ("npm run format test/", "other"),
        ("node --require x script.js", "other"),
        ("rtk git status", "other"),
    ],
)
def test_options_and_wrappers(cmd, role):
    c = C.classify(cmd.split())
    assert c.role == role, (cmd, c)


def test_python_module_keeps_its_full_name():
    assert C.classify(["python", "-m", "tools.check_contracts"]).program == "tools.check_contracts"
    assert C.classify(["python", "-m", "pkg.__main__"]).program == "pkg"


def test_odd_argv_entries_do_not_crash():
    assert C.classify([1, 2]).role == "other"  # type: ignore[list-item]
    assert C.classify([b"pytest"]).role == "other"  # type: ignore[list-item]
    assert C.classify(["", "pytest"]).role == "test-run"


def test_classify_shell_splits_commands_and_looks_inside_sh_c():
    def roles_of(s):
        return [(c.role, c.program) for c in roles.classify_shell(C, s)]

    assert roles_of('bash -c "pytest -n 8"') == [("test-run", "pytest")]
    assert roles_of("cd x && timeout 30 pytest -x 2>&1 | tail -5") == [
        ("other", "cd"),
        ("test-run", "pytest"),
        ("other", "tail"),
    ]
    assert roles_of("echo $(grep pytest f)") == [("other", "echo"), ("search", "grep")]
    assert roles_of("cargo test > out.log; go test ./...") == [
        ("test-run", "cargo"),
        ("test-run", "go"),
    ]
    assert roles.classify_shell(C, "grep 'unclosed") == []  # unparseable: a guard allows


def test_pack_rule_ids_are_unique_and_named():
    ids = [r.id for pack in roles.PACKS.values() for r in pack]
    assert len(ids) == len(set(ids))
    assert "dotnet.build-server.vbcscompiler" in ids and "agents.agent.claude" in ids
    assert all(r.ecosystem in roles.ECOSYSTEMS for pack in roles.PACKS.values() for r in pack)


@pytest.mark.parametrize(
    ("d", "problem"),
    [
        ({"role": "build", "paths": [""]}, "non-empty"),
        ({"role": "build", "programs": ["  "]}, "non-empty"),
        ({"role": "build", "programs": [True]}, "non-empty"),
        ({"role": "build", "program": ["x"]}, "unknown key"),
        ({"role": "build", "programs": ["x"], "ecosystem": "cobol"}, "ecosystem"),
        ({"role": "nonsense", "programs": ["x"]}, "role"),
        ({"role": "build"}, "programs or paths"),
        ("build", "table"),
    ],
)
def test_bad_user_rules_are_explained_and_dropped(d, problem):
    assert problem in (roles.rule_problem(d) or "")
    assert rule_from_dict(d) is None


def test_user_rule_paths_as_a_string_is_one_path_not_characters():
    r = rule_from_dict({"role": "build", "paths": "/my/tool/"})
    assert r is not None and r.paths == ("/my/tool/",)
    clf = Classifier.default([r])
    assert clf.classify(["vim", "x"]).role == "other"
    assert clf.classify(["/opt/my/tool/run"]).role == "build"


def test_user_rule_programs_are_normalized():
    r = rule_from_dict({"role": "test-run", "programs": ["/usr/local/bin/Ward.exe"]})
    assert Classifier.default([r]).classify(["ward"]).role == "test-run"


def test_a_rule_matching_other_stops_inheritance():
    keep = rule_from_dict({"role": "other", "programs": ["helper"]})
    clf = Classifier.default([keep])
    procs = {
        1: (0, ["cargo", "test"], "cargo"),
        2: (1, ["helper"], "helper"),
        3: (1, ["unknown"], "unknown"),
    }
    r = clf.classify_tree(procs)
    assert r[2].role == "other" and r[3].role == "test-run"
    assert r[3].root == 1 and r[1].root == 1


def test_settings_check_lists_bad_role_rules(write_config):
    from agentprof import settings

    write_config('[[roles.rules]]\nrole = "test-run"\nprogram = ["ward"]\n')
    probs = settings.check()
    assert any("roles.rules[0]" in p and "unknown key" in p for p in probs), probs
