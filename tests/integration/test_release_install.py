"""The real resolver can still see stale metadata after the Simple-index check."""

from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from scripts import install_release

VERSION = "1.1.18"
PIN = f"noesis-core=={VERSION}"
PIP_MISSING = (
    f"ERROR: Could not find a version that satisfies the requirement {PIN} (from versions: 1.1.17)\n"
    f"ERROR: No matching distribution found for {PIN}\n"
)
UV_MISSING = (
    "  × No solution found when resolving dependencies:\n"
    f"  ╰─▶ Because there is no version of {PIN} and you require\n"
    f"      {PIN}, we can conclude that your requirements are\n"
    "      unsatisfiable.\n"
)


@pytest.fixture
def mocks(monkeypatch):
    expected = {"wheel": "verified-hash"}
    check = Mock(return_value=set())
    sleep = Mock()
    monkeypatch.setattr(install_release, "distributions", Mock(return_value=expected))
    monkeypatch.setattr(install_release, "simple_missing", check)
    monkeypatch.setattr(install_release.time, "sleep", sleep)
    return check, sleep


def completed(code, output):
    return subprocess.CompletedProcess([], code, stdout=output)


@pytest.mark.parametrize(("tool", "missing"), [("pip", PIP_MISSING), ("uv", UV_MISSING)])
def test_resolver_stale_even_when_simple_index_is_ready(monkeypatch, mocks, tool, missing):
    check, sleep = mocks
    run = Mock(side_effect=[completed(1, missing), completed(0, "Installed exact release\n")])
    monkeypatch.setattr(install_release.subprocess, "run", run)
    install_release.install(tool, Path("/tmp/venv"), VERSION)
    assert run.call_count == 2
    assert run.call_args_list[0].args == run.call_args_list[1].args
    command = run.call_args.args[0]
    assert command[-1] == PIN
    assert "https://pypi.org/simple" in command
    assert ("--no-cache-dir" if tool == "pip" else "--no-cache") in command
    check.assert_called_once_with({"wheel": "verified-hash"})
    sleep.assert_called_once_with(10)


@pytest.mark.parametrize(("tool", "missing"), [("pip", PIP_MISSING), ("uv", UV_MISSING)])
def test_resolver_never_sees_pin_fails_after_six_attempts(monkeypatch, mocks, tool, missing):
    check, sleep = mocks
    run = Mock(return_value=completed(1, missing))
    monkeypatch.setattr(install_release.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        install_release.install(tool, Path("/tmp/venv"), VERSION)
    assert run.call_count == 6
    assert check.call_count == sleep.call_count == 5


@pytest.mark.parametrize(("tool", "message"), [
    ("pip", PIP_MISSING.replace(PIN, "dependency==9.0")),
    ("pip", PIP_MISSING.replace("1.1.17)", "1.1.17, 1.1.18)")),
    ("pip", PIP_MISSING + "ERROR: Hash mismatch\n"),
    ("pip", "ERROR: Could not install packages due to an OSError\n"),
    ("pip", "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES\n"),
    ("uv", UV_MISSING.replace(PIN, "dependency==9.0")),
    ("uv", "No solution: noesis-core requires a dependency that is not available"),
    ("uv", "Failed to download noesis-core==1.1.18"),
])
def test_other_failures_are_not_retried(monkeypatch, mocks, tool, message):
    check, sleep = mocks
    run = Mock(return_value=completed(1, message))
    monkeypatch.setattr(install_release.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        install_release.install(tool, Path("/tmp/venv"), VERSION)
    run.assert_called_once()
    check.assert_not_called()
    sleep.assert_not_called()


def test_index_integrity_conflict_stops_retry(monkeypatch, mocks):
    check, sleep = mocks
    check.side_effect = ValueError("Conflicting PyPI artifact")
    run = Mock(return_value=completed(1, PIP_MISSING))
    monkeypatch.setattr(install_release.subprocess, "run", run)
    with pytest.raises(ValueError, match="Conflicting PyPI artifact"):
        install_release.install("pip", Path("/tmp/venv"), VERSION)
    run.assert_called_once()
    sleep.assert_not_called()


def test_success_does_not_sleep(monkeypatch, mocks):
    check, sleep = mocks
    run = Mock(return_value=completed(0, "Installed exact release\n"))
    monkeypatch.setattr(install_release.subprocess, "run", run)
    install_release.install("pip", Path("/tmp/venv"), VERSION)
    run.assert_called_once()
    check.assert_not_called()
    sleep.assert_not_called()
