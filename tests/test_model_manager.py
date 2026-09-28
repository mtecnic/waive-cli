"""The model manager: one screen for scan, select, assign and drop.

Four commands used to answer one question -- `/model` listed refs as text, `/models`
walked all three roles, `/keep` promoted the current pick, `/model <host>` borrowed from
an address -- and the form most people try first, bare `/model`, was the only one that
could not act on what it had just shown.

The screen is a view: it returns a `ManagerResult` and the handler applies it. That is
what lets every mutation be tested without driving a terminal, and it is why
`ramp/provider/admin.py` exists rather than config writes living inside a Textual screen.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.config.schema import Config, ModelConfig, ProviderConfig
from ramp.provider.admin import ModelRow, drop_provider, rows
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo
from ramp.tui.app import RampApp
from ramp.tui.dialogs import LEGEND, LEGEND_WIDTH


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def network() -> dict[str, DiscoveryResult]:
    return {
        "lan": DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            latency_ms=17.0,
            models=[ModelInfo(id="/app/models/Qwen3.8-27B", context_window=262144)],
        ),
        "lan2": DiscoveryResult(
            address="http://192.0.2.30:8000",
            healthy=True,
            models=[ModelInfo(id="qwen3.6-35b", context_window=131072)],
        ),
        "openrouter": DiscoveryResult(
            address="https://openrouter.ai/api", healthy=False, error="key unset"
        ),
    }


def a_config() -> Config:
    return Config(
        model=ModelConfig(
            roles={
                "main": ["lan/Qwen3.8-27B", "lan2/qwen3.6-35b"],
                "subagent": ["lan/Qwen3.8-27B"],
                "mechanical": ["lan2/qwen3.6-35b"],
            }
        ),
        providers=[
            ProviderConfig(name="lan", url="http://192.0.2.24:8000"),
            ProviderConfig(name="lan2", url="http://192.0.2.30:8000"),
            ProviderConfig(name="openrouter", url="https://openrouter.ai/api"),
        ],
    )


class TestTheRowsAreComputedWithoutAUi:
    """Pure, so what the user sees can be asserted with no terminal and no network."""

    def test_every_served_model_becomes_a_row(self) -> None:
        listing = rows(a_config(), network())

        assert [r.ref for r in listing if r.selectable] == [
            "lan/Qwen3.8-27B",
            "lan2/qwen3.6-35b",
        ]

    def test_a_dead_provider_is_a_row_not_an_omission(self) -> None:
        """"Nothing there" and "I did not look" are different facts.

        A picker that silently drops an endpoint looks exactly like one that never had it
        configured, which is how a dead box goes unnoticed for a fortnight.
        """
        [dead] = [r for r in rows(a_config(), network()) if not r.selectable]

        assert dead.provider == "openrouter"
        assert dead.error == "key unset"

    def test_marks_distinguish_a_primary_from_a_fallback(self) -> None:
        listing = {r.ref: r for r in rows(a_config(), network())}

        assert listing["lan/Qwen3.8-27B"].marks == "ms"
        assert listing["lan2/qwen3.6-35b"].marks == "Mk", "main's fallback, mechanical's primary"

    def test_a_provider_serving_nothing_is_not_selectable(self) -> None:
        results = {"lan": DiscoveryResult(address="http://192.0.2.24:8000", healthy=True)}

        [row] = rows(a_config(), results)

        assert not row.selectable
        assert "no models" in row.error


class TestTheLegendFitsTheNarrowestTerminal:
    def test_no_line_is_wider_than_the_budget(self) -> None:
        """One line over and the tail is cut mid-word, so `esc close` simply vanishes.

        Measured at 80 columns: the dialog is 90% wide and pads 2 either side, and the
        first two versions of this legend both lost their last two keys.
        """
        for line in LEGEND:
            assert len(line) <= LEGEND_WIDTH, line

    def test_every_binding_is_named_in_the_legend(self) -> None:
        """A key nobody is told about is a key nobody presses."""
        legend = " ".join(LEGEND)
        for key in ("enter", "m/b/k", "s", "r", "d", "esc"):
            assert key in legend


class TestDrivingItFromThePrompt:
    """Through `/model`, the way a person reaches it.

    Driven from the prompt rather than by awaiting the screen's future directly: a slash
    command is not a Textual worker, and `test_picker.py` records the same shape for the
    same reason. Asserting the *effect* also covers the handler, which is where every
    write happens.
    """

    @staticmethod
    async def _open(app: RampApp, pilot: object) -> bool:
        app.prompt.text = "/model"
        await pilot.press("enter")  # type: ignore[attr-defined]
        for _ in range(80):
            await asyncio.sleep(0.05)
            await pilot.pause()  # type: ignore[attr-defined]
            if type(app.screen).__name__ == "ModelManager":
                return True
        return False

    @staticmethod
    async def _settled(app: RampApp, pilot: object) -> None:
        for _ in range(80):
            await asyncio.sleep(0.05)
            await pilot.pause()  # type: ignore[attr-defined]
            if type(app.screen).__name__ != "ModelManager":
                return

    @pytest.fixture
    def wired(self, runtime: Runtime, isolated_home: Path) -> Runtime:
        (isolated_home / "config.yaml").write_text(
            "model:\n  roles:\n    main:\n      - lan/Qwen3.8-27B\n"
            "    subagent:\n      - lan/Qwen3.8-27B\n"
            "    mechanical:\n      - lan2/qwen3.6-35b\n\nproviders:\n"
            '  - {name: lan, url: "http://192.0.2.24:8000"}\n'
            '  - {name: lan2, url: "http://192.0.2.30:8000"}\n',
            encoding="utf-8",
        )
        runtime.config.model.roles = {
            "main": ["lan/Qwen3.8-27B", "lan2/qwen3.6-35b"],
            "subagent": ["lan/Qwen3.8-27B"],
            "mechanical": ["lan2/qwen3.6-35b"],
        }
        runtime.config.providers = [
            ProviderConfig(name="lan", url="http://192.0.2.24:8000"),
            ProviderConfig(name="lan2", url="http://192.0.2.30:8000"),
        ]

        async def canned(*, force: bool = False) -> dict[str, DiscoveryResult]:
            return {k: v for k, v in network().items() if k != "openrouter"}

        runtime.providers.discover_all = canned  # type: ignore[method-assign]
        return runtime

    async def test_bare_model_opens_the_manager(self, wired: Runtime) -> None:
        """The gap this closes: `/model` printed a list and made you retype a ref."""
        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            assert await self._open(app, pilot), "the manager never came up"

    async def test_enter_uses_the_model_for_this_session_only(
        self, wired: Runtime, isolated_home: Path
    ) -> None:
        before = (isolated_home / "config.yaml").read_text(encoding="utf-8")
        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            assert await self._open(app, pilot)
            await pilot.press("enter")
            await self._settled(app, pilot)

            assert app.model_ref == "lan/Qwen3.8-27B"
            assert app.loop is not None
            assert app.loop.model_ref == "lan/Qwen3.8-27B"

        assert (isolated_home / "config.yaml").read_text(encoding="utf-8") == before, (
            "enter is the session-only action; only m/b/k write"
        )

    async def test_k_saves_it_as_mechanical(
        self, wired: Runtime, isolated_home: Path
    ) -> None:
        import yaml

        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            assert await self._open(app, pilot)
            await pilot.press("k")
            await self._settled(app, pilot)

        roles = yaml.safe_load((isolated_home / "config.yaml").read_text())["model"]["roles"]
        assert roles["mechanical"][0] == "lan/Qwen3.8-27B"
        assert roles["main"][0] == "lan/Qwen3.8-27B", "main was not the role being set"

    async def test_the_old_primary_stays_as_a_fallback(
        self, wired: Runtime, isolated_home: Path
    ) -> None:
        """Promoting a ref must not throw away the chain behind it.

        Coverage moved here from `/keep`, which the manager absorbed.
        """
        import yaml

        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            assert await self._open(app, pilot)
            await pilot.press("k")
            await self._settled(app, pilot)

        chain = yaml.safe_load((isolated_home / "config.yaml").read_text())["model"]["roles"][
            "mechanical"
        ]
        assert chain[0] == "lan/Qwen3.8-27B"
        assert "lan2/qwen3.6-35b" in chain[1:], "the previous primary is still a backup"

    async def test_saving_a_borrowed_model_writes_its_provider_too(
        self, wired: Runtime, isolated_home: Path
    ) -> None:
        """`adopt` writes no config, so the ref would name a provider that is gone.

        A borrowed model lives in this process only -- deliberately, so a colleague's box
        cannot quietly become the machine's default -- which means saving one has to write
        the endpoint as well. This was `/keep`'s job before the manager absorbed it.
        """
        import yaml

        wired.providers.adopt("borrowed", "http://192.0.2.77:8000")

        async def with_borrowed(*, force: bool = False) -> dict[str, DiscoveryResult]:
            return {
                "borrowed": DiscoveryResult(
                    address="http://192.0.2.77:8000",
                    healthy=True,
                    models=[ModelInfo(id="their-model", context_window=65536)],
                )
            }

        wired.providers.discover_all = with_borrowed  # type: ignore[method-assign]

        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            app.adopted["borrowed"] = "http://192.0.2.77:8000"
            assert await self._open(app, pilot)
            await pilot.press("b")
            await self._settled(app, pilot)

        written = yaml.safe_load((isolated_home / "config.yaml").read_text())
        names = {p["name"]: p["url"] for p in written["providers"]}
        assert names["borrowed"] == "http://192.0.2.77:8000"
        assert written["model"]["roles"]["subagent"][0] == "borrowed/their-model"

    async def test_escape_changes_nothing(
        self, wired: Runtime, isolated_home: Path
    ) -> None:
        before = (isolated_home / "config.yaml").read_text(encoding="utf-8")
        app = RampApp(wired)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            started = app.model_ref
            assert await self._open(app, pilot)
            await pilot.press("escape")
            await self._settled(app, pilot)

            assert app.model_ref == started

        assert (isolated_home / "config.yaml").read_text(encoding="utf-8") == before


class TestOneImplementationForBothFrontEnds:
    """`providers remove` and `scan --prune` each had their own copy of this.

    The manager was about to make a third. `docs/CURRENT.md` known debt 9 counts ten
    concepts implemented twice across the two front ends; this is the one that stopped.
    """

    def test_dropping_strips_refs_without_re_ranking(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(
            "model:\n  roles:\n    main:\n      - lan/a\n      - gone/b\n"
            "    subagent:\n      - gone/b\n\nproviders:\n"
            '  - {name: lan, url: "http://192.0.2.24:8000"}\n'
            '  - {name: gone, url: "http://192.0.2.99:8000"}\n'
        )
        config = Config(
            model=ModelConfig(roles={"main": ["lan/a", "gone/b"], "subagent": ["gone/b"]}),
            providers=[
                ProviderConfig(name="lan", url="http://192.0.2.24:8000"),
                ProviderConfig(name="gone", url="http://192.0.2.99:8000"),
            ],
        )

        outcome = drop_provider(path, config, "gone")

        assert outcome.removed
        assert outcome.changed["main"] == "lan/a", "the survivor stayed the primary"
        assert outcome.emptied == ("subagent",)
        assert config.model.roles["main"] == ["lan/a"]
        assert [p.name for p in config.providers] == ["lan"]

    def test_a_row_knows_nothing_about_writing(self) -> None:
        """The dataclass is data. If it grew a `save()` this would be two designs."""
        assert not any(
            callable(getattr(ModelRow, name, None)) and not name.startswith("_")
            for name in ("save", "apply", "write")
        )
