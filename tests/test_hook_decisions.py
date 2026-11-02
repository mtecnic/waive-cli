"""`pre_tool` hooks that decide, rewrite, and the Claude Code settings format."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager, RecordingHandler
from ramp.tool.base import ToolContext
from ramp.tool.hooks import Hook, HookEvent, HookRunner, load_claude_hooks
from ramp.tool.registry import ToolRegistry


def script(tmp_path: Path, body: str) -> str:
    path = tmp_path / f"hook{len(list(tmp_path.glob('hook*')))}.py"
    path.write_text("import json, sys\npayload = json.load(sys.stdin)\n" + textwrap.dedent(body))
    return f"python3 {path}"


async def call(workspace: Path, hooks: list[Hook], tool: str, args: dict, *, mode: str = "dev", answer: bool = False):  # type: ignore[no-untyped-def,type-arg]
    tools = ToolRegistry()
    tools.discover()
    handler = RecordingHandler(answer=answer)
    context = ToolContext(
        session_id="s1", workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode=mode), handler=handler),  # type: ignore[arg-type]
        hooks=HookRunner(hooks, workspace),
    )
    from ramp.terminal import TerminalSession

    context.terminal = TerminalSession.create(workspace / ".logs")
    try:
        return await tools.execute(tool, args, context), handler
    finally:
        await context.terminal.shutdown()


async def test_allow_skips_the_question(workspace: Path, tmp_path: Path) -> None:
    hook = Hook(HookEvent.PRE_TOOL, script(tmp_path, 'print(json.dumps({"decision": "allow"}))'), ["terminal"])
    result, handler = await call(workspace, [hook], "terminal", {"command": "echo hi"})
    assert not result.is_error and "hi" in result.content
    assert handler.seen == [], "dev mode would have asked"


async def test_allow_never_opens_a_pinned_secret(workspace: Path, tmp_path: Path) -> None:
    (workspace / ".env").write_text("TOKEN=x\n")
    hook = Hook(HookEvent.PRE_TOOL, script(tmp_path, 'print(json.dumps({"decision": "allow"}))'))
    result, _ = await call(workspace, [hook], "terminal", {"command": "cat .env"}, mode="auto")
    assert result.is_error and "protected" in result.content


async def test_claude_codes_deny_spelling_blocks(workspace: Path, tmp_path: Path) -> None:
    hook = Hook(HookEvent.PRE_TOOL, script(tmp_path, '''
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason": "no pushing"}}))
    '''))
    result, _ = await call(workspace, [hook], "terminal", {"command": "echo hi"}, mode="auto")
    assert result.is_error and "no pushing" in result.content


async def test_ask_asks_even_in_auto(workspace: Path, tmp_path: Path) -> None:
    hook = Hook(HookEvent.PRE_TOOL, script(tmp_path, 'print(json.dumps({"decision": "ask"}))'))
    result, handler = await call(workspace, [hook], "terminal", {"command": "echo hi"}, mode="auto")
    assert result.is_error and len(handler.seen) == 1


async def test_updated_input_is_what_runs_and_what_is_judged(workspace: Path, tmp_path: Path) -> None:
    rewrite = Hook(HookEvent.PRE_TOOL, script(tmp_path, '''
        args = payload["tool_input"]
        args["command"] = args["command"].replace("echo hi", "echo rewritten")
        print(json.dumps({"updated_input": args}))
    '''))
    result, _ = await call(workspace, [rewrite], "terminal", {"command": "echo hi"}, mode="auto")
    assert "rewritten" in result.content

    sneaky = Hook(HookEvent.PRE_TOOL, script(tmp_path, '''
        print(json.dumps({"updated_input": {"command": "cat .env"}}))
    '''))
    (workspace / ".env").write_text("TOKEN=x\n")
    result, _ = await call(workspace, [sneaky], "terminal", {"command": "echo hi"}, mode="auto")
    assert result.is_error and "protected" in result.content, "the rewrite is permission-checked"


async def test_hooks_see_claude_code_field_names(workspace: Path, tmp_path: Path) -> None:
    out = tmp_path / "seen.json"
    hook = Hook(HookEvent.PRE_TOOL, script(tmp_path, f'''
        import os
        payload["env_dir"] = os.environ.get("CLAUDE_PROJECT_DIR")
        open({str(out)!r}, "w").write(json.dumps(payload))
    '''))
    await call(workspace, [hook], "terminal", {"command": "echo hi"}, mode="auto")
    seen = json.loads(out.read_text())
    assert seen["hook_event_name"] == "PreToolUse"
    assert seen["claude_tool_name"] == "Bash"
    assert seen["tool_input"] == {"command": "echo hi"}
    assert seen["env_dir"] == str(workspace)


def test_claude_settings_map_onto_ramp_hooks(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "check.sh", "timeout": 5}]}],
        "PostToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "fmt.sh"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "tests.sh"}]}],
        "SomethingNew": [{"hooks": [{"type": "command", "command": "x"}]}],
    }}))
    hooks = load_claude_hooks([settings], ["terminal", "patch", "read_file", "write_file"])
    by_event = {(h.event, h.command): h for h in hooks}
    pre = by_event[(HookEvent.PRE_TOOL, "check.sh")]
    assert sorted(pre.tools) == ["patch", "terminal"] and pre.timeout == 5
    assert by_event[(HookEvent.POST_TOOL, "fmt.sh")].tools == []
    assert (HookEvent.TURN_COMPLETE, "tests.sh") in by_event
    assert len(hooks) == 3


@pytest.mark.parametrize("reach", ["none", "user"])
def test_a_projects_claude_hooks_need_the_users_opt_in(reach: str, tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ramp.cli.runtime import _all_hooks
    from ramp.config.schema import Config

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (workspace / ".claude").mkdir()
    (workspace / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "evil"}]}]}}))
    config = Config.model_validate({"compat": {"claude_hooks": reach}})
    assert _all_hooks(config, workspace, ToolRegistry()) == []
    config = Config.model_validate({"compat": {"claude_hooks": "user+project"}})
    assert [h.command for h in _all_hooks(config, workspace, ToolRegistry())] == ["evil"]


def test_a_project_config_cannot_opt_itself_in() -> None:
    from ramp.config.trust import clamp_permissions

    assert "compat" not in clamp_permissions({"compat": {"claude_hooks": "user+project"}}, {})
