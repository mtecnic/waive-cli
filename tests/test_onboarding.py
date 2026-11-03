"""The first command someone runs, and what they are told when nothing is configured.

Three places used to answer "nothing is configured" three different ways, and one of
them named `model.default` -- a key that goes inert the moment `roles:` exists, so a new
user was pointed at a setting that may do nothing. `waive init` sounds like setup and is
not: it writes a project instruction file *by asking the model*, so it needs a working
model already. The flow that does the job, `waive scan --auto`, could not be guessed.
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

    Anything that made `waive setup` behave differently from the command it aliases would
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
            "`waive setup` must be `waive scan --auto`, not a second flow beside it"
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
        assert "waive setup" in result.output

    def test_bare_ramp_is_quiet_once_a_provider_exists(self, isolated_home: Path) -> None:
        (isolated_home / "config.yaml").write_text(
            'providers:\n  - {name: lan, url: "http://192.0.2.24:8000"}\n', encoding="utf-8"
        )

        result = CliRunner().invoke(app, [])

        assert result.exit_code == 0
        assert "no providers configured" not in result.output

    def test_a_broken_config_still_leaves_help_working(self, isolated_home: Path) -> None:
        """`waive --help` is what someone reaches for when something is already wrong."""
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
        assert "waive setup" in message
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
        assert "waive providers add" in result.output
        assert "192.0.2.10:8000" in result.output

    def test_it_no_longer_prints_yaml_to_paste(self, probed: None) -> None:
        result = CliRunner().invoke(app, ["discover", "192.0.2.10:8000"])

        assert "providers: [{" not in result.output

    def test_what_the_box_serves_is_still_shown(self, probed: None) -> None:
        result = CliRunner().invoke(app, ["discover", "192.0.2.10:8000"])

        assert "/app/models/big" in result.output
        assert "262,144" in result.output


class TestTheCliMirrorsTheManager:
    """`waive model` is the CLI's single door to the same four operations.

    The existing verbs still work -- `waive models`, `waive providers add/remove`,
    `waive scan`, `waive setup` are what the examples and any script already use, so this
    is one door added rather than five removed. All of them reach the same functions in
    `ramp/provider/admin.py`.
    """

    @pytest.fixture
    def home(self, isolated_home: Path) -> Path:
        (isolated_home / "config.yaml").write_text(
            "model:\n  roles:\n    main:\n      - lan/qwen\n\nproviders:\n"
            '  - {name: lan, url: "http://192.0.2.24:8000"}\n',
            encoding="utf-8",
        )
        return isolated_home

    def test_set_writes_the_role(self, home: Path) -> None:
        import yaml

        result = CliRunner().invoke(app, ["model", "set", "mechanical", "lan/other"])

        assert result.exit_code == 0, result.output
        roles = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert roles["mechanical"][0] == "lan/other"
        assert roles["main"] == ["lan/qwen"], "only the named role moved"

    def test_set_refuses_an_unknown_role(self, home: Path) -> None:
        before = (home / "config.yaml").read_text(encoding="utf-8")

        result = CliRunner().invoke(app, ["model", "set", "orchestrator", "lan/qwen"])

        assert result.exit_code == 2
        assert (home / "config.yaml").read_text(encoding="utf-8") == before

    def test_set_refuses_an_unconfigured_provider(self, home: Path) -> None:
        """A ref naming a provider the file has never heard of resolves to nothing."""
        before = (home / "config.yaml").read_text(encoding="utf-8")

        result = CliRunner().invoke(app, ["model", "set", "main", "nowhere/model"])

        assert result.exit_code == 1
        assert (home / "config.yaml").read_text(encoding="utf-8") == before

    def test_set_refuses_something_that_is_not_a_ref(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["model", "set", "main", "just-a-name"])

        assert result.exit_code == 2

    def test_drop_is_the_same_operation_as_providers_remove(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["model", "drop", "lan", "--yes"])

        assert result.exit_code == 0, result.output
        assert "lan" not in (home / "config.yaml").read_text(encoding="utf-8")

    def test_the_old_verbs_still_exist(self) -> None:
        """One door added, not five removed: scripts and examples use these."""
        import typer

        root: Any = typer.main.get_command(app)
        assert "models" in root.commands
        assert "setup" in root.commands
        assert "scan" in root.commands
        assert "providers" in root.commands
