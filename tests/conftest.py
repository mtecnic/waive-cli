"""Shared fixtures.

Hard rule: no test may read or write the real ``~/.ramp``. Every test that touches
state gets a tmp home via the autouse ``isolated_home`` fixture below.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from ramp.util.log import reset_logging_for_tests


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point RAMP_HOME at a tmp dir and strip inherited RAMP_* vars.

    Stripping matters: a developer with RAMP_AGENT__MAX_ITERATIONS exported would
    otherwise silently change what the config tests assert.
    """
    for key in [k for k in os.environ if k.startswith("RAMP_")]:
        monkeypatch.delenv(key, raising=False)

    home = tmp_path / "ramp-home"
    home.mkdir()
    monkeypatch.setenv("RAMP_HOME", str(home))
    reset_logging_for_tests()
    yield home
    reset_logging_for_tests()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """An empty project directory, distinct from the ramp home."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    return ws
