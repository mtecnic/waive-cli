"""examples/telemetry-and-usage: one scripted turn, then both readers.

The sink is process-wide -- `telemetry.configure` at the composition root -- so this
module puts it back to nothing after every test rather than leaving a file handle
pointed at a deleted tmp directory for whatever the random order runs next.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp import telemetry
from ramp.cli.main import app
from tests.examples.corpus import argv, assert_output, block, output
from tests.scripted import text_turn


@pytest.fixture(autouse=True)
def no_leftover_sinks() -> Iterator[None]:
    yield
    telemetry.configure([])


def _run_one_turn(scripted_cli, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    """The README's first command, run inside the example's own workspace."""
    scripted_cli("telemetry-and-usage", text_turn("hello"), workspace=workspace)
    monkeypatch.chdir(workspace)
    result = CliRunner().invoke(app, argv(block("telemetry-and-usage", "run")))
    assert result.exit_code == 0, result.output
    assert_output(output("telemetry-and-usage", "run"), result.output)


def test_a_turn_is_written_to_the_jsonl_sink(
    scripted_cli, example_workspace, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`telemetry.sinks: [jsonl]` and nothing else: the records land in the ramp home,
    in the order the work happened, carrying names and numbers only."""
    ws = example_workspace("telemetry-and-usage")
    _run_one_turn(scripted_cli, ws, monkeypatch)

    written = isolated_home / "telemetry.jsonl"
    assert written.is_file(), "the sink writes under the ramp home by default"
    text = written.read_text(encoding="utf-8")
    assert_output(output("telemetry-and-usage", "telemetry"), text)

    records = [json.loads(line) for line in text.splitlines() if line.strip()]
    request = next(r for r in records if r["name"] == "provider.request")
    assert request["attrs"]["endpoint"] == "test"
    assert isinstance(request["duration_ms"], float)
    assert all("say hello" not in json.dumps(r) for r in records), (
        "a record carries names, counts and durations -- never the conversation"
    )
    # Every record from a turn is attributable. `provider.request` used to be the
    # exception -- the chain is built per request and was never told the session --
    # which made the one record carrying the endpoint, the model and the duration the
    # one record a consumer could not attribute.
    assert set(records[0]) >= {"ts", "session", "attrs"}
    carried = {
        r["name"]: r["session"]
        for r in records
        if r["name"] in ("usage", "turn", "provider.request")
    }
    assert set(carried) == {"usage", "turn", "provider.request"}
    assert all(isinstance(value, str) and value for value in carried.values())


def test_usage_reports_the_completion_the_run_made(
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`waive usage` reads ramp's own database, so it answers whether or not a sink is
    configured; the row is grouped `provider/model`."""
    ws = example_workspace("telemetry-and-usage")
    _run_one_turn(scripted_cli, ws, monkeypatch)

    monkeypatch.setenv("COLUMNS", "100")  # or rich truncates the key column to fit 80
    result = CliRunner().invoke(app, argv(block("telemetry-and-usage", "usage")))

    assert result.exit_code == 0, result.output
    assert_output(output("telemetry-and-usage", "usage"), result.output)
    assert "test/test" in result.output, "the row key is the provider and model that answered"


def test_by_session_keys_the_rows_on_the_run(
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`--by session` is the same eight columns under a different first one: the key is
    the run, which is what makes one expensive session findable."""
    ws = example_workspace("telemetry-and-usage")
    _run_one_turn(scripted_cli, ws, monkeypatch)

    monkeypatch.setenv("COLUMNS", "100")
    result = CliRunner().invoke(app, argv(block("telemetry-and-usage", "by-session")))

    assert result.exit_code == 0, result.output
    assert_output(output("telemetry-and-usage", "by-session"), result.output)
    assert "test/test" not in result.output, "the model is not the key under --by session"


def test_friction_reports_nothing_when_nothing_failed(
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """The complement to `waive usage`: what the harness cost rather than the provider.

    A scripted turn fails nothing, so the report has nothing to report -- and says that
    instead of printing an empty table, which is the difference between "nothing went
    wrong" and "the query returned no rows"."""
    ws = example_workspace("telemetry-and-usage")
    _run_one_turn(scripted_cli, ws, monkeypatch)

    monkeypatch.setenv("COLUMNS", "100")
    result = CliRunner().invoke(app, argv(block("telemetry-and-usage", "friction")))

    assert result.exit_code == 0, result.output
    assert_output(output("telemetry-and-usage", "friction"), result.output)
