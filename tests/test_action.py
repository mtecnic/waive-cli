"""The GitHub Action (`action.yml` + `scripts/action_run.py`) and `waive fix-ci`."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ramp.testing.scripted import ScriptedProvider, install, scripted_config, text_turn, tool_turn

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("action_run", ROOT / "scripts" / "action_run.py")
assert spec is not None and spec.loader is not None
action_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action_run)


def test_every_input_the_steps_use_is_declared() -> None:
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    used = set(re.findall(r"inputs\.([a-z-]+)", (ROOT / "action.yml").read_text()))
    assert used <= set(action["inputs"]), used - set(action["inputs"])
    pinned = [s["uses"] for s in action["runs"]["steps"] if "uses" in s]
    assert all(re.search(r"@[0-9a-f]{40}", u) for u in pinned), "third-party actions are pinned by sha"


@pytest.mark.parametrize(
    ("env", "argv", "stdin"),
    [
        ({"COMMAND": "run", "PROMPT": "do it", "MODE": "auto", "UNTIL": "pytest"},
         ["waive", "run", "--json", "--mode", "auto", "--until", "pytest"], "do it"),
        ({"COMMAND": "review", "BASE": "origin/main", "POST": "true", "FAIL_ON": "high", "MODEL": "box/m"},
         ["waive", "review", "--json", "--fail-on", "high", "-m", "box/m", "--base", "origin/main", "--post"], None),
        ({"COMMAND": "fix-ci", "LOG_FILE": "t.log"},
         ["waive", "fix-ci", "--json", "--log", "t.log", "--mode", "auto"], None),
    ],
)
def test_inputs_become_a_ramp_command(env: dict[str, str], argv: list[str], stdin: str | None) -> None:
    assert action_run.command_line(env) == (argv, stdin)


def test_a_run_without_a_prompt_stops() -> None:
    with pytest.raises(SystemExit, match="prompt"):
        action_run.command_line({"COMMAND": "run"})


def test_outputs_come_from_the_summary_line(tmp_path: Path) -> None:
    stdout = "\n".join([
        json.dumps({"type": "session"}),
        json.dumps({"type": "summary", "outcome": "ok", "text": "done\nall of it", "files_changed": ["a.py", "b.py"]}),
    ])
    values = action_run.outputs("run", stdout)
    assert values == {"outcome": "ok", "text": "done\nall of it", "files-changed": "a.py\nb.py"}
    out = tmp_path / "GITHUB_OUTPUT"
    action_run.write_outputs(values, str(out))
    assert "done\nall of it" in out.read_text(), "multi-line values use the heredoc form"


def test_fix_ci_hands_the_log_to_the_model(workspace: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from ramp.cli import main as cli
    from ramp.cli.runtime import Runtime

    (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    log = tmp_path / "ci.log"
    log.write_text("FAILED test_calc.py::test_add - assert -1 == 3\n")
    (isolated_home / "config.yaml").write_text(scripted_config())
    provider = ScriptedProvider(
        tool_turn(("c1", "write_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"})),
        text_turn("fixed the sign"),
    )
    original = Runtime.create

    async def create(*args, **kwargs):  # type: ignore[no-untyped-def]
        runtime = await original(*args, **kwargs)
        install(runtime, provider)
        return runtime

    monkeypatch.setattr(Runtime, "create", create)
    result = CliRunner().invoke(cli.app, ["fix-ci", "--log", str(log), "-C", str(workspace), "--json"])
    assert result.exit_code == 0, result.output
    first_prompt = provider.requests[0]["messages"][-1]["content"]
    assert "assert -1 == 3" in str(first_prompt)
    assert "return a + b" in (workspace / "calc.py").read_text()
