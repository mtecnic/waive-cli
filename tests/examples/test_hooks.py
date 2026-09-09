"""Every hook script an example ships, run with a hand-made payload.

`CASES` is the table: one entry per shipped script, each a list of `HookCase`s naming
the event, the tool call, the payload fields, and whether the hook must block. The
completeness guard fails the moment a script ships without a case, because a hook
nobody has run is a hook the README merely hopes works.

A case runs through the real `HookRunner`, built from the hooks the example's own
config wires for that script -- `home/config.yaml` and `workspace/.ramp.yaml` both --
so the command line in the config is what runs, in a materialised copy of the
example's workspace. The end-to-end test drives one hook through the loop.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from ramp.session import events as ev
from ramp.tool.hooks import HookEvent, HookOutcome, HookRunner, load_hooks
from tests.examples.corpus import EXAMPLES, materialise
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

HOOK_SCRIPTS: list[Path] = sorted(EXAMPLES.glob("*/workspace/.ramp/hooks/*.sh"))
#: Names a case may set in the process environment and have reach the hook.
PASSTHROUGH: tuple[str, ...] = ("TEST_CMD", "NOTIFY_LOG", "GUARD_PATHS")


@dataclass(frozen=True, slots=True)
class HookCase:
    event: HookEvent
    tool: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    #: The event's own payload keys beside the tool fields: `prompt`, `text`, ...
    fields: dict[str, Any] = field(default_factory=dict)
    blocked: bool = False
    #: Environment for the hook; a value may carry `{workspace}`.
    env: dict[str, str] = field(default_factory=dict)
    #: Prepare the workspace before the hook runs.
    setup: Callable[[Path], None] | None = None
    #: Assert the side effect afterwards.
    check: Callable[[Path, HookOutcome], None] | None = None

    @property
    def id(self) -> str:
        return f"{self.event.value}:{self.tool or '-'}:{'blocks' if self.blocked else 'allows'}"


CASES: dict[str, list[HookCase]] = {
    "template-hook.sh": [
        HookCase(HookEvent.PRE_TOOL, "write_file", {"path": "secret/key.txt", "content": "x"}, blocked=True),
        HookCase(HookEvent.PRE_TOOL, "write_file", {"path": "src/x.py", "content": "x"}),
        HookCase(HookEvent.PRE_TOOL, "patch", {"path": "docs/secret/notes.md"}),
    ],
}


def example_of(script: Path) -> str:
    """`examples/<ex>/workspace/.ramp/hooks/<script>` -> `<ex>`."""
    return script.parents[3].name


def _raw_hooks(example: str) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = []
    for path in (
        EXAMPLES / example / "home" / "config.yaml",
        EXAMPLES / example / "workspace" / ".ramp.yaml",
    ):
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            raw.extend(loaded.get("hooks") or [])
    return raw


def runner_for(script: Path, workspace: Path) -> HookRunner:
    """The example's hooks that run ``script``, in ``workspace``."""
    hooks = [h for h in load_hooks(_raw_hooks(example_of(script))) if script.name in h.command]
    assert hooks, f"{script.relative_to(EXAMPLES)} is shipped but no config in its example wires it"
    return HookRunner(hooks, workspace, env_passthrough=PASSTHROUGH)


def test_every_shipped_hook_has_a_case() -> None:
    assert set(CASES) == {p.name for p in HOOK_SCRIPTS}, (
        f"shipped: {sorted(p.name for p in HOOK_SCRIPTS)}; with cases: {sorted(CASES)}"
    )


def test_every_shipped_hook_is_executable_posix_sh() -> None:
    for script in HOOK_SCRIPTS:
        first = script.read_text(encoding="utf-8").splitlines()[0]
        assert first == "#!/bin/sh", f"{script.relative_to(EXAMPLES)}: hooks are POSIX sh"


TABLE = [
    pytest.param(script, case, id=f"{script.name}:{case.id}")
    for script in HOOK_SCRIPTS
    for case in CASES.get(script.name, [])
]


@pytest.mark.parametrize(("script", "case"), TABLE)
async def test_hook_case(
    script: Path, case: HookCase, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    materialise(example_of(script), workspace, isolated_home)
    for name, value in case.env.items():
        monkeypatch.setenv(name, value.format(workspace=workspace))
    if case.setup is not None:
        case.setup(workspace)
    runner = runner_for(script, workspace)

    outcome = await runner.run(case.event, case.tool, case.arguments, session_id="s9", **case.fields)

    assert outcome.blocked is case.blocked, f"{script.name}: {outcome!r}"
    if case.blocked:
        assert script.name in outcome.reason
    if case.check is not None:
        case.check(workspace, outcome)


async def test_the_template_hook_refuses_a_write_through_the_loop(harness, isolated_home: Path) -> None:  # type: ignore[no-untyped-def]
    """End to end: the model asks to write under secret/, the hook says no, the tool
    result the model reads names the hook, and the file never appears."""
    store, build, workspace = harness
    materialise("_template", workspace, isolated_home)
    script = EXAMPLES / "_template" / "workspace" / ".ramp" / "hooks" / "template-hook.sh"
    provider = ScriptedProvider(
        tool_turn(("c1", "write_file", {"path": "secret/key.txt", "content": "x"})),
        text_turn("done"),
    )
    loop = build(provider)
    loop.tool_context.hooks = runner_for(script, workspace)

    events = await run_turn(store, loop, "write the key")

    [result] = [e for e in events if isinstance(e, ev.ToolResultEvent)]
    assert result.result.is_error
    assert result.result.metadata.get("hook_blocked") == "pre_tool"
    assert "template-hook.sh" in result.result.content
    assert "off limits" in result.result.content
    assert not (workspace / "secret" / "key.txt").exists()
    assert provider.turns == 2, "the model was sent the refusal and answered"
