"""Test doubles for external commands and clocks."""

from collections.abc import Callable, Sequence
from pathlib import Path

from kslauncher.errors import ExecutionError
from kslauncher.process import Result

OK = Result(returncode=0, stdout="", stderr="")


class FakeRunner:
    """Records invoked commands instead of spawning real subprocesses.

    An optional responder inspects argv and optional stdin text to return a
    custom Result or simulate side effects.
    """

    def __init__(
        self,
        respond: Callable[[list[str], str | None], Result] | None = None,
    ) -> None:
        self.respond = respond
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.captured: list[bool] = []
        self.detached: list[bool] = []

    def __call__(
        self,
        args: Sequence[str | Path],
        *,
        input: str | None = None,
        capture: bool = False,
        check: bool = True,
        detach: bool = False,
    ) -> Result:
        argv = [str(arg) for arg in args]
        self.calls.append(argv)
        self.inputs.append(input)
        self.captured.append(capture)
        self.detached.append(detach)
        raw_result = self.respond(argv, input) if self.respond is not None else OK
        result = (
            raw_result
            if capture
            else Result(returncode=raw_result.returncode, stdout="", stderr="")
        )
        if check and result.returncode != 0:
            message = f"{argv[0]} failed with exit status {result.returncode}"
            detail = result.stderr.strip() or result.stdout.strip()
            if detail:
                raise ExecutionError(f"{message}\n    {detail}")
            raise ExecutionError(message)
        return result


class FakeClock:
    """Deterministic clock advanced only by sleep()."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = start
        self.slept: list[float] = []

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self._now += seconds
