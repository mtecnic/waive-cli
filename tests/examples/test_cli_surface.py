"""Every command line an example README shows exists in the CLI.

`check_command` walks the Typer command tree with the README's own tokens, so an
invented flag, a misspelled subcommand or one positional too many fails with the
example and line that carries it. The unit cases pin what the checker accepts and
refuses; the sweep applies it to every `run` and `doc` block in every README.
"""

from __future__ import annotations

import pytest

from tests.examples.corpus import (
    DIRS,
    Block,
    blocks,
    check_command,
    ramp_segments,
    validate,
)

COMMAND_BLOCKS: list[Block] = [
    b
    for d in DIRS
    for b in blocks(d / "README.md")
    if validate(b) is None and b.roles[0] in ("run", "doc")
]


class TestCheckCommand:
    @pytest.mark.parametrize(
        "tokens",
        [
            ["run", "--json", "x"],
            ["run", "--quiet", "say hello"],
            ["goal", "x", "--metric", "X", "--minimize"],
            ["goal", "x", "--metric=X", "--maximize", "--target", "3"],
            ["mcp", "add", "n", "c", "a", "b"],
            ["mcp", "add", "n", "--url", "https://mcp.invalid/mcp", "--oauth"],
            ["--help"],
            ["run", "--help"],
            ["skills", "--help"],
            ["skills", "add", "--help"],
            ["run", "-C", "<DIR>", "--yes", "fix it"],
            ["providers", "add", "openrouter"],
            ["trust", ".", "--show"],
            ["--version"],
        ],
        ids=lambda tokens: " ".join(tokens),
    )
    def test_accepts(self, tokens: list[str]) -> None:
        check_command(tokens)

    @pytest.mark.parametrize(
        ("tokens", "message"),
        [
            (["run", "--no-such-flag"], "--no-such-flag is not an option"),
            (["skills", "adde"], "unknown subcommand 'adde'"),
            (["providers", "add", "--nope"], "--nope is not an option"),
            (["run", "-yq", "x"], "-yq is not an option"),
            (["discover", "a", "b"], "at most 1 positional"),
            (["models", "--roles", "extra"], "at most 0 positional"),
            (["goal", "x", "--metric"], "--metric needs a value"),
            (["nosuch"], "unknown subcommand 'nosuch'"),
        ],
        ids=lambda value: " ".join(value) if isinstance(value, list) else value,
    )
    def test_refuses(self, tokens: list[str], message: str) -> None:
        with pytest.raises(AssertionError, match=message):
            check_command(tokens)


@pytest.mark.parametrize("b", COMMAND_BLOCKS, ids=lambda b: f"{b.example}:{b.line}")
def test_every_command_block_is_a_real_command(b: Block) -> None:
    commands = ramp_segments(b.body)
    if b.roles == ["run"]:
        assert commands, f"{b.location}: a run block must carry a `waive ...` line"
    for tokens in commands:
        try:
            check_command(tokens)
        except AssertionError as exc:
            raise AssertionError(f"{b.location}: waive {' '.join(tokens)}: {exc}") from None
