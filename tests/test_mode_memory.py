"""`permission.remember_mode`: the TUI reopens in the last mode chosen here."""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.tui import mode_memory
from ramp.tui.app import RampApp
from ramp.tui.modes import Mode


def test_it_round_trips_per_workspace(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    mode_memory.save(tmp_path / "state", a, "auto")
    assert mode_memory.load(tmp_path / "state", a) == "auto"
    assert mode_memory.load(tmp_path / "state", b) is None


def test_a_corrupt_file_reads_as_nothing(tmp_path: Path) -> None:
    (tmp_path / mode_memory.FILE).write_text("{not json")
    assert mode_memory.load(tmp_path, tmp_path) is None
    mode_memory.save(tmp_path, tmp_path, "manual")
    assert mode_memory.load(tmp_path, tmp_path) == "manual"


@pytest.fixture
async def remembering(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(
        workdir=workspace, home=isolated_home, cli_overrides={"permission": {"remember_mode": True}}
    )
    yield rt
    await rt.aclose()


async def test_the_tui_saves_and_restores_the_dial(workspace: Path, isolated_home: Path) -> None:
    overrides = {"permission": {"remember_mode": True}}
    first = await Runtime.create(workdir=workspace, home=isolated_home, cli_overrides=overrides)
    app = RampApp(first)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.set_mode(Mode.AUTO)
    assert mode_memory.load(first.paths.root, workspace) == "auto"

    # The app closes its runtime on unmount; the next launch is a new one.
    second = await Runtime.create(workdir=workspace, home=isolated_home, cli_overrides=overrides)
    assert second.permission.mode == "dev"
    app = RampApp(second, restore_mode=True)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.mode is Mode.AUTO


async def test_an_explicit_mode_flag_wins(remembering: Runtime) -> None:
    mode_memory.save(remembering.paths.root, remembering.workdir, "auto")
    app = RampApp(remembering, restore_mode=False)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.mode is Mode.NORMAL


async def test_plan_mode_is_never_saved(remembering: Runtime) -> None:
    app = RampApp(remembering)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.set_mode(Mode.PLAN)
    assert mode_memory.load(remembering.paths.root, remembering.workdir) is None


async def test_off_by_default(workspace: Path, isolated_home: Path) -> None:
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    try:
        app = RampApp(rt)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.AUTO)
        assert mode_memory.load(rt.paths.root, rt.workdir) is None
    finally:
        await rt.aclose()
