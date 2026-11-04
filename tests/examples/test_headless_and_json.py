"""examples/headless-and-json: the NDJSON stream, `--until`, and an attached image.

Every command here is the README's own line, run through `CliRunner` against the
scripted `test` endpoint. `--until` is the interesting one: the condition is a real
subprocess (`python3 check.py`) against a real file in a temp workspace, so what is
being proven is the loop's contract -- checked before the first attempt, re-checked
after each, the command's own output handed back -- and not a mocked notion of it.

The image assertion reads the request body the endpoint received, which is why the
fake sits below the SSE parser: `ScriptedProvider.requests` holds what ramp actually
sent, `image_url` part and `enable_thinking: False` included.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import (
    EXAMPLES,
    argv,
    assert_output,
    block,
    check_command,
    output,
    ramp_segments,
)
from tests.scripted import text_turn, tool_turn


def _content_parts(request: dict[str, Any]) -> list[Any]:
    """Every user message's content, flattened -- a string or a list of parts."""
    parts: list[Any] = []
    for message in request.get("messages", []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        parts.extend(content if isinstance(content, list) else [content])
    return parts


def test_the_shipped_wrapper_runs_a_real_ramp_command(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`summarise.sh` needs `jq`, which ramp does not depend on, so the script is not
    executed. Its `waive` line is still checked against the CLI tree and then run
    through `CliRunner`, because a wrapper that shells out to an option ramp does not
    have is a wrapper that fails on the machine it was copied to."""
    ws = tmp_path / "headless-workspace"
    provider = scripted_cli("headless-and-json", text_turn("Added one."), workspace=ws)
    monkeypatch.chdir(ws)

    script = (EXAMPLES / "headless-and-json" / "workspace" / "summarise.sh").read_text(
        encoding="utf-8"
    )
    commands = ramp_segments(script)
    assert len(commands) == 1, f"expected one ramp command in the wrapper, got {commands}"
    for tokens in commands:
        check_command(tokens)

    tokens = [t if t != "$1" else "add a docstring to check.py" for t in commands[0]]
    result = CliRunner().invoke(app, tokens)

    assert result.exit_code == 0, result.output
    assert provider.turns == 1
    summary = json.loads([line for line in result.stdout.splitlines() if line.strip()][-1])
    assert {"outcome", "exit_code"} <= set(summary), (
        f"the wrapper's jq filter reads fields the summary does not carry: {sorted(summary)}"
    )


def test_the_json_stream_is_one_object_per_line_ending_in_a_summary(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "headless-workspace"
    scripted_cli("headless-and-json", text_turn("Hello."), workspace=ws)
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("headless-and-json", "json")))

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, result.output
    for line in lines:
        assert isinstance(json.loads(line), dict), f"not one object per line: {line!r}"
    assert json.loads(lines[-1])["type"] == "summary"
    assert_output(output("headless-and-json", "json"), result.output)


def test_until_retries_until_the_command_passes(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "headless-workspace"
    provider = scripted_cli(
        "headless-and-json",
        text_turn("I read check.py and changed nothing."),
        tool_turn(("c1", "write_file", {"path": "greeting.txt", "content": "hello\n"})),
        text_turn("wrote greeting.txt"),
        workspace=ws,
    )
    monkeypatch.chdir(ws)
    assert not (ws / "greeting.txt").exists()

    result = CliRunner().invoke(app, argv(block("headless-and-json", "until")))

    assert result.exit_code == 0, result.output
    assert (ws / "greeting.txt").read_text(encoding="utf-8").strip() == "hello"
    assert provider.turns == 3, "two attempts, the second of which took a tool turn"
    assert_output(output("headless-and-json", "until"), result.output)


def test_the_attempt_budget_ends_the_run_with_exit_1(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "headless-workspace"
    scripted_cli(
        "headless-and-json",
        text_turn("I read check.py and changed nothing."),
        workspace=ws,
    )
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("headless-and-json", "attempts")))

    assert result.exit_code == 1, result.output
    assert not (ws / "greeting.txt").exists()
    assert_output(output("headless-and-json", "attempts"), result.output)


def test_an_attached_image_reaches_the_request_with_thinking_off(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "headless-workspace"
    provider = scripted_cli(
        "headless-and-json", text_turn("A one-pixel transparent PNG."), workspace=ws
    )
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("headless-and-json", "image")))

    assert result.exit_code == 0, result.output
    assert_output(output("headless-and-json", "image"), result.output)
    sent = provider.requests[-1]
    images = [
        part
        for part in _content_parts(sent)
        if isinstance(part, dict) and part.get("type") == "image_url"
    ]
    assert len(images) == 1, f"no image part in the request: {sent['messages']}"
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert sent["chat_template_kwargs"]["enable_thinking"] is False, (
        "a vision turn turns thinking off; see ramp/agent/loop.py"
    )
