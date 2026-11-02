"""`ramp.sdk`: the agent loop as a library, against a scripted model."""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.sdk import Session
from ramp.testing.scripted import ScriptedProvider, install, scripted_config, text_turn, tool_turn


def opener(home: Path, workspace: Path, provider: ScriptedProvider, **options: object):  # type: ignore[no-untyped-def]
    (home / "config.yaml").write_text(scripted_config())
    return Session.open(workspace, home=home, prepare=lambda rt: install(rt, provider), **options)  # type: ignore[arg-type]


async def test_run_returns_the_answer_and_what_changed(isolated_home: Path, workspace: Path) -> None:
    provider = ScriptedProvider(
        tool_turn(("c1", "write_file", {"path": "hello.txt", "content": "hi\n"})),
        text_turn("wrote hello.txt"),
    )
    async with opener(isolated_home, workspace, provider, mode="auto") as session:
        result = await session.run("make hello.txt")
    assert result.ok and result.text == "wrote hello.txt"
    assert any(path.endswith("hello.txt") for path in result.files_changed)
    assert (workspace / "hello.txt").read_text() == "hi\n"
    assert [e["type"] for e in result.events][-1] == "turn_complete"


async def test_stream_yields_wire_events(isolated_home: Path, workspace: Path) -> None:
    provider = ScriptedProvider(text_turn("streamed"))
    async with opener(isolated_home, workspace, provider) as session:
        types = [event["type"] async for event in session.stream("hi")]
    assert "text_delta" in types and types[-1] == "turn_complete"


async def test_the_approver_answers_permission_questions(isolated_home: Path, workspace: Path) -> None:
    asked: list[str] = []

    def approve(request):  # type: ignore[no-untyped-def]
        asked.append(request.resource or "")
        return False

    provider = ScriptedProvider(
        tool_turn(("c1", "terminal", {"command": "echo hi"})),
        text_turn("done"),
    )
    async with opener(isolated_home, workspace, provider, mode="normal", approve=approve) as session:
        result = await session.run("run it")
    assert asked == ["echo hi"]
    assert result.ok


async def test_an_unknown_mode_is_refused(isolated_home: Path, workspace: Path) -> None:
    with pytest.raises(ValueError, match="unknown mode"):
        async with opener(isolated_home, workspace, ScriptedProvider(), mode="yolo"):
            pass
