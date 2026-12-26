"""Exit codes and typed exception hierarchy for kslauncher."""

from enum import IntEnum
from typing import ClassVar


class ExitCode(IntEnum):
    """CLI process exit codes."""

    SUCCESS = 0
    BAD_INPUT = 1
    MISSING_PREREQUISITE = 2
    EXECUTION_FAILED = 3
    INTERRUPTED = 130


class KslauncherError(Exception):
    """Expected failure printed to stderr without a traceback."""

    exit_code: ClassVar[ExitCode] = ExitCode.EXECUTION_FAILED


class BadInputError(KslauncherError):
    """Invalid CLI arguments, TOML schema/values, or Kickstart template."""

    exit_code: ClassVar[ExitCode] = ExitCode.BAD_INPUT


class MissingPrerequisiteError(KslauncherError):
    """A required host binary, permission, or runtime state is missing."""

    exit_code: ClassVar[ExitCode] = ExitCode.MISSING_PREREQUISITE


class NotFoundError(MissingPrerequisiteError):
    """A requested fleet, VM, network, or snapshot was not found."""

    exit_code: ClassVar[ExitCode] = ExitCode.MISSING_PREREQUISITE


class ExecutionError(KslauncherError):
    """An external command or libvirt operation failed."""

    exit_code: ClassVar[ExitCode] = ExitCode.EXECUTION_FAILED
