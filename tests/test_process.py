"""Unit tests for the external process runner and subprocess guard."""

import subprocess
from pathlib import Path

import pytest

from kslauncher.errors import ExecutionError, ExitCode, MissingPrerequisiteError
from kslauncher.process import Result, SystemClock, run
from tests.fakes import FakeClock, FakeRunner


def test_autouse_guard_blocks_real_subprocess() -> None:
    with pytest.raises(RuntimeError, match="must not invoke real subprocesses"):
        subprocess.run(["true"], check=False)


def test_run_success_captures_stdout_sets_locale_and_replace_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[list[str], str | None, object, object, object, dict[str, str]]] = []

    def fake_run(
        argv: list[str],
        *,
        input: str | None = None,
        text: bool = False,
        errors: str | None = None,
        check: bool = False,
        stdout: object = None,
        stderr: object = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert text is True
        assert check is False
        assert env is not None
        seen.append((argv, input, stdout, stderr, errors, env))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = run(["virsh", Path("/tmp/a")], input="xml", capture=True)

    assert result == Result(returncode=0, stdout="ok\n", stderr="")
    assert len(seen) == 1
    argv, stdin_text, out, err, err_mode, env = seen[0]
    assert argv == ["virsh", "/tmp/a"]
    assert stdin_text == "xml"
    assert out == subprocess.PIPE
    assert err == subprocess.PIPE
    assert err_mode == "replace"
    assert env["LC_ALL"] == "C.UTF-8"


def test_run_missing_binary_raises_missing_prerequisite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(MissingPrerequisiteError, match="virsh is not installed") as exc_info:
        run(["virsh", "list"])
    assert exc_info.value.exit_code is ExitCode.MISSING_PREREQUISITE


def test_run_non_executable_binary_raises_execution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise PermissionError("permission denied")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ExecutionError, match="is not executable") as exc_info:
        run(["/tmp/not-exec"])
    assert exc_info.value.exit_code is ExitCode.EXECUTION_FAILED


def test_run_nonzero_with_check_raises_execution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom line\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ExecutionError, match="boom line") as exc_info:
        run(["virsh", "start", "servera"], capture=True)
    assert exc_info.value.exit_code is ExitCode.EXECUTION_FAILED


def test_run_nonzero_without_check_returns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="nope")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = run(["virsh", "dominfo", "missing"], capture=True, check=False)
    assert result.returncode == 1
    assert result.stderr == "nope"


def test_run_empty_args_raises_value_error() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        run([])


def test_run_detach_spawns_new_session_and_returns_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[list[str], dict[str, object]]] = []

    def fake_popen(argv: list[str], **kwargs: object) -> object:
        seen.append((argv, dict(kwargs)))
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    result = run(["virt-viewer", "--connect", "qemu:///system", "servera"], detach=True)
    assert result == Result(returncode=0, stdout="", stderr="")
    assert len(seen) == 1
    argv, kwargs = seen[0]
    assert argv == ["virt-viewer", "--connect", "qemu:///system", "servera"]
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_fake_runner_respects_capture_and_fake_clock() -> None:
    runner = FakeRunner(lambda argv, _stdin: Result(returncode=0, stdout=argv[0], stderr="err"))

    captured = runner(["virsh", "list"], input="in", capture=True)
    assert captured == Result(returncode=0, stdout="virsh", stderr="err")

    uncaptured = runner(["virsh", "list"], capture=False)
    assert uncaptured == Result(returncode=0, stdout="", stderr="")

    assert runner.calls == [["virsh", "list"], ["virsh", "list"]]
    assert runner.inputs == ["in", None]
    assert runner.captured == [True, False]

    clock = FakeClock(start=10.0)
    clock.sleep(2.5)
    assert clock.now() == 12.5
    assert clock.slept == [2.5]

    real_clock = SystemClock()
    assert real_clock.now() >= 0.0
