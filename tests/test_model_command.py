"""`/model` — switching, and borrowing a model from an address.

The switch was broken and looked like it worked: setting `app.model_ref` updated the
status bar while the loop went on sampling the old model, because the loop is built once
at mount rather than rebuilt per prompt.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ramp.cli.runtime import Runtime
from ramp.tui.app import RampApp
from ramp.tui.commands import _looks_like_address, dispatch


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def models_body(model: str = "/app/models/borrowed-27b", context: int = 65536) -> dict:
    return {
        "object": "list",
        "data": [
            {"id": model, "object": "model", "owned_by": "vllm", "max_model_len": context}
        ],
    }


class TestTellingARefFromAnAddress:
    @pytest.mark.parametrize(
        "text",
        ["192.0.2.42", "192.0.2.42:8001", "workstation.lan", "localhost:1234"],
    )
    def test_an_address_has_no_slash(self, text: str) -> None:
        assert _looks_like_address(text)

    @pytest.mark.parametrize(
        "text",
        ["lan/Qwen3.8-27B-NVFP4", "lan2/small", "lan//app/models/full-path"],
    )
    def test_a_reference_does(self, text: str) -> None:
        assert not _looks_like_address(text)


class TestSwitchingActuallySwitches:
    async def test_the_loop_follows_the_switch(self, runtime: Runtime) -> None:
        """The bug this pins: only `app.model_ref` moved, so the status bar changed and
        the model did not."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None

            await dispatch(app, "model", "lan/somewhere-else")
            await pilot.pause()

            assert app.model_ref == "lan/somewhere-else"
            assert app.loop.model_ref == "lan/somewhere-else", (
                "the loop kept sampling the old model while the UI said otherwise"
            )

    async def test_it_does_not_touch_the_saved_config(self, runtime: Runtime) -> None:
        """A borrowed model must not become the machine's default."""
        before = runtime.config.model.default
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "lan/temporary")
            await pilot.pause()

        assert runtime.config.model.default == before


class TestTheUiNamesTheModelThatRuns:
    """`model.default` is inert once `roles:` names main -- but it was what was shown.

    Measured on a real config carrying both dialects: the status bar rendered
    `unsloth--Qwen3.8-27B-NVFP4`, a model that box had stopped serving, while every turn
    ran `Qwen3.8-27B`. `/model` marked the same dead ref `← active`. Four surfaces asked
    `model.default`; the answer lives in `ModelConfig.primary`.
    """

    @staticmethod
    def _both_dialects(runtime: Runtime) -> None:
        runtime.config.model.default = "lan/stale-name"
        runtime.config.model.roles = {"main": ["lan/actually-running"]}

    async def test_the_status_bar_shows_the_route_head(self, runtime: Runtime) -> None:
        self._both_dialects(runtime)
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.refresh_status()
            await pilot.pause()

            assert "actually-running" in app.status.last_text
            assert "stale-name" not in app.status.last_text, (
                "the bar named a model no turn would ever use"
            )

    async def test_the_active_marker_ignores_the_inert_default(
        self, runtime: Runtime
    ) -> None:
        self._both_dialects(runtime)
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            from ramp.tui import commands

            assert (
                commands._active_ref(app) == "lan/actually-running"
            ), "`/model` marked a ref that appears in no live chain"

    async def test_an_explicit_switch_still_wins(self, runtime: Runtime) -> None:
        """`/model` is still the session's override -- the fix must not outrank it."""
        self._both_dialects(runtime)
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "lan/chosen-by-hand")
            await pilot.pause()
            app.refresh_status()
            await pilot.pause()

            assert "chosen-by-hand" in app.status.last_text


class TestBorrowingFromAnAddress:
    async def test_a_single_model_is_adopted_without_a_prompt(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One model on the box is not a choice, so it does not ask."""

        async def fake_probe(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            from ramp.provider.cache import DiscoveryResult
            from ramp.provider.endpoint import parse_models_payload

            return [
                DiscoveryResult(
                    address=f"http://{host}:8000",
                    healthy=True,
                    models=parse_models_payload(models_body()),
                    server="vllm",
                )
            ]

        monkeypatch.setattr(runtime.providers, "probe_host", fake_probe)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "192.0.2.42")
            await pilot.pause()

        assert app.model_ref == "lan42/borrowed-27b"
        assert app.loop is not None and app.loop.model_ref == "lan42/borrowed-27b"

    async def test_the_endpoint_becomes_resolvable(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Adopting has to register the endpoint, or the ref names a provider that does
        not exist and the next turn fails."""

        async def fake_probe(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            from ramp.provider.cache import DiscoveryResult
            from ramp.provider.endpoint import parse_models_payload

            return [
                DiscoveryResult(
                    address=f"http://{host}:8000",
                    healthy=True,
                    models=parse_models_payload(models_body()),
                )
            ]

        monkeypatch.setattr(runtime.providers, "probe_host", fake_probe)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "10.0.0.7")
            await pilot.pause()

        assert "lan7" in runtime.providers.names

    async def test_an_address_serving_nothing_says_so(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def nothing(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            return []

        monkeypatch.setattr(runtime.providers, "probe_host", nothing)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = app.model_ref
            await dispatch(app, "model", "10.0.0.9")
            await pilot.pause()

        assert app.model_ref == before, "a failed scan must not clear the model"

    async def test_an_explicit_port_narrows_the_scan(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, object] = {}

        async def record(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            seen["host"], seen["ports"] = host, ports
            return []

        monkeypatch.setattr(runtime.providers, "probe_host", record)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "10.0.0.5:8001")
            await pilot.pause()

        assert seen == {"host": "10.0.0.5", "ports": [8001]}


class TestTheRegistrySeam:
    async def test_adopt_registers_and_is_not_persisted(self, runtime: Runtime) -> None:
        runtime.providers.adopt("borrowed", "http://10.0.0.3:8000")

        assert "borrowed" in runtime.providers.names
        assert all(p.name != "borrowed" for p in runtime.config.providers), (
            "a borrowed endpoint must evaporate on restart, not join the config"
        )

    async def test_probe_host_finds_a_live_endpoint(self, runtime: Runtime) -> None:
        """Through the real staged scan, with the HTTP layer mocked below the parser."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=models_body())

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        runtime.providers._discovery._client = client
        runtime.providers._discovery._owns_client = False
        try:
            found = await runtime.providers.probe_host("10.0.0.4", [8000])
        finally:
            await client.aclose()

        assert len(found) == 1
        assert found[0].models[0].short_name == "borrowed-27b"


class TestChoosingBetweenSeveral:
    async def test_several_models_offer_a_picker(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One model is not a choice and does not ask; two are and does."""

        async def two(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            from ramp.provider.cache import DiscoveryResult
            from ramp.provider.endpoint import ModelInfo

            return [
                DiscoveryResult(
                    address=f"http://{host}:8000",
                    healthy=True,
                    models=[
                        ModelInfo(id="/app/models/one", context_window=65536),
                        ModelInfo(id="/app/models/two", context_window=131072),
                    ],
                )
            ]

        monkeypatch.setattr(runtime.providers, "probe_host", two)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            offered: dict[str, object] = {}

            async def fake_pick(role, refs, *, current="", detail=""):  # type: ignore[no-untyped-def]
                offered["refs"] = refs
                offered["detail"] = detail
                return refs[1]

            app._pick_model = fake_pick  # type: ignore[method-assign]
            await dispatch(app, "model", "10.0.0.8")
            await pilot.pause()

        assert offered["refs"] == ("lan8/one", "lan8/two")
        assert "10.0.0.8" in str(offered["detail"])
        assert app.model_ref == "lan8/two"

    async def test_cancelling_the_picker_changes_nothing(
        self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def two(host: str, ports: list[int] | None = None):  # type: ignore[no-untyped-def]
            from ramp.provider.cache import DiscoveryResult
            from ramp.provider.endpoint import ModelInfo

            return [
                DiscoveryResult(
                    address=f"http://{host}:8000",
                    healthy=True,
                    models=[
                        ModelInfo(id="/app/models/one", context_window=65536),
                        ModelInfo(id="/app/models/two", context_window=131072),
                    ],
                )
            ]

        monkeypatch.setattr(runtime.providers, "probe_host", two)

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = app.model_ref

            async def cancelled(role, refs, *, current="", detail=""):  # type: ignore[no-untyped-def]
                return ""

            app._pick_model = cancelled  # type: ignore[method-assign]
            await dispatch(app, "model", "10.0.0.8")
            await pilot.pause()

        assert app.model_ref == before
        assert "lan8" not in runtime.providers.names, "a cancelled pick adopts nothing"
