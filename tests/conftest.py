"""Shared pytest configuration and subprocess execution guard."""

import subprocess

import pytest


@pytest.fixture(autouse=True)
def _block_real_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any unit test from invoking real external binaries."""

    def _forbidden(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise RuntimeError(
            "unit tests must not invoke real subprocesses; inject a FakeRunner instead"
        )

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(subprocess, "call", _forbidden)
    monkeypatch.setattr(subprocess, "check_call", _forbidden)
    monkeypatch.setattr(subprocess, "check_output", _forbidden)
