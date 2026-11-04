"""examples/goal-loops: `waive goal --until` and `waive goal --metric`, as documented.

The README's own command lines are what run here -- `argv(block("goal-loops", id))` --
against scripted turns and a real git repository, so the loop, the revert, the guard
and the exit code are the shipped ones. The model is the only thing faked, and it is
faked below the SSE parser.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import argv, assert_output, block, output
from tests.examples.scripts import metric_edits, write_then_done
from tests.scripted import text_turn

EXAMPLE = "goal-loops"
#: Turn 1 changes nothing, so `until/check.py` still exits 1; turn 2 writes the file.
UNTIL_TURNS = (text_turn("Nothing written yet."), *write_then_done("greeting.txt", "hello\n"))


class TestUntil:
    def test_until_stops_when_the_command_passes(self, scripted_cli, example_workspace) -> None:  # type: ignore[no-untyped-def]
        ws = example_workspace(EXAMPLE)
        provider = scripted_cli(EXAMPLE, *UNTIL_TURNS, workspace=ws)

        result = CliRunner().invoke(app, argv(block("goal-loops", "until"), DIR=str(ws)))

        assert result.exit_code == 0, result.output
        assert_output(output("goal-loops", "until"), result.output)
        assert (ws / "greeting.txt").read_text(encoding="utf-8") == "hello\n"
        assert provider.turns == 3, "one turn that did nothing, then a write and its answer"

    def test_until_feeds_the_check_output_back_to_the_model(
        self, scripted_cli, example_workspace
    ) -> None:  # type: ignore[no-untyped-def]
        """The reason a turn did not finish is the check's own stdout; without it the
        model re-explores from the beginning."""
        ws = example_workspace(EXAMPLE)
        provider = scripted_cli(EXAMPLE, *UNTIL_TURNS, workspace=ws)

        result = CliRunner().invoke(app, argv(block("goal-loops", "until"), DIR=str(ws)))

        assert result.exit_code == 0, result.output
        second = provider.requests[1]
        prompts = [m["content"] for m in second["messages"] if m["role"] == "user"]
        assert any("greeting.txt does not exist yet" in str(p) for p in prompts), prompts


class TestMetric:
    def test_metric_keeps_only_the_turns_that_improved(
        self, scripted_cli, example_workspace
    ) -> None:  # type: ignore[no-untyped-def]
        """5 kept, 9 plus a stray file reverted, 3 kept and the target reached."""
        ws = example_workspace(EXAMPLE)
        scripted_cli(EXAMPLE, *metric_edits("metric/data.txt", "extra.txt"), workspace=ws)

        result = CliRunner().invoke(app, argv(block("goal-loops", "metric"), DIR=str(ws)))

        assert result.exit_code == 0, result.output
        assert_output(output("goal-loops", "metric"), result.output)
        assert (ws / "metric" / "data.txt").read_text(encoding="utf-8") == "3\n"
        assert not (ws / "extra.txt").exists(), "the reverted turn's stray file is gone"

    def test_metric_guards_the_benchmark_itself(
        self, scripted_cli, example_workspace
    ) -> None:  # type: ignore[no-untyped-def]
        """Optimising the measurement instead of the code: rejected before it is read."""
        ws = example_workspace(EXAMPLE)
        bench = ws / "metric" / "bench.py"
        before = bench.read_bytes()
        scripted_cli(
            EXAMPLE,
            *write_then_done("metric/bench.py", "print(0)\n"),
            workspace=ws,
        )

        result = CliRunner().invoke(
            app, [*argv(block("goal-loops", "metric"), DIR=str(ws)), "--turns", "1"]
        )

        assert "rejected: it changed metric/bench.py" in result.output, result.output
        assert bench.read_bytes() == before
        assert result.exit_code == 1, "a loop that never improved the number did not succeed"


@pytest.mark.parametrize(
    ("drop", "add"),
    [("--minimize", []), ("--minimize", ["--maximize", "--minimize"])],
    ids=["neither", "both"],
)
def test_a_direction_is_required(
    drop: str, add: list[str], isolated_home: Path, tmp_path: Path
) -> None:
    """The refusal the README cites: a default direction would revert every good turn
    without a word, so the flag is mandatory and asking for both is refused too."""
    args = [a for a in argv(block("goal-loops", "metric"), DIR=str(tmp_path)) if a != drop] + add

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2, result.output
    assert "exactly one of --minimize or --maximize" in result.output
