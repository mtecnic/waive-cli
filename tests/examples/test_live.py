"""The examples' own command lines against a real endpoint.

Four of them, chosen because the hermetic versions script the one thing a live run
cannot: the model deciding what to do. `waive run` answering at all, `--json` producing
a well-formed stream, `--until` looping until a command passes, `--plan` writing a plan
and nothing else. Everything else in `tests/examples/` proves the harness around those
decisions and needs no network.

Run with `RAMP_TEST_ENDPOINT=http://<host>:<port> uv run pytest -m live`; skipped when
nothing answers there, so the default suite stays hermetic.

A README line is located by its *shape* rather than by its block id -- the first `run`
block whose command is `waive run --json ...`, and so on -- because these examples are
owned by other modules and an id is theirs to rename. An example that is not in the
tree yet is skipped rather than failed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import (
    EXAMPLES,
    PLACEHOLDER,
    Block,
    argv,
    block,
    blocks,
    materialise,
    ramp_segments,
    validate,
)

LIVE_URL = os.environ.get("RAMP_TEST_ENDPOINT", "http://127.0.0.1:8000")


def _models() -> list[str]:
    try:
        response = httpx.get(f"{LIVE_URL}/v1/models", timeout=3.0)
    except httpx.HTTPError:
        return []
    if response.status_code != 200:
        return []
    try:
        payload = response.json()
    except ValueError:  # a 200 is not a promise of JSON
        return []
    return [entry["id"] for entry in payload.get("data") or [] if entry.get("id")]


LIVE_MODELS = _models()

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE_MODELS, reason=f"no live endpoint at {LIVE_URL}"),
]


def _run_blocks(example: str) -> list[Block]:
    readme = EXAMPLES / example / "README.md"
    if not readme.is_file():
        return []
    return [b for b in blocks(readme) if validate(b) is None and b.roles == ["run"]]


def _find(example: str, wants: tuple[str, ...], without: tuple[str, ...] = ()) -> Block:
    """The first `waive run`-shaped block of an example, or a skip."""
    for candidate in _run_blocks(example):
        commands = ramp_segments(candidate.body)
        if not commands:
            continue
        tokens = commands[0]
        if all(w in tokens for w in wants) and not any(w in tokens for w in without):
            return candidate
    pytest.skip(f"examples/{example} has no `waive {' '.join(wants)}` run block yet")


def _argv(candidate: Block, workspace: Path) -> list[str]:
    """The block's line, with every `<NAME>` placeholder pointed at the workspace."""
    names = set(PLACEHOLDER.findall(candidate.body))
    return argv(candidate, **{name: str(workspace) for name in names})


@pytest.fixture
def live_example(tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """`make(example)` -> the example materialised, with the live endpoint as the only
    provider and the first model it serves as the default."""

    def make(example: str) -> Path:
        ws = tmp_path / f"{example}-live"
        ws.mkdir()
        if (EXAMPLES / example).is_dir():
            materialise(example, ws, isolated_home)
        path = isolated_home / "config.yaml"
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        data = dict(raw) if isinstance(raw, dict) else {}
        data["providers"] = [{"name": "live", "url": LIVE_URL}]
        data["model"] = {"default": f"live/{LIVE_MODELS[0]}", "roles": {}}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        monkeypatch.chdir(ws)
        return ws

    return make


def test_a_plain_run_answers(live_example) -> None:  # type: ignore[no-untyped-def]
    ws = live_example("first-run")
    candidate = _find("first-run", ("run",), without=("--json", "--plan", "--until"))

    result = CliRunner().invoke(app, _argv(candidate, ws))

    assert result.exit_code == 0, result.output
    assert result.output.strip(), "the model answered with nothing at all"


def test_the_json_stream_ends_with_a_successful_summary(live_example) -> None:  # type: ignore[no-untyped-def]
    ws = live_example("headless-and-json")
    candidate = _find("headless-and-json", ("run", "--json"))

    result = CliRunner().invoke(app, _argv(candidate, ws))

    assert result.exit_code == 0, result.output
    events = []
    for line in result.output.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    summaries = [e for e in events if e.get("type") == "summary"]
    assert summaries, result.output
    assert summaries[-1]["outcome"] == "ok", summaries[-1]


def test_until_loops_until_the_command_passes(live_example) -> None:  # type: ignore[no-untyped-def]
    ws = live_example("goal-loops")
    candidate = block("goal-loops", "until")

    result = CliRunner().invoke(app, _argv(candidate, ws))

    assert result.exit_code == 0, result.output
    assert "hello" in (ws / "greeting.txt").read_text(encoding="utf-8").lower()


def test_plan_mode_writes_a_plan_and_nothing_else(live_example) -> None:  # type: ignore[no-untyped-def]
    ws = live_example("plan-mode")
    candidate = _find("plan-mode", ("run", "--plan"), without=("--execute",))
    before = {p for p in ws.rglob("*") if p.is_file()}

    result = CliRunner().invoke(app, _argv(candidate, ws))

    assert result.exit_code == 0, result.output
    plan = ws / "PLAN.md"
    assert plan.is_file() and plan.read_text(encoding="utf-8").strip()
    assert {p for p in ws.rglob("*") if p.is_file()} - before == {plan}
