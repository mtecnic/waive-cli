"""Lifecycle hooks: seven events, JSON on stdin, exit 2 blocks, stdout JSON adds context.

Run through the real loop with real bash hooks that write what they were given to
files in the workspace, so every assertion is about what a hook actually received
and what the loop did about its answer.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from ramp.session import events as ev
from ramp.session.message import Role
from ramp.tool.hooks import Hook, HookEvent, HookRunner, load_hooks
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn


def _hooks(workspace: Path, *hooks: Hook) -> HookRunner:
    return HookRunner(list(hooks), workspace)


def _payloads(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


#: A hook that records its stdin payload, one JSON line per firing.
RECORD = "cat >> {log}; echo >> {log}"


class TestPayloads:
    async def test_every_event_receives_its_payload_on_stdin(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        log = workspace / "hooks.jsonl"
        record = RECORD.format(log=log)
        runner = _hooks(
            workspace,
            *(Hook(event=event, command=record) for event in HookEvent if event is not HookEvent.PRE_COMPACT),
        )
        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "hooks.jsonl"})), text_turn("done")
        )
        loop = build(provider)
        loop.tool_context.hooks = runner

        events = await run_turn(store, loop, "hello hooks")

        seen = _payloads(log)
        assert [p["event"] for p in seen] == [
            "session_start", "user_prompt", "pre_tool", "post_tool", "turn_complete"
        ]
        assert all(p["session_id"] == "s1" and p["cwd"] == str(workspace) for p in seen)
        assert seen[1]["prompt"] == "hello hooks"
        assert seen[2]["tool_name"] == "read_file" and seen[2]["arguments"] == {"path": "hooks.jsonl"}
        assert "session_start" in seen[3]["result"]
        assert seen[4]["text"] == "done" and seen[4]["iterations"] == 2
        fired = [e for e in events if isinstance(e, ev.HookFiredEvent)]
        assert [f.event for f in fired] == ["session_start", "user_prompt", "turn_complete"]

    async def test_session_start_fires_once_per_session_and_the_environment_names_the_event(
        self, harness
    ) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        log = workspace / "env.txt"
        runner = _hooks(
            workspace,
            Hook(event=HookEvent.SESSION_START, command=f'echo "$RAMP_HOOK_EVENT $RAMP_SESSION_ID" >> {log}'),
        )
        loop = build(ScriptedProvider(text_turn("one"), text_turn("two")))
        loop.tool_context.hooks = runner
        await run_turn(store, loop, "first")
        await run_turn(store, loop, "second", session_id="s1-again")
        assert log.read_text().splitlines() == ["session_start s1"]


class TestUserPrompt:
    async def test_context_from_the_hook_reaches_the_model_and_the_transcript(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        runner = _hooks(
            workspace,
            Hook(event=HookEvent.USER_PROMPT, command='echo \'{"context": "today is a holiday"}\''),
        )
        provider = ScriptedProvider(text_turn("ok"))
        loop = build(provider)
        loop.tool_context.hooks = runner

        await run_turn(store, loop, "plan my day")

        sent = provider.requests[0]["messages"][-1]["content"]
        assert sent.startswith("plan my day")
        assert "[user_prompt hook context]\ntoday is a holiday" in sent
        stored = await store.get_messages("s1")
        assert stored[0].role is Role.USER and "today is a holiday" in stored[0].content

    async def test_exit_2_refuses_the_turn_before_anything_is_stored(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        runner = _hooks(
            workspace,
            Hook(event=HookEvent.USER_PROMPT, command="echo 'not during the freeze' >&2; exit 2"),
        )
        provider = ScriptedProvider(text_turn("never"))
        loop = build(provider)
        loop.tool_context.hooks = runner

        events = await run_turn(store, loop, "deploy now")

        assert provider.turns == 0
        assert await store.get_messages("s1") == []
        done = events[-1]
        assert isinstance(done, ev.TurnComplete)
        assert done.iterations == 0
        assert "blocked by a user_prompt hook" in done.text and "not during the freeze" in done.text
        assert any(isinstance(e, ev.HookFiredEvent) and e.blocked for e in events)

    async def test_a_plain_failure_does_not_block_a_prompt(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        runner = _hooks(workspace, Hook(event=HookEvent.USER_PROMPT, command="exit 1"))
        provider = ScriptedProvider(text_turn("went ahead"))
        loop = build(provider)
        loop.tool_context.hooks = runner
        events = await run_turn(store, loop, "go")
        assert provider.turns == 1
        assert events[-1].text == "went ahead"


class TestTurnComplete:
    async def test_exit_2_sends_the_model_back_with_the_reason_until_it_accepts(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        # Blocks the first time it is asked, accepts the second: "tests fail" then pass.
        marker = workspace / "asked"
        runner = _hooks(
            workspace,
            Hook(
                event=HookEvent.TURN_COMPLETE,
                command=f"if [ ! -e {marker} ]; then touch {marker}; echo 'tests fail: fix them' >&2; exit 2; fi",
            ),
        )
        provider = ScriptedProvider(text_turn("first attempt"), text_turn("second attempt"))
        loop = build(provider)
        loop.tool_context.hooks = runner

        events = await run_turn(store, loop, "make the tests pass")

        assert provider.turns == 2
        follow_up = provider.requests[1]["messages"][-1]
        assert follow_up["role"] == "user"
        assert follow_up["content"].startswith("[turn_complete hook]")
        assert "tests fail: fix them" in follow_up["content"]
        done = events[-1]
        assert isinstance(done, ev.TurnComplete) and done.text == "second attempt"
        assert done.iterations == 2
        stored = await store.get_messages("s1")
        assert [m.role for m in stored] == [Role.USER, Role.ASSISTANT, Role.USER, Role.ASSISTANT]
        assert stored[2].synthetic

    async def test_the_iteration_limit_bounds_a_hook_that_never_accepts(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        runner = _hooks(workspace, Hook(event=HookEvent.TURN_COMPLETE, command="exit 2"))
        provider = ScriptedProvider(*(text_turn(f"try {i}") for i in range(10)))
        loop = build(provider, max_iterations=3, auto_extend=False)
        loop.tool_context.hooks = runner

        events = await run_turn(store, loop, "never good enough")

        done = events[-1]
        assert isinstance(done, ev.TurnComplete)
        assert done.hit_iteration_limit
        assert provider.turns == 3


class TestPreCompact:
    async def test_fires_with_the_trigger_before_compaction_runs(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.agent.compaction import CompactionEngine, CompactionTrigger
        from ramp.session.actor import SessionActor
        from ramp.session.budget import Budget

        store, build, workspace = harness
        log = workspace / "compact.jsonl"
        runner = _hooks(workspace, Hook(event=HookEvent.PRE_COMPACT, command=RECORD.format(log=log)))
        loop = build(ScriptedProvider(text_turn("x")))
        loop.tool_context.hooks = runner

        class Engine(CompactionEngine):
            def __init__(self) -> None:
                pass

            threshold = 0.5

            def should_compact(self, usage, history):  # type: ignore[no-untyped-def]
                return True

            async def compact(self, history, trigger):  # type: ignore[no-untyped-def]
                raise RuntimeError("stop here: the hook has fired")

        loop.compaction = Engine()  # type: ignore[assignment]
        session = await store.create_session(session_id="s1")
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()
        try:
            usage = Budget(window=100, reserve=0, overhead=0, measured=True, parts={"messages": 90})
            with contextlib.suppress(RuntimeError):
                await loop._maybe_compact(
                    actor, session.id, [], usage, trigger=CompactionTrigger.PRESSURE
                )
        finally:
            await actor.stop()
        [payload] = _payloads(log)
        assert payload["event"] == "pre_compact"
        assert payload["trigger"] == str(CompactionTrigger.PRESSURE)
        assert payload["used"] == 90


class TestContract:
    async def test_stdout_json_reason_is_the_block_reason_and_plain_output_is_shown(self, tmp_path: Path) -> None:
        runner = _hooks(
            tmp_path,
            Hook(event=HookEvent.PRE_TOOL, command='echo \'{"reason": "no writes on Fridays"}\'; exit 2'),
        )
        outcome = await runner.run(HookEvent.PRE_TOOL, "write_file", {"path": "a"}, session_id="s9")
        assert outcome.blocked and "no writes on Fridays" in outcome.reason

        runner = _hooks(tmp_path, Hook(event=HookEvent.POST_TOOL, command="echo formatted 3 files"))
        outcome = await runner.run(HookEvent.POST_TOOL, "patch", {"path": "a"}, "diff", session_id="s9")
        assert outcome.ok and "formatted 3 files" in outcome.output

    async def test_exit_2_on_an_informational_event_is_a_failure_not_a_block(self, tmp_path: Path) -> None:
        runner = _hooks(tmp_path, Hook(event=HookEvent.SESSION_END, command="exit 2"))
        outcome = await runner.run(HookEvent.SESSION_END, session_id="s9")
        assert outcome.ok and not outcome.blocked

    async def test_block_on_failure_still_blocks_any_non_zero_exit(self, tmp_path: Path) -> None:
        runner = _hooks(tmp_path, Hook(event=HookEvent.PRE_TOOL, command="exit 1", block_on_failure=True))
        assert (await runner.run(HookEvent.PRE_TOOL, "terminal", {}, session_id="s9")).blocked

    async def test_the_payload_on_stdin_is_the_event_and_the_substitutions_still_work(self, tmp_path: Path) -> None:
        log = tmp_path / "seen.json"
        runner = _hooks(
            tmp_path,
            Hook(event=HookEvent.PRE_TOOL, command=f"cat > {log}; echo {{tool}} {{path}}"),
        )
        outcome = await runner.run(HookEvent.PRE_TOOL, "patch", {"path": "x.py"}, session_id="s9")
        payload = json.loads(log.read_text())
        assert payload == {
            "event": "pre_tool",
            "cwd": str(tmp_path),
            "tool_name": "patch",
            "arguments": {"path": "x.py"},
            "result": "",
            "session_id": "s9",
            # Claude Code's names beside ramp's, so its hook scripts run unchanged.
            "hook_event_name": "PreToolUse",
            "tool_input": {"path": "x.py"},
            "claude_tool_name": "Edit",
        }
        assert "patch x.py" in outcome.output

    def test_every_event_loads_from_config(self) -> None:
        hooks = load_hooks([{"event": e.value, "command": "true"} for e in HookEvent])
        assert [h.event for h in hooks] == list(HookEvent)


class TestSessionEnd:
    async def test_runtime_shutdown_fires_session_end_for_each_session_it_started(
        self, tmp_path: Path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        from ramp.cli.runtime import Runtime

        log = tmp_path / "end.jsonl"
        workdir = tmp_path / "ws"
        workdir.mkdir(exist_ok=True)
        home = tmp_path / "ramp-home"
        home.mkdir(exist_ok=True)
        (home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n"
            f"hooks:\n  - event: session_end\n    command: \"{RECORD.format(log=log)}\"\n"
        )
        monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
        runtime = await Runtime.create(workdir, home=home, non_interactive=True)
        session, actor, _loop = await runtime.start_session()
        await actor.stop()
        await runtime.aclose()

        [payload] = _payloads(log)
        assert payload["event"] == "session_end" and payload["session_id"] == session.id
