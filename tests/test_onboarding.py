"""The first command someone runs, and what they are told when nothing is configured.

Three places used to answer "nothing is configured" three different ways, and one of
them named `model.default` -- a key that goes inert the moment `roles:` exists, so a new
user was pointed at a setting that may do nothing. `ramp init` sounds like setup and is
not: it writes a project instruction file *by asking the model*, so it needs a working
model already. The flow that does the job, `ramp scan --auto`, could not be guessed.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ramp.cli.main import _scan, app

#: Where `yes` sits in `_scan`'s positional arguments, read at import -- before any test
#: monkeypatches `_scan` and `inspect` would answer for the stub instead. The assertion
#: below used `[-1]`, and adding `prune` moved it silently onto the wrong flag.
YES_AT = list(inspect.signature(_scan).parameters).index("yes")


class TestSetupIsScanAuto:
    """A thin alias, and the point is that it stays thin.

    Anything that made `ramp setup` behave differently from the command it aliases would
    be a second onboarding path to keep in step, which is what `scripts/duplication.py`
    exists to prevent.
    """

    @pytest.fixture
    def recorded(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
        calls: list[tuple[Any, ...]] = []

        async def fake_scan(*args: Any) -> None:
            calls.append(args)

        monkeypatch.setattr("ramp.cli.main._scan", fake_scan)
        return calls

    def test_it_calls_the_same_coroutine_with_the_same_arguments(
        self, recorded: list[tuple[Any, ...]]
    ) -> None:
        assert CliRunner().invoke(app, ["setup", "--yes"]).exit_code == 0
        assert CliRunner().invoke(app, ["scan", "--auto", "--yes"]).exit_code == 0

        assert len(recorded) == 2
        assert recorded[0] == recorded[1], (
            "`ramp setup` must be `ramp scan --auto`, not a second flow beside it"
        )

    def test_it_asks_before_writing_unless_told_not_to(
        self, recorded: list[tuple[Any, ...]]
    ) -> None:
        CliRunner().invoke(app, ["setup"])
        CliRunner().invoke(app, ["setup", "--yes"])

        assert recorded[0][YES_AT] is False
        assert recorded[1][YES_AT] is True

    def test_help_names_it_as_the_first_thing_to_run(self) -> None:
        result = CliRunner().invoke(app, ["setup", "--help"])

        assert result.exit_code == 0
        assert "run this first" in result.output


class TestTheEmptyStateHasOneAnswer:
    def test_bare_ramp_points_at_setup_when_nothing_is_configured(
        self, isolated_home: Path
    ) -> None:
        result = CliRunner().invoke(app, [])

        assert result.exit_code == 0
        assert "ramp setup" in result.output

    def test_bare_ramp_is_quiet_once_a_provider_exists(self, isolated_home: Path) -> None:
        (isolated_home / "config.yaml").write_text(
            'providers:\n  - {name: lan, url: "http://192.0.2.24:8000"}\n', encoding="utf-8"
        )

        result = CliRunner().invoke(app, [])

        assert result.exit_code == 0
        assert "no providers configured" not in result.output

    def test_a_broken_config_still_leaves_help_working(self, isolated_home: Path) -> None:
        """`ramp --help` is what someone reaches for when something is already wrong."""
        (isolated_home / "config.yaml").write_text("model: [this is not\n", encoding="utf-8")

        result = CliRunner().invoke(app, [])

        assert result.exit_code == 0, result.output
        assert "Usage" in result.output

    def test_nothing_points_at_the_inert_key_any_more(self, isolated_home: Path) -> None:
        """The resolve error named `model.default`, which `roles:` makes inert."""
        from ramp.config.schema import Config
        from ramp.provider.registry import ProviderRegistry

        registry = ProviderRegistry(Config(), isolated_home / "cache")
        with pytest.raises(Exception) as caught:
            import asyncio

            asyncio.run(registry.resolve())

        message = str(caught.value)
        assert "ramp setup" in message
        assert "model.default" not in message


class TestDiscoverHandsBackACommand:
    """It printed YAML to paste into a file while `providers add` did the whole job.

    The shortest path from "what is this box serving?" to "ramp uses it" ran through a
    text editor for no reason. Not a `--save` flag on `discover`: that would be a second
    writer for what `providers add` already does, probe included.
    """

    @pytest.fixture
    def probed(self, monkeypatch: pytest.MonkeyPatch, isolated_home: Path) -> None:
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        async def fake_discover(self: Any, address: str, **_: Any) -> DiscoveryResult:
            return DiscoveryResult(
                address=address,
                healthy=True,
                models=[ModelInfo(id="/app/models/big", context_window=262_144)],
                server="vllm",
            )

        async def noop(self: Any) -> None:
            return None

        monkeypatch.setattr("ramp.provider.discovery.AutoDiscovery.discover", fake_discover)
        monkeypatch.setattr("ramp.provider.discovery.AutoDiscovery.aclose", noop)

    def test_it_prints_a_command_you_can_run(self, probed: None) -> None:
        result = CliRunner().invoke(app, ["discover", "192.0.2.10:8000"])

        assert result.exit_code == 0, result.output
        assert "ramp providers add" in result.output
        assert "192.0.2.10:8000" in result.output

    def test_it_no_longer_prints_yaml_to_paste(self, probed: None) -> None:
        result = CliRunner().invoke(app, ["discover", "192.0.2.10:8000"])

        assert "providers: [{" not in result.output

    def test_what_the_box_serves_is_still_shown(self, probed: None) -> None:
        result = CliRunner().invoke(app, ["discover", "192.0.2.10:8000"])

        assert "/app/models/big" in result.output
        assert "262,144" in result.output
