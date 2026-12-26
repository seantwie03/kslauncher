"""Smoke tests for the kslauncher package scaffold."""

import io

import kslauncher
from kslauncher.cli import CliRuntime, main
from kslauncher.errors import ExitCode


def test_package_has_docstring() -> None:
    assert kslauncher.__doc__ is not None
    assert "Kickstart" in kslauncher.__doc__


def test_cli_without_subcommand_returns_bad_input() -> None:
    rt = CliRuntime(stdout=io.StringIO(), stderr=io.StringIO())
    assert main([], runtime=rt) == int(ExitCode.BAD_INPUT)
