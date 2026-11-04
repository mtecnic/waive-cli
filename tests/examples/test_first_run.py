"""examples/first-run: the scan that writes the configuration, and the first prompt.

The scan is faked at `ramp.cli.main.AutoDiscovery` -- a class with the two methods the
CLI calls, returning one healthy endpoint on a documentation address. Everything after
that is real: the ranking, the reasons it prints, and `ramp/config/write.py` putting
the providers and the role tree into the file. The test then compares that file with
the one the example ships, so a change to either side fails here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.provider.cache import DiscoveryResult
from ramp.provider.discovery import ScanReport
from ramp.provider.endpoint import ModelInfo
from tests.examples.corpus import EXAMPLES, argv, assert_output, block, output
from tests.scripted import text_turn

MODEL_ID = "/app/models/Qwen3.8-27B-NVFP4"
SHIPPED_CONFIG = EXAMPLES / "first-run" / "home" / "config.yaml"


class FirstRunDiscovery:
    """What `waive scan` would have found: one vLLM box on 192.0.2.10:8000."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.scans: list[dict[str, Any]] = []

    async def scan(self, **kwargs: Any) -> ScanReport:
        self.scans.append(kwargs)
        return ScanReport(
            endpoints=[
                DiscoveryResult(
                    address="http://192.0.2.10:8000",
                    healthy=True,
                    server="vllm",
                    latency_ms=12.0,
                    connect_ms=0.4,
                    models=[ModelInfo(id=MODEL_ID, context_window=262144)],
                    tokens_per_sec={MODEL_ID: 48.0},
                )
            ],
            hosts_probed=6,
            ports_probed=13,
        )

    async def aclose(self) -> None:
        return None


def test_setup_writes_the_very_same_file(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`waive setup` is an alias, and this is what makes that claim checkable.

    The README tells a first-time reader to run `waive setup` and then explains
    `waive scan --auto --yes`, so the two had better produce the same configuration. An
    alias that drifted would leave the page describing a flow nobody runs.
    """
    monkeypatch.setattr("ramp.cli.main.AutoDiscovery", FirstRunDiscovery)

    result = CliRunner().invoke(app, argv(block("first-run", "setup")))

    assert result.exit_code == 0, result.output
    assert (isolated_home / "config.yaml").read_bytes() == SHIPPED_CONFIG.read_bytes()


def test_scan_auto_writes_the_configuration_this_example_ships(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ramp.cli.main.AutoDiscovery", FirstRunDiscovery)
    assert not (isolated_home / "config.yaml").exists(), "the example starts from an empty home"

    result = CliRunner().invoke(app, argv(block("first-run", "scan")))

    assert result.exit_code == 0, result.output
    assert_output(output("first-run", "scan"), result.output)
    assert (isolated_home / "config.yaml").read_bytes() == SHIPPED_CONFIG.read_bytes(), (
        "home/config.yaml is no longer what `waive scan --auto --yes` writes"
    )


def test_the_first_prompt_is_answered_by_the_assigned_role(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "first-run-workspace"
    ws.mkdir()
    provider = scripted_cli("first-run", text_turn("Hello. Waive is wired up."), workspace=ws)
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("first-run", "hello")))

    assert result.exit_code == 0, result.output
    assert provider.turns == 1
    assert_output(output("first-run", "hello"), result.output)
