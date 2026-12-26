"""Injected external command runner and clock interfaces."""

import os
import shlex
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from kslauncher.errors import ExecutionError, MissingPrerequisiteError

ERROR_LINES = 20


@dataclass(frozen=True, slots=True, kw_only=True)
class Result:
    """Outcome of an external command invocation."""

    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    """Callable protocol matching run(); tests substitute FakeRunner."""

    def __call__(
        self,
        args: Sequence[str | Path],
        *,
        input: str | None = None,
        capture: bool = False,
        check: bool = True,
        detach: bool = False,
    ) -> Result: ...


class Clock(Protocol):
    """Monotonic clock and sleep interface; tests substitute FakeClock."""

    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Real wall/monotonic clock backed by the standard time module."""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def run(
    args: Sequence[str | Path],
    *,
    input: str | None = None,
    capture: bool = False,
    check: bool = True,
    detach: bool = False,
) -> Result:
    """Run an external command without a shell.

    When capture is True, stdout and stderr are collected rather than inherited.
    When detach is True, the process is started in its own session with stdio
    redirected to /dev/null so the caller returns immediately (for GUI apps).
    When check is True, a nonzero exit status raises ExecutionError with the
    tail of stderr (or stdout if stderr is empty).
    """
    argv = [str(arg) for arg in args]
    if not argv:
        raise ValueError("command arguments must not be empty")
    env = {**os.environ, "LC_ALL": "C.UTF-8"}
    if detach:
        try:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        except FileNotFoundError as missing:
            raise MissingPrerequisiteError(f"{argv[0]} is not installed") from missing
        except PermissionError as denied:
            raise ExecutionError(f"{argv[0]} is not executable") from denied
        return Result(returncode=0, stdout="", stderr="")

    pipe = subprocess.PIPE if capture else None
    try:
        completed = subprocess.run(
            argv,
            input=input,
            text=True,
            errors="replace",
            check=False,
            stdout=pipe,
            stderr=pipe,
            env=env,
        )
    except FileNotFoundError as missing:
        raise MissingPrerequisiteError(f"{argv[0]} is not installed") from missing
    except PermissionError as denied:
        raise ExecutionError(f"{argv[0]} is not executable") from denied

    result = Result(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )
    if check and result.returncode != 0:
        message = f"{shlex.join(argv)} failed with exit status {result.returncode}"
        detail = result.stderr.strip() or result.stdout.strip()
        tail = detail.splitlines()[-ERROR_LINES:]
        if tail:
            raise ExecutionError("\n".join([message, *(f"    {line}" for line in tail)]))
        raise ExecutionError(message)
    return result
