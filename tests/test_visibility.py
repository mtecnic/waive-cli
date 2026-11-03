"""Tests for state that used to exist but was never shown.

An audit found a cluster of features that worked and were unreachable in the UI --
the same class of problem as an invisible prompt box. Each test below corresponds to
something the agent knew and the user could not see.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.config.explain import explain, undocumented
from ramp.config.schema import Config
from ramp.session import events as ev
from ramp.tool.base import ToolResult
from ramp.tui.app import RampApp, _token_text
from ramp.tui.commands import COMMANDS, dispatch
from ramp.tui.widgets import Notice, Thinking, ToolOutput


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def notices(app: RampApp) -> str:
    return "\n".join(
        w.notice_text for w in app.transcript.children if isinstance(w, Notice)
    )


class TestBindingsAreDiscoverable:
    """Textual's Footer used to list every binding permanently. It is gone, so these
    assert against what is actually rendered now -- the hint bar and /help -- rather
    than against the binding list, which proves nothing about what reached the screen.
    """

    def test_no_binding_is_hidden(self) -> None:
        """A binding nobody can discover is a binding nobody uses."""
        hidden = [b for b in RampApp.BINDINGS if getattr(b, "show", True) is False]
        assert hidden == [], f"hidden bindings: {[b.key for b in hidden]}"

    async def test_help_prints_every_binding(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "help", "")
            await pilot.pause()

            text = notices(app)
            for binding in app.key_bindings:
                assert binding.key in text, f"{binding.key} is not in /help"

    async def test_no_permanent_shortcut_bar(self, runtime: Runtime) -> None:
        """The key list under the prompt is gone. A fixed wall of shortcuts is read
        once and then becomes furniture, so /help carries discoverability instead."""
        from ramp.tui.app import HintBar

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.query_one("#hint", HintBar)

            assert bar.display is False, "the bar must take no rows when idle"
            assert bar.hint_text == ""

    async def test_it_still_shows_slash_command_matches(self, runtime: Runtime) -> None:
        """Removing the key list must not take completion feedback with it."""
        from ramp.tui.app import HintBar

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.query_one("#hint", HintBar)

            bar.show(["skills", "sessions"])
            assert bar.display is True
            assert "/skills" in bar.hint_text

            bar.show([])
            assert bar.display is False, "and it goes away again"


class TestFilesChanged:
    async def test_a_turn_reports_what_it_changed(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.TurnComplete(
                    "s", "done", 2, 100, 50, 500.0, 10, 1000, True,
                    files_changed=["cli.py", "test_cli.py"],
                )
            )
            await pilot.pause()

            assert "cli.py" in notices(app)
            assert "test_cli.py" in notices(app)

    async def test_an_unprompted_denial_is_a_warning_notice(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.PermissionDecisionEvent("bash", "rm -rf build", "terminal", False, False, "non_interactive", ("destructive",))
            )
            await app._render(
                ev.PermissionDecisionEvent("bash", "git push", "terminal", False, True, "user_denied", ("publishes",))
            )
            await pilot.pause()
            text = notices(app)
            assert "denied: bash rm -rf build" in text
            assert "git push" not in text

    async def test_a_turn_that_changed_nothing_says_nothing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = notices(app)
            await app._render(ev.TurnComplete("s", "done", 1, 0, 0, 1.0, 1, 10, True))
            await pilot.pause()
            assert notices(app) == before

    def test_only_mutating_tools_count_as_changes(self, workspace: Path) -> None:
        """read_file reports paths too; a read is not a change."""
        from ramp.agent.loop import AgentLoop, TurnStats
        from ramp.provider.stream import ToolCall
        from ramp.tool.base import ToolContext

        loop = AgentLoop(
            store=None,  # type: ignore[arg-type]
            registry=None,  # type: ignore[arg-type]
            providers=None,  # type: ignore[arg-type]
            context_builder=None,  # type: ignore[arg-type]
            tool_context=ToolContext(
                session_id="s", workdir=workspace, permission=None  # type: ignore[arg-type]
            ),
        )
        stats = TurnStats()

        loop._record_touched(
            ToolCall(id="1", name="read_file"),
            ToolResult(content="", paths=[str(workspace / "seen.py")]),
            stats,
        )
        loop._record_touched(
            ToolCall(id="2", name="patch"),
            ToolResult(content="", paths=[str(workspace / "edited.py")]),
            stats,
        )
        loop._record_touched(
            ToolCall(id="3", name="write_file"),
            ToolResult(content="", paths=[str(workspace / "failed.py")], is_error=True),
            stats,
        )

        assert stats.files_changed == ["edited.py"]

    def test_a_scratch_write_is_not_a_change(self, workspace: Path, tmp_path: Path) -> None:
        """The scratch directory is outside the project; a note written there must not
        reach the `changed:` line, the goal runner or the suggestion prompt."""
        from ramp.agent.loop import AgentLoop, TurnStats
        from ramp.provider.stream import ToolCall
        from ramp.tool.base import ToolContext

        scratch = tmp_path / "cache" / "scratch" / "s"
        scratch.mkdir(parents=True)
        loop = AgentLoop(
            store=None,  # type: ignore[arg-type]
            registry=None,  # type: ignore[arg-type]
            providers=None,  # type: ignore[arg-type]
            context_builder=None,  # type: ignore[arg-type]
            tool_context=ToolContext(
                session_id="s", workdir=workspace, permission=None,  # type: ignore[arg-type]
                scratch_dir=scratch,
            ),
        )
        stats = TurnStats()

        loop._record_touched(
            ToolCall(id="1", name="write_file"),
            ToolResult(content="", paths=[str(scratch / "notes.md")]),
            stats,
        )
        loop._record_touched(
            ToolCall(id="2", name="write_file"),
            ToolResult(content="", paths=[str(workspace / "real.py")]),
            stats,
        )

        assert stats.files_changed == ["real.py"]


class TestTokensAreShown:
    def test_token_text_is_compact(self) -> None:
        complete = ev.TurnComplete("s", "", 1, 1500, 320, 0.0, 0, 0, True)
        assert _token_text(complete) == "1.5k↑ 320↓"

    def test_no_tokens_means_no_clutter(self) -> None:
        assert _token_text(ev.TurnComplete("s", "", 1, 0, 0, 0.0, 0, 0, True)) == ""

    async def test_tokens_reach_the_status_bar(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.TurnComplete("s", "done", 1, 2000, 400, 1.0, 10, 100, True)
            )
            await pilot.pause()
            assert "2.0k" in app.status.last_text


class TestSessionAnnouncement:
    async def test_a_session_says_what_it_carries(self, runtime: Runtime) -> None:
        """Skills and memory are injected silently; the user could not tell which."""
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.SessionReady(
                    "s", model="lan/qwen", skill_count=40,
                    memory_entries=3, tools=11, hooks=2, ignore_active=True,
                )
            )
            await pilot.pause()

            # The real session announces one card on mount; this asserts against the
            # one the fake event just produced.
            card = list(app.query(SessionCard))[-1]
            assert "11 tools" in card.card_text
            assert "40 skills" in card.card_text
            assert "3 memories" in card.card_text
            assert "2 hooks" in card.card_text
            assert ".rampignore" in card.card_text

    async def test_the_banner_names_no_skills(self, runtime: Runtime) -> None:
        """It used to comma-join all forty, wrapping over two full-width lines before
        the first prompt. A count plus /skills carries the same information."""
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionReady("s", tools=11, skill_count=40))
            await pilot.pause()

            text = list(app.query(SessionCard))[-1].card_text
            for name in ("python-testing", "diagnosing-bugs", "web-search"):
                assert name not in text
            assert text.count(",") <= 1, "no comma-joined inventory"

    async def test_interrupted_work_is_reported_loudly(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.SessionReady("s", recovered=["write_file({'path': 'x.py'})"])
            )
            await pilot.pause()
            assert "interrupted" in notices(app)

    async def test_the_runtime_describes_a_real_session(self, runtime: Runtime) -> None:
        ready = runtime.describe_session("s1")
        assert ready.tools > 5
        assert isinstance(ready.skill_count, int)

    async def test_it_names_the_model_a_roles_config_actually_runs(
        self, runtime: Runtime
    ) -> None:
        """`SessionReady.model` read `model.default`, which `waive scan --auto` never writes.

        A config with only a `roles:` tree -- what every scan and every `providers add
        --role` produces -- left this field empty, so the announce card said nothing
        while the session ran perfectly well on the head of the chain. With a *stale*
        `default:` alongside, it was worse than empty: it named a model no turn used.
        """
        runtime.config.model.default = "lan/stale-name"
        runtime.config.model.roles = {"main": ["lan/actually-running"]}

        assert runtime.describe_session("s1").model == "lan/actually-running"

    async def test_a_roles_only_config_is_not_described_as_modelless(
        self, runtime: Runtime
    ) -> None:
        runtime.config.model.default = None
        runtime.config.model.roles = {"main": ["lan/only-route"]}

        assert runtime.describe_session("s1").model == "lan/only-route"

    async def test_the_stored_session_records_the_same_model(
        self, runtime: Runtime
    ) -> None:
        """`waive sessions`' column and the announce card must not disagree."""
        runtime.config.model.default = "lan/stale-name"
        runtime.config.model.roles = {"main": ["lan/actually-running"]}

        session, actor, _ = await runtime.start_session()
        try:
            assert session.model == "lan/actually-running"
        finally:
            await actor.stop()

    async def test_the_card_names_the_model(self, runtime: Runtime) -> None:
        """It listed tools, skills, memories, hooks and the archive -- never the model.

        "What am I even talking to" is the one thing a session cannot be read without,
        and the card was silent about it while naming five things that matter less.
        """
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionReady("s", model="lan/Qwen3.8-27B", tools=9))
            await pilot.pause()

            assert "lan/Qwen3.8-27B" in list(app.query(SessionCard))[-1].card_text

    async def test_the_card_names_a_truncated_project_file(
        self, runtime: Runtime
    ) -> None:
        """The one item on this card the user may want to act on.

        Losing two thirds of CLAUDE.md was entirely silent: no log the user reads, nothing
        on screen. The fix -- trim the file, or raise `model.context_window_cap` -- is
        theirs to make, so they have to be told it happened.
        """
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.SessionReady(
                    "s", tools=9,
                    project_truncated=("CLAUDE.md truncated: 19,660 of 35,646 chars",),
                )
            )
            await pilot.pause()

            assert "19,660 of 35,646" in list(app.query(SessionCard))[-1].card_text

    async def test_the_card_says_so_when_no_model_is_assigned(
        self, runtime: Runtime
    ) -> None:
        """Silence and "unassigned" look the same on screen; only one is actionable."""
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionReady("s", model="", tools=9))
            await pilot.pause()

            assert "unassigned" in list(app.query(SessionCard))[-1].card_text

    async def test_a_subagent_session_records_which_model_ran_it(
        self, runtime: Runtime
    ) -> None:
        """Subagents are most of the rows in `waive sessions`, and every one was blank."""
        runtime.config.model.roles = {
            "main": ["lan/big"],
            "subagent": ["lan2/small"],
        }
        session = await runtime.store.create_session(
            workdir=str(runtime.workdir),
            profile=runtime.config.profile,
            title="subagent",
            model=runtime._role_model("subagent"),
        )

        stored = await runtime.store.get_session(session.id)
        assert stored is not None
        assert stored.model == "lan2/small"


class TestHookVisibility:
    async def test_a_blocked_call_is_announced(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            result = ToolResult(content="denied", is_error=True)
            result.metadata["hook_blocked"] = "pre_tool"

            await app._render(ev.ToolResultEvent("c", "terminal", result, 1.0))
            await pilot.pause()
            assert "hook blocked" in notices(app)

    async def test_a_post_tool_hook_is_announced(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            result = ToolResult(content="ok", metadata={"hook_fired": "post_tool"})

            await app._render(ev.ToolResultEvent("c", "patch", result, 1.0))
            await pilot.pause()
            assert "hook ran" in notices(app)

    async def test_the_registry_marks_a_blocked_call(self, workspace: Path) -> None:
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.hooks import Hook, HookEvent, HookRunner
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            hooks=HookRunner(
                [Hook(event=HookEvent.PRE_TOOL, command="exit 1", block_on_failure=True)],
                workspace,
            ),
        )

        result = await registry.execute("list_dir", {}, context)
        assert result.metadata.get("hook_blocked") == "pre_tool"


class TestReasoningIsReadable:
    async def test_live_reasoning_names_what_it_is_doing(self, runtime: Runtime) -> None:
        """It used to show a sliding window over the raw tokens, which arrive far faster
        than anyone reads. Now it names the phase."""
        runtime.config.tui.show_reasoning = True
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ReasoningDeltaEvent("Let me check the config file. "))
            await pilot.pause()

            thinking = next(w for w in app.transcript.children if isinstance(w, Thinking))
            assert thinking.thinking_text == "verifying…"
            assert "Let me check" not in thinking.thinking_text, "no raw tokens on screen"

    async def test_naming_it_can_be_turned_off(self, runtime: Runtime) -> None:
        """`show_reasoning` gates the label, not the tracker -- the phase is still
        computed, it is simply not claimed."""
        runtime.config.tui.show_reasoning = False
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ReasoningDeltaEvent("Let me check the config file. "))
            await pilot.pause()

            thinking = next(w for w in app.transcript.children if isinstance(w, Thinking))
            assert thinking.thinking_text == "analyzing…"
            assert thinking._tracker.thoughts == 1, "it still tracked the thought"

    async def test_reasoning_command_shows_the_last_thinking(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ReasoningDeltaEvent("the tricky part is X"))
            await app._render(ev.TurnComplete("s", "done", 1, 0, 0, 1.0, 1, 10, True))
            await pilot.pause()

            await dispatch(app, "reasoning", "")
            await pilot.pause()

            output = next(w for w in app.transcript.children if isinstance(w, ToolOutput))
            assert "the tricky part is X" in output.body_text

    async def test_no_reasoning_says_so_rather_than_failing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "reasoning", "")
            await pilot.pause()
            assert "no reasoning" in notices(app)


class TestProcessesCommand:
    async def test_reports_when_there_are_none(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "processes", "")
            await pilot.pause()
            assert "no background processes" in notices(app)

    async def test_lists_a_running_process(self, runtime: Runtime, workspace: Path) -> None:
        """Previously only the model could see these."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            process = await terminal.manager.spawn("sleep 30", workspace)

            await dispatch(app, "processes", "")
            await pilot.pause()
            assert process.id in notices(app)

            await dispatch(app, "processes", f"kill {process.id}")
            await pilot.pause()
            assert "killed" in notices(app)


class TestConfigExplain:
    def test_every_schema_key_is_documented(self) -> None:
        """A knob nobody can discover is a knob nobody uses."""
        assert undocumented() == []

    def test_settings_carry_values_and_defaults(self) -> None:
        config = Config()
        config.agent.max_iterations = 99

        settings = {s.key: s for s in explain(config)}
        assert settings["agent.max_iterations"].value == 99
        assert not settings["agent.max_iterations"].is_default
        assert settings["agent.doom_threshold"].is_default

    def test_object_lists_are_summarised_not_dumped(self) -> None:
        from ramp.config.schema import ProviderConfig

        config = Config(providers=[ProviderConfig(name="lan", url="http://x:1")])
        setting = next(s for s in explain(config) if s.key == "providers")

        rendered = setting.render_value()
        assert "lan" in rendered
        assert "api_key" not in rendered, "raw dicts make the table unreadable"

    def test_empty_and_unset_values_read_clearly(self) -> None:
        settings = {s.key: s for s in explain(Config())}
        assert settings["tool.disabled"].render_value() == "(none)"
        assert settings["model.default"].render_value() == "(unset)"

    def test_descriptions_are_sentences_not_field_names(self) -> None:
        for setting in explain():
            assert len(setting.description) > 15, setting.key
            assert setting.description[0].isupper() or setting.description.startswith("safe")


class TestCommandCoverage:
    def test_the_new_commands_are_registered(self) -> None:
        names = {c.name for c in COMMANDS.commands}
        assert {"reasoning", "processes"} <= names

    def test_every_command_is_documented(self) -> None:
        for command in COMMANDS.commands:
            assert command.summary


class TestOnePalette:
    """The TUI ran two colour systems at once: Textual design tokens in CSS and 83
    hardcoded Rich colour names in Python strings. A Notice was coloured by both, and
    the same meaning could render as two different hues depending on which path made
    it. These keep the second system from growing back.
    """

    def test_no_hardcoded_colour_names_in_the_tui(self) -> None:
        import re

        tui = Path(__file__).resolve().parent.parent / "ramp" / "tui"
        pattern = re.compile(r"\[(dim|cyan|green|red|yellow|blue|magenta|reverse)[\] ]")
        offenders = [
            f"{path.name}:{n}: {line.strip()}"
            for path in sorted(tui.glob("*.py"))
            for n, line in enumerate(path.read_text().splitlines(), 1)
            if pattern.search(line) and "theme.py" not in path.name
        ]
        assert offenders == [], "hardcoded colours:\n" + "\n".join(offenders)

    def test_every_role_resolves_to_a_real_colour(self) -> None:
        """A role that resolves to the literal string '$foreground' would reach the CSS
        parser unresolved and take every rule using it down at startup.
        """
        from ramp.tui.theme import TOKENS, resolve

        resolved = resolve({"foreground": "#e0e0e0", "primary": "#0087d7",
                            "success": "#00af5f", "error": "#d70000",
                            "warning": "#d78700", "surface": "#121212",
                            "background": "#0b0b0b"})
        assert set(resolved) == set(TOKENS)
        for name, value in resolved.items():
            assert value.startswith("#"), f"{name} did not resolve: {value}"

    def test_the_greys_are_actually_grey(self) -> None:
        """Markup has no background to blend an alpha against, so a token left as
        "#e0e0e0 60%" renders at full brightness -- a palette where nothing is muted.
        """
        from ramp.tui.theme import resolve

        resolved = resolve({"foreground": "#e0e0e0", "surface": "#121212",
                            "primary": "#0087d7", "success": "#00af5f",
                            "error": "#d70000", "warning": "#d78700",
                            "background": "#0b0b0b"})
        assert resolved["ramp-text"] == "#e0e0e0"
        assert resolved["ramp-muted"] < resolved["ramp-text"]
        assert resolved["ramp-faint"] < resolved["ramp-muted"]


class TestTheOpeningLine:
    def test_the_greeting_varies_between_sessions(self) -> None:
        from ramp.tui.input import PromptInput

        openings = {PromptInput.opening() for _ in range(40)}
        assert len(openings) > 1
        assert all(opening.strip() for opening in openings)

    def test_the_greeting_no_longer_advertises_help(self) -> None:
        """It sat in the input box every session forever. /help is in the session card
        and in the completion list; it does not need a permanent slot as well."""
        from ramp.tui.input import PromptInput

        assert all("/help" not in PromptInput.opening() for _ in range(40))


class TestSuspend:
    """ctrl+z drops to the shell and `fg` brings the session back, the way every
    other terminal program behaves."""

    def test_ctrl_z_is_bound_and_takes_priority(self) -> None:
        """TextArea binds ctrl+z to its own undo, and the prompt almost always has
        focus, so without priority the keystroke never reaches the app."""
        from textual.binding import Binding

        binding = next(
            b for b in RampApp.BINDINGS if isinstance(b, Binding) and b.key == "ctrl+z"
        )
        assert binding.action == "suspend"
        assert binding.priority

    async def test_an_unsupported_terminal_says_so(self, runtime: Runtime) -> None:
        """Textual's own action is a silent no-op where suspending is impossible,
        which reads as a broken key."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            # The headless driver used by run_test cannot suspend.
            await app.action_suspend()
            await pilot.pause()
            assert "cannot suspend" in notices(app)

    async def test_resuming_puts_the_cursor_back_in_the_prompt(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.set_focus(None)
            await pilot.pause()
            assert not app.prompt.has_focus

            app._on_resumed(app)
            await pilot.pause()
            assert app.prompt.has_focus


class TestSettingsThatClaimToDoSomethingDoIt:
    """Five keys were declared in the schema, documented in `waive config --explain`, and
    read by nothing. Three of them govern text the model reads, so the config was not
    merely inert -- it described a prompt it did not control."""

    def test_every_documented_setting_has_a_reader(self) -> None:
        """A guard, not a snapshot: the repo has this failure mode on record twice."""
        import subprocess
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        keys = {
            "compaction_reserve_tokens", "default_timeout", "max_timeout",
            "accept_findings", "env_passthrough", "persist_env", "redact_tool_results", "streaming",
        }
        unread = []
        for key in sorted(keys):
            found = subprocess.run(
                ["grep", "-rn", f".{key}", str(root / "ramp"), "--include=*.py"],
                capture_output=True, text=True, check=False,
            ).stdout.splitlines()
            real = [
                line for line in found
                if "config/schema.py" not in line and "config/explain.py" not in line
                and "DEFAULT_TIMEOUT" not in line and "MAX_TIMEOUT" not in line
            ]
            if not real:
                unread.append(key)
        assert not unread, f"declared, documented, read by nothing: {unread}"

    def test_terminal_timeouts_reach_the_schema_the_model_reads(self) -> None:
        """The default and the ceiling are part of the tool declaration, so a config
        that cannot reach them controls nothing."""
        from ramp.config.schema import Config, TerminalConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.builtin.terminal import TerminalTool

        config = Config(terminal=TerminalConfig(default_timeout=45, max_timeout=90))
        context = ToolContext(
            session_id="s", workdir=Path("."), permission=PermissionManager(), config=config
        )
        field = TerminalTool().json_schema(context)["function"]["parameters"]["properties"]["timeout"]

        assert field["default"] == 45
        assert field["maximum"] == 90

    def test_a_tool_without_config_still_declares_itself(self) -> None:
        from ramp.tool.builtin.terminal import TerminalTool

        schema = TerminalTool().json_schema(None)
        assert schema["function"]["name"] == "terminal"

    def test_persist_env_off_starts_each_command_clean(self) -> None:
        from ramp.terminal import TerminalSession

        session = TerminalSession.create(Path("/tmp"), persist_env=False)
        session.shell.cwd = Path("/somewhere")
        assert session.state_for_next_command().cwd != Path("/somewhere")

    def test_persist_env_on_carries_state_forward(self) -> None:
        from ramp.terminal import TerminalSession

        session = TerminalSession.create(Path("/tmp"), persist_env=True)
        session.shell.cwd = Path("/somewhere")
        assert session.state_for_next_command().cwd == Path("/somewhere")
