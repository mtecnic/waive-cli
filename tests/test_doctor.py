"""`waive doctor` asks, before the first task, everything a first task would find out.

Each check is a small function over things ramp already knows, so they are tested here
without a network; the tool-calling probe goes through a real `Endpoint` over httpx's
MockTransport, because that is the check whose whole point is what the server says.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ramp.cli import doctor
from ramp.provider.endpoint import Endpoint
from ramp.provider.registry import ResolvedModel


def resolved(window: int, *, measured: bool = True, handler: object = None) -> ResolvedModel:
    transport = httpx.MockTransport(handler or (lambda r: httpx.Response(500)))  # type: ignore[arg-type]
    endpoint = Endpoint("lan", "http://gpubox:8000", client=httpx.AsyncClient(transport=transport))
    return ResolvedModel(
        provider="lan", model_id="qwen", endpoint=endpoint,
        context_window=window, context_window_measured=measured,
    )


class TestTheWindow:
    def test_a_measured_large_window_is_fine(self) -> None:
        check = doctor.check_window(resolved(262_144), "main")
        assert check.status == "ok" and "262,144 tokens, 65,536 per reply" in check.detail

    def test_an_unmeasured_window_names_the_setting(self) -> None:
        check = doctor.check_window(resolved(8_192, measured=False), "main")
        assert check.status == "warn"
        assert "`context_window` on provider 'lan'" in check.detail

    def test_a_small_window_says_what_it_costs(self) -> None:
        check = doctor.check_window(resolved(32_768), "subagent")
        assert check.status == "warn" and "8,192 per reply" in check.detail


class TestToolCalling:
    """The failure only a request with tools attached reveals: a vLLM without
    `--enable-auto-tool-choice` lists models and answers plain prompts fine."""

    async def test_a_model_that_calls_the_tool(self) -> None:
        seen: list[dict] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}],
            }}]})

        check = await doctor.check_tool_calling(resolved(65_536, handler=handler))
        assert check.status == "ok"
        assert seen[0]["tools"][0]["function"]["name"] == "ping"

    async def test_a_server_that_refuses_tools_fails_with_its_own_words(self) -> None:
        message = '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'
        check = await doctor.check_tool_calling(resolved(
            65_536, handler=lambda r: httpx.Response(400, json={"error": {"message": message}})
        ))
        assert check.status == "fail" and "--enable-auto-tool-choice" in check.detail

    async def test_a_model_that_answers_in_text_is_a_warning(self) -> None:
        check = await doctor.check_tool_calling(resolved(65_536, handler=lambda r: httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "pong"}}]}
        )))
        assert check.status == "warn" and "answered in text" in check.detail


class TestThePlatform:
    def test_native_windows_is_a_failure_that_names_wsl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(doctor.platform, "system", lambda: "Windows")
        [check] = [c for c in doctor.check_platform() if c.name == "platform"]
        assert check.status == "fail" and "WSL" in check.detail

    def test_macos_names_arp_and_ifconfig(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(doctor.platform, "system", lambda: "Darwin")
        [check] = [c for c in doctor.check_platform() if c.name == "platform"]
        assert check.status == "warn"
        assert "arp" in check.detail and "ifconfig" in check.detail

    def test_a_missing_ripgrep_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = doctor.shutil.which
        monkeypatch.setattr(doctor.shutil, "which", lambda p: None if p == "rg" else real(p))
        [check] = [c for c in doctor.check_platform() if c.name == "rg"]
        assert check.status == "fail" and "search_files" in check.detail


class TestTheWholeRun:
    async def test_no_providers_says_how_to_add_one(self, tmp_path: Path) -> None:
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=tmp_path, home=tmp_path / "home")
        try:
            checks = await doctor.diagnose(runtime, probe=False)
        finally:
            await runtime.aclose()
        [providers] = [c for c in checks if c.name == "providers"]
        assert providers.status == "fail" and "waive setup" in providers.detail

    async def test_a_provider_with_no_key_is_not_called_down(self, tmp_path: Path) -> None:
        from ramp.cli.runtime import Runtime

        home = tmp_path / "home"
        home.mkdir()
        (home / "config.yaml").write_text(
            "providers:\n  - name: openrouter\n    url: https://openrouter.ai/api\n"
            "    api_key: $ENV:RAMP_TEST_NOT_SET_ANYWHERE\n"
        )
        runtime = await Runtime.create(workdir=tmp_path, home=home)
        try:
            checks = await doctor.diagnose(runtime, probe=False)
        finally:
            await runtime.aclose()
        [check] = [c for c in checks if c.name == "openrouter"]
        assert check.status == "fail"
        assert "RAMP_TEST_NOT_SET_ANYWHERE" in check.detail
        assert "is the model server running" not in check.detail
