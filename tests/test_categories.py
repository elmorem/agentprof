import pytest

from agentprof.jobs.categories import categorize, sanitize_category


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["pytest", "-x", "tests"], "pytest"),
        (["/a/b/.venv/bin/pytest"], "pytest"),
        (["python3", "-m", "pytest", "-n", "4"], "pytest"),
        (["uv", "run", "pytest"], "pytest"),
        (["env", "FOO=1", "pytest"], "pytest"),
        (["runq", "pytest", "-q"], "pytest"),  # unknown limiter script in front
        (["dotnet", "build", "x.sln"], "dotnet-build"),
        (["dotnet", "test"], "dotnet-test"),
        (["dotnet", "--info"], "dotnet-other"),
        (["docker", "compose", "up", "-d"], "docker-compose"),
        (["docker-compose", "up"], "docker-compose"),
        (["docker", "exec", "x", "ls"], "docker"),
        (["make", "build"], "make"),
        (["npm", "test"], "npm"),
        (["python3", "script.py"], "python"),
        (["sleep", "1"], "other"),
        ([], "other"),
    ],
)
def test_categorize(argv, expected):
    assert categorize(argv) == expected


def test_extra_mapping():
    assert categorize(["runtests", "-v"], {"runtests": "pytest"}) == "pytest"


def test_sanitize():
    assert sanitize_category("My Tests!") == "my-tests"
    assert sanitize_category("   ") == "other"
    assert len(sanitize_category("x" * 100)) == 40
