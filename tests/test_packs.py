"""Tool packs, including the small-window default."""

from __future__ import annotations

from pathlib import Path

from ramp.config.schema import ToolConfig
from ramp.tool.packs import SMALL_WINDOW, SMALL_WINDOW_DISABLED, for_window
from ramp.tool.registry import ToolRegistry


class TestForWindow:
    def test_a_large_window_leaves_the_config_alone(self) -> None:
        tool = ToolConfig()
        assert for_window(tool, 262_144) is tool
        assert for_window(tool, SMALL_WINDOW) is tool

    def test_an_unknown_window_fails_open(self) -> None:
        tool = ToolConfig()
        assert for_window(tool, None) is tool

    def test_a_small_window_withholds_the_expensive_tools(self) -> None:
        narrowed = for_window(ToolConfig(), 32_768)
        assert "core" in narrowed.packs
        assert "general" in narrowed.packs
        for name in SMALL_WINDOW_DISABLED:
            assert name in narrowed.disabled

    def test_an_explicit_pack_list_is_untouched(self) -> None:
        tool = ToolConfig(packs=["shell"])
        assert for_window(tool, 8_192) is tool

    def test_existing_disabled_names_are_kept(self) -> None:
        narrowed = for_window(ToolConfig(disabled=["web_search"]), 32_768)
        assert "web_search" in narrowed.disabled
        assert "browser" in narrowed.disabled


class TestSmallWindowRegistry:
    def test_browser_is_hidden_and_read_file_is_not(self) -> None:
        registry = ToolRegistry(for_window(ToolConfig(), 32_768))
        registry.discover()
        names = {t.name for t in registry.available()}
        assert "read_file" in names
        assert "terminal" in names
        assert "browser" not in names
        assert "delegate" not in names
        assert "code_intel" not in names
        assert "skill_write" not in names


class TestRuntimeAppliesTheWindow:
    async def test_a_capped_small_window_hides_browser(self, tmp_path: Path, workspace: Path) -> None:
        from ramp.cli.runtime import Runtime

        home = tmp_path / "home"
        home.mkdir()
        (home / "config.yaml").write_text("model:\n  context_window_cap: 32768\n")
        runtime = await Runtime.create(workdir=workspace, home=home)
        try:
            names = {t.name for t in runtime.registry.available()}
            assert "read_file" in names
            assert "browser" not in names
        finally:
            await runtime.aclose()

    async def test_an_explicit_pack_list_wins(self, tmp_path: Path, workspace: Path) -> None:
        from ramp.cli.runtime import Runtime

        home = tmp_path / "home"
        home.mkdir()
        (home / "config.yaml").write_text(
            "model:\n  context_window_cap: 32768\n"
            "tool:\n  packs: [shell]\n"
        )
        runtime = await Runtime.create(workdir=workspace, home=home)
        try:
            names = {t.name for t in runtime.registry.available()}
            assert "terminal" in names
            assert "read_file" not in names
        finally:
            await runtime.aclose()
