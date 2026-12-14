"""Shared pytest fixtures ensuring hermetic test execution isolated from host HOME."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _hermetic_home(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Isolate ``HOME`` per test so host ``~/.live-auto`` / ``~/.live-stream-cut`` are untouched."""
    fake_home = tmp_path_factory.mktemp("hermetic_home")
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home
