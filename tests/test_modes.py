"""Mode-dial tests.

Permission mode and plan mode are two switches internally but one question to a user:
how much may ramp do without asking? These pin that the dial and the switches never
disagree, and that the cycle cannot silently leave you in the most permissive mode.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.permission.manager import PermissionRequest
from ramp.tui import modes
from ramp.tui.app import RampApp
from ramp.tui.commands import COMMANDS, dispatch
from ramp.tui.modes import SPECS, Mode
from ramp.tui.widgets import Notice


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def notices(app: RampApp) -> str:
    return "\n".join(
        w.notice_text for w in app.transcript.children if isinstance(w, Notice)
    )


class TestTheDial:
    def test_modes_run_least_to_most_autonomous(self) -> None:
        """shift+tab should read as 'give it more rope'."""
        assert [s.mode for s in SPECS] == [
            Mode.PLAN, Mode.MANUAL, Mode.NORMAL, Mode.AUTO
        ]

    def test_cycling_wraps_from_auto_back_to_the_safest(self) -> None:
        """The wrap must never leave you one keystroke past fully autonomous."""
        assert modes.cycle(Mode.AUTO) is Mode.PLAN

    def test_cycling_forward_through_every_mode(self) -> None:
        seen = [Mode.PLAN]
        for _ in range(3):
            seen.append(modes.cycle(seen[-1]))
        assert seen == [Mode.PLAN, Mode.MANUAL, Mode.NORMAL, Mode.AUTO]

    def test_cycling_backward(self) -> None:
        assert modes.cycle(Mode.PLAN, step=-1) is Mode.AUTO
        assert modes.cycle(Mode.NORMAL, step=-1) is Mode.MANUAL

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ("plan", Mode.PLAN),
            ("manual", Mode.MANUAL),
            ("safe", Mode.MANUAL),
            ("normal", Mode.NORMAL),
            ("dev", Mode.NORMAL),
            ("auto", Mode.AUTO),
            ("AUTO", Mode.AUTO),
            ("  yolo  ", Mode.AUTO),
        ],
    )
    def test_aliases_cover_the_internal_names_too(
        self, typed: str, expected: Mode
    ) -> None:
        assert modes.resolve(typed) is expected

    def test_nonsense_resolves_to_nothing(self) -> None:
        assert modes.resolve("banana") is None

    @pytest.mark.parametrize("spec", SPECS)
    def test_every_mode_round_trips_through_the_switches(self, spec) -> None:  # type: ignore[no-untyped-def]
        """The dial must read back exactly what it set, or the badge lies."""
        assert modes.current(spec.permission, spec.plan) is spec.mode

    def test_every_mode_is_described(self) -> None:
        for spec in SPECS:
            assert len(spec.summary) > 20, spec.mode
            assert spec.label.isupper()


class TestSwitchingInTheApp:
    async def test_shift_tab_advances_the_mode(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            start = app.mode

            await pilot.press("shift+tab")
            await pilot.pause()

            assert app.mode is modes.cycle(start)

    async def test_shift_tab_four_times_returns_to_the_start(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            start = app.mode
            for _ in range(len(SPECS)):
                await pilot.press("shift+tab")
            await pilot.pause()
            assert app.mode is start

    async def test_setting_a_mode_moves_both_switches(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.set_mode(Mode.AUTO)
            assert runtime.permission.mode == "auto"
            assert not runtime.plan_mode

            await app.set_mode(Mode.PLAN)
            assert runtime.plan_mode

    async def test_plan_mode_withholds_unguarded_mutators(self, runtime: Runtime) -> None:
        """write_file survives -- it self-gates to note files (tests/test_plan_notes.py).
        The tools with no per-call story are the ones that must vanish."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)

            names = {t.name for t in runtime.registry.available(app.current_context())}
            assert "read_file" in names
            assert "browser" not in names
            assert "skill_write" not in names

    async def test_leaving_plan_mode_restores_the_tools(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await app.set_mode(Mode.NORMAL)

            names = {t.name for t in runtime.registry.available(app.current_context())}
            assert "write_file" in names

    async def test_the_change_is_announced_with_what_it_means(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.AUTO)
            await pilot.pause()

            assert "AUTO" in notices(app)
            assert "never ask" in notices(app)

    async def test_the_badge_reaches_the_status_bar(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.MANUAL)
            await pilot.pause()
            assert "MANUAL" in app.status.last_text

    async def test_ctrl_p_still_toggles_plan(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert app.mode is Mode.PLAN

            await pilot.press("ctrl+p")
            await pilot.pause()
            assert app.mode is Mode.NORMAL

    async def test_shift_tab_is_advertised_in_the_footer(self) -> None:
        binding = next(b for b in RampApp.BINDINGS if b.key == "shift+tab")
        assert getattr(binding, "show", True)


class TestModeCommand:
    async def test_mode_with_no_argument_lists_them(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "mode", "")
            await pilot.pause()

            text = notices(app)
            for spec in SPECS:
                assert spec.label in text

    async def test_mode_sets_directly(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "mode", "auto")
            assert app.mode is Mode.AUTO

    async def test_an_unknown_mode_changes_nothing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = app.mode
            await dispatch(app, "mode", "banana")
            await pilot.pause()

            assert app.mode is before
            assert "unknown mode" in notices(app)


class TestSessionApprovals:
    async def test_nothing_standing_says_so(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "approve", "")
            await pilot.pause()
            assert "nothing standing" in notices(app)

    async def test_granting_then_listing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "approve", "bash")
            await dispatch(app, "approve", "")
            await pilot.pause()

            assert "bash" in notices(app)
            assert runtime.permission.scope.lookup("bash", None) is True

    async def test_clearing_revokes_them(self, runtime: Runtime) -> None:
        """A standing grant the user cannot revoke is not a permission system."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "approve", "bash")
            await dispatch(app, "approve", "clear")
            await pilot.pause()

            assert runtime.permission.scope.lookup("bash", None) is None

    async def test_a_remembered_denial_is_listed_too(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            runtime.permission.scope.remember("delete", None, False)

            await dispatch(app, "approve", "")
            await pilot.pause()
            assert "delete" in notices(app)

    def test_grants_are_reported_sorted(self) -> None:
        from ramp.permission.manager import PermissionScope

        scope = PermissionScope()
        scope.remember("write", None, True)
        scope.remember("bash", "/tmp", True)

        assert [a for a, _, _ in scope.granted()] == ["bash", "write"]


class TestCliModeFlag:
    @pytest.mark.parametrize(
        ("name", "permission", "plan"),
        [
            ("plan", "plan", True),
            ("manual", "safe", False),
            ("normal", "dev", False),
            ("auto", "auto", False),
        ],
    )
    def test_mode_flag_maps_to_both_switches(
        self, name: str, permission: str, plan: bool
    ) -> None:
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(name, auto=False, safe=False, plan=False) == (
            permission,
            plan,
            None,
        )

    def test_the_shorthand_flags_still_work(self) -> None:
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(None, auto=True, safe=False, plan=False)[0] == "auto"
        assert _resolve_mode(None, auto=False, safe=True, plan=False)[0] == "safe"

    def test_no_flags_leaves_the_config_alone(self) -> None:
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(None, auto=False, safe=False, plan=False) == (None, False, None)

    def test_plan_with_a_landing_mode_remembers_it(self) -> None:
        """The two fixed skews: `--plan --auto` = plan now, AUTO after approval;
        `--mode manual --plan` = plan wins, MANUAL remembered (it used to be
        silently dropped)."""
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(None, auto=True, safe=False, plan=True) == ("plan", True, "auto")
        assert _resolve_mode(None, auto=False, safe=True, plan=True) == ("plan", True, "safe")
        assert _resolve_mode("manual", auto=False, safe=False, plan=True) == ("plan", True, "safe")
        assert _resolve_mode("plan", auto=False, safe=False, plan=True) == ("plan", True, None)


class TestCommandRegistration:
    def test_approve_is_registered(self) -> None:
        assert COMMANDS.find("approve") is not None

    def test_mode_mentions_shift_tab(self) -> None:
        command = COMMANDS.find("mode")
        assert command is not None
        assert "shift+tab" in command.summary


class TestConcurrentQuestions:
    """Reported live: two escalations appeared, answering did nothing, the UI wedged.

    A single _pending_ask slot meant a second question overwrote the first, orphaning
    its future. Whatever was waiting on it never resumed, and every later keystroke
    fell through to "still working -- ctrl+c to cancel first".

    The questions are modals now rather than typed answers, so these assert the same
    invariants through the new path: nothing is lost, nothing is answered twice, and
    cancel refuses everything still open.
    """

    async def test_two_questions_stack_instead_of_clobbering(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            first = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()
            second = asyncio.create_task(app._confirm(PermissionRequest("edit", "a.py")))
            await pilot.pause()

            assert len(app._pending_asks) == 2

            await pilot.press("y")
            await pilot.pause()
            assert await asyncio.wait_for(second, timeout=2) == (True, False)

            await pilot.press("n")
            await pilot.pause()
            assert await asyncio.wait_for(first, timeout=2) == (False, False)

    async def test_the_queued_question_is_shown_once_the_first_is_answered(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        from ramp.tui.dialogs import ChoiceDialog

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            one = asyncio.create_task(app._confirm(PermissionRequest("bash", "one")))
            await pilot.pause()
            two = asyncio.create_task(app._confirm(PermissionRequest("bash", "two")))
            await pilot.pause()

            await pilot.press("y")
            await pilot.pause()

            assert isinstance(app.screen, ChoiceDialog), "the first must resurface"
            assert "one" in app.screen.question

            await pilot.press("y")
            await asyncio.wait_for(asyncio.gather(one, two), timeout=2)

    async def test_cancel_releases_every_unanswered_question(
        self, runtime: Runtime
    ) -> None:
        """Otherwise a wedged prompt holds the turn open with no way out."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            waiting = []
            for i in range(3):
                waiting.append(
                    asyncio.create_task(app._confirm(PermissionRequest("bash", f"c{i}")))
                )
                await pilot.pause()

            await app.action_cancel()
            await pilot.pause()

            answers = await asyncio.wait_for(asyncio.gather(*waiting), timeout=2)
            assert answers == [(False, False)] * 3, "cancelling is never consent"
            assert not app._pending_asks

    async def test_an_answer_never_reaches_the_model_as_a_prompt(
        self, runtime: Runtime
    ) -> None:
        """The old path put answers through the same box that sends work to the model,
        which is one slip away from submitting "y" to a 27B as a task."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            sent: list[str] = []
            assert app.actor is not None

            async def capture(text: str) -> None:
                sent.append(text)

            app.actor.prompt = capture  # type: ignore[assignment]
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()

            await pilot.press("y")
            await pilot.pause()

            await asyncio.wait_for(asking, timeout=2)
            assert sent == []


class TestSubagentIsolation:
    def test_subagent_limits_are_configurable(self, runtime: Runtime) -> None:
        assert runtime.config.agent.subagent_max_iterations >= 20
        assert runtime.config.agent.max_subagents >= 1


class TestPermissionDialog:
    """The question is a modal now. It owns the keyboard while it is up, which is the
    point and also the hazard -- a modal you cannot escape is worse than a scrolling
    line you can ignore."""

    async def test_a_letter_answers_it(self, runtime: Runtime) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()

            await pilot.press("a")
            assert await asyncio.wait_for(asking, timeout=2) == (True, True)

    async def test_a_click_answers_it(self, runtime: Runtime) -> None:
        """The whole reason for a dialog rather than a prompt line."""
        import asyncio

        from textual.widgets import Button

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()

            deny = app.screen.query_one("#choice-no", Button)
            await pilot.click(deny)
            await pilot.pause()
            assert await asyncio.wait_for(asking, timeout=2) == (False, False)

    async def test_escape_refuses_rather_than_allows(self, runtime: Runtime) -> None:
        """A dismissed question must never be read as consent."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm")))
            await pilot.pause()

            await pilot.press("escape")
            assert await asyncio.wait_for(asking, timeout=2) == (False, False)

    async def test_ctrl_c_still_reaches_the_app(self, runtime: Runtime) -> None:
        """on_key must not swallow keys it does not own, or the modal is a trap."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm")))
            await pilot.pause()

            await pilot.press("ctrl+c")
            await pilot.pause()
            assert await asyncio.wait_for(asking, timeout=2) == (False, False)
            assert not app._pending_asks

    async def test_the_transcript_keeps_the_record(self, runtime: Runtime) -> None:
        """The modal takes the question away with it when it closes."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(
                app._confirm(PermissionRequest("bash", "uv run pytest"))
            )
            await pilot.pause()
            await pilot.press("y")
            await asyncio.wait_for(asking, timeout=2)
            await pilot.pause()

            text = notices(app)
            assert "uv run pytest" in text
            assert "yes" in text

class TestAutoModeFromTheDialog:
    """The dialog can turn asking off for the rest of the session. It is the most
    consequential button in the app, so most of what is asserted here is about it
    being hard to press by accident rather than about it working."""

    async def test_it_switches_the_dial_and_allows_the_call(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.mode is not Mode.AUTO

            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm -rf")))
            await pilot.pause()
            await pilot.press("!")

            assert await asyncio.wait_for(asking, timeout=2) == (True, False)
            assert app.mode is Mode.AUTO
            assert runtime.permission.mode == "auto"

    async def test_later_calls_stop_asking(self, runtime: Runtime) -> None:
        """The whole point: no dialog at all from that moment on."""
        import asyncio

        from ramp.tui.dialogs import ChoiceDialog

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            first = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()
            await pilot.press("!")
            await asyncio.wait_for(first, timeout=2)
            await pilot.pause()

            decision = await runtime.permission.check("bash", "ls -la")
            assert decision.allowed
            assert not isinstance(app.screen, ChoiceDialog), "nothing should be asked"

    async def test_it_remembers_no_rule_of_its_own(self, runtime: Runtime) -> None:
        """A standing rule would outlive the mode and grant this action again after
        the user stepped back to NORMAL. The dial is the only thing that changes."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "ls")))
            await pilot.pause()
            await pilot.press("!")
            allowed, remember = await asyncio.wait_for(asking, timeout=2)
            assert (allowed, remember) == (True, False)

            await app.set_mode(Mode.NORMAL)
            assert runtime.permission.mode == "dev"

    async def test_it_is_not_the_focused_button(self, runtime: Runtime) -> None:
        """Enter must not reach it. The focused choice is the least consequential one."""
        import asyncio

        from textual.widgets import Button

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm")))
            await pilot.pause()

            focused = app.focused
            assert isinstance(focused, Button)
            assert focused.id == "choice-yes"

            await pilot.press("escape")
            await asyncio.wait_for(asking, timeout=2)

    async def test_escape_never_reaches_it(self, runtime: Runtime) -> None:
        """Auto is the last choice, and escape_value used to default to the last one."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm")))
            await pilot.pause()
            await pilot.press("escape")

            assert await asyncio.wait_for(asking, timeout=2) == (False, False)
            assert app.mode is not Mode.AUTO

class TestSwitchingToAutoAnswersWhatIsWaiting:
    """The reported bug: after turning AUTO on, ramp asked again. Questions queued
    behind the open one were each still asked under the mode they were raised in, and
    shift+tab with a dialog up left the dialog standing."""

    @staticmethod
    def flagged(command: str) -> PermissionRequest:
        from ramp.permission.findings import Finding, FindingKind

        return PermissionRequest(
            "bash", command, tool_name="terminal", findings=(Finding(FindingKind.ENV_INJECTION),)
        )

    async def test_one_auto_answer_settles_every_queued_question(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.tui.dialogs import ChoiceDialog

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            asks = [
                asyncio.create_task(runtime.permission.check_request(self.flagged(f"FOO={n} make")))
                for n in range(3)
            ]
            await pilot.pause()
            assert isinstance(app.screen, ChoiceDialog)
            await pilot.press("!")
            decisions = await asyncio.wait_for(asyncio.gather(*asks), timeout=3)
            await pilot.pause()

            assert all(d.allowed for d in decisions)
            assert sum(d.prompted for d in decisions) == 1, "one question, not three"
            assert not isinstance(app.screen, ChoiceDialog)

    async def test_shift_tab_into_auto_closes_the_open_question(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.tui.dialogs import ChoiceDialog

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.mode is Mode.NORMAL
            asking = asyncio.create_task(runtime.permission.check_request(self.flagged("FOO=1 make")))
            await pilot.pause()
            assert isinstance(app.screen, ChoiceDialog)

            await pilot.press("shift+tab")
            decision = await asyncio.wait_for(asking, timeout=3)
            await pilot.pause()

            assert app.mode is Mode.AUTO
            assert decision.allowed
            assert not isinstance(app.screen, ChoiceDialog)

    async def test_a_catastrophic_question_survives_the_switch(self, runtime: Runtime) -> None:
        """AUTO asks before deleting a project on purpose; switching to it must not
        answer that question for the user."""
        import asyncio

        from ramp.permission.findings import Finding, FindingKind
        from ramp.tui.dialogs import ChoiceDialog

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            request = PermissionRequest(
                "bash", "rm -rf .", tool_name="terminal",
                findings=(Finding(FindingKind.CATASTROPHIC), Finding(FindingKind.DESTRUCTIVE)),
            )
            asking = asyncio.create_task(runtime.permission.check_request(request))
            await pilot.pause()
            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.mode is Mode.AUTO
            assert isinstance(app.screen, ChoiceDialog)
            assert not asking.done()

            await pilot.press("escape")
            decision = await asyncio.wait_for(asking, timeout=3)
            assert not decision.allowed

    async def test_auto_mode_is_not_offered_where_it_would_do_nothing(self, runtime: Runtime) -> None:
        import asyncio

        from textual.widgets import Button

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.AUTO)
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm -rf .")))
            await pilot.pause()
            ids = {b.id for b in app.screen.query(Button)}
            assert "choice-auto" not in ids and "choice-yes" in ids
            await pilot.press("escape")
            await asyncio.wait_for(asking, timeout=2)


class TestPlanModeReachesTheLiveLoop:
    """Plan mode shipped inert, and every existing test passed on the broken code.

    `build_loop` takes two snapshots of `plan_mode` -- one into a fresh `ContextBuilder`,
    one baked into `read_only` on a single `ToolContext` -- and runs once per session.
    Toggling the flag afterwards changed neither. The tests missed it because they all
    assert against `app.current_context()`, which builds a *fresh* context; nothing
    checked `loop.tool_context`, which is the one the agent actually uses.

    So every assertion below is against the live loop, deliberately.
    """

    async def test_toggling_withholds_tools_from_the_running_loop(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            offered = {t["function"]["name"] for t in runtime.registry.schemas(app.loop.tool_context)}
            assert "write_file" in offered

            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            offered = {t["function"]["name"] for t in runtime.registry.schemas(app.loop.tool_context)}
            assert "browser" not in offered, "the live loop is still offering it"
            assert "read_file" in offered
            # write_file stays offered -- it survives plan mode for note files, and its
            # per-call refusal of everything else is proven in tests/test_plan_notes.py
            # and by test_the_running_loop_refuses_to_execute_a_withheld_tool below.
            assert "write_file" in offered

    async def test_the_running_loop_refuses_to_execute_a_withheld_tool(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        """The second gate. Being absent from the schema is not enough -- a model that
        names the tool anyway must still be refused."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            result = await runtime.registry.execute(
                "write_file",
                {"path": "sneaky.txt", "content": "x"},
                app.loop.tool_context,
            )

            assert result.is_error
            assert "plan mode" in result.content
            assert not (workspace / "sneaky.txt").exists()

    async def test_leaving_gives_the_tools_back_to_the_running_loop(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()
            await app.set_mode(modes.Mode.NORMAL)
            await pilot.pause()

            offered = {t["function"]["name"] for t in runtime.registry.schemas(app.loop.tool_context)}
            assert "write_file" in offered

    async def test_the_prompt_follows_too(self, runtime: Runtime) -> None:
        """The prompt is frozen for cache stability, so it needs invalidating -- which
        is the boundary `invalidate()` was written for and never used at."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            before = await app.loop.context_builder.build()
            assert "Plan mode is active" not in before

            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            after = await app.loop.context_builder.build()
            assert "Plan mode is active" in after

    async def test_ctrl_p_reaches_the_loop(self, runtime: Runtime) -> None:
        """The binding people actually use."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.action_toggle_plan()
            await pilot.pause()

            offered = {t["function"]["name"] for t in runtime.registry.schemas(app.loop.tool_context)}
            assert "browser" not in offered


class TestTheShellWhilePlanning:
    """`terminal` stays offered in plan mode and refuses the calls that write.

    Withholding it entirely also withheld `git log`, and a plan written without a
    project's history is a worse plan. The other harnesses solve this by leaving the
    shell open and asking the model nicely; this gates it per command instead.
    """

    async def test_the_shell_is_still_offered(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            offered = {t["function"]["name"] for t in runtime.registry.schemas(app.loop.tool_context)}
            assert "terminal" in offered
            assert "browser" not in offered

    async def test_a_reading_command_runs(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            result = await runtime.registry.execute(
                "terminal", {"command": "echo planning"}, app.loop.tool_context
            )

            assert not result.is_error
            assert "planning" in result.content

    async def test_a_writing_command_is_refused(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()

            result = await runtime.registry.execute(
                "terminal",
                {"command": f"echo oops > {workspace / 'written.txt'}"},
                app.loop.tool_context,
            )

            assert result.is_error
            assert "only read" in result.content
            assert not (workspace / "written.txt").exists()

    async def test_the_shell_is_unrestricted_again_afterwards(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.set_mode(modes.Mode.PLAN)
            await pilot.pause()
            await app.set_mode(modes.Mode.AUTO)
            await pilot.pause()

            result = await runtime.registry.execute(
                "terminal",
                {"command": f"echo fine > {workspace / 'written.txt'}"},
                app.loop.tool_context,
            )

            assert not result.is_error
            assert (workspace / "written.txt").exists()


class TestTheHandoff:
    """The graceful exit: exit_plan raises the dialog, approval lands everything."""

    async def test_approve_lands_todos_plan_file_and_mode(self, runtime: Runtime, workspace: Path) -> None:
        from ramp.agent.plan import PlanRequest

        app = RampApp(runtime)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await pilot.pause()

            handler_task = asyncio.ensure_future(app._approve_plan(
                PlanRequest(title="Fix the sails", body="- [ ] mend\n- [ ] hoist")
            ))
            for _ in range(40):
                await pilot.pause()
                if type(app.screen).__name__ == "PlanDialog":
                    break
                await asyncio.sleep(0.05)
            assert type(app.screen).__name__ == "PlanDialog"

            await pilot.press("y")  # approve into the remembered mode
            decision = await asyncio.wait_for(handler_task, timeout=10)

            assert decision.approved
            assert app.mode is Mode.NORMAL
            assert not runtime.plan_mode
            assert (runtime.workdir / "PLAN.md").read_text().startswith("# Fix the sails")
            assert app.loop is not None
            assert [t for t, _ in app.loop.tool_context.todos.items] == ["mend", "hoist"]
            assert app.loop.active_plan is not None

    async def test_approving_arms_the_execution_turn(self, runtime: Runtime) -> None:
        """Approving IS the instruction to go.

        `exit_plan` ends the turn it was called in, deliberately -- the model must stop
        sampling against a system prompt that still describes plan mode. Headless has
        always started the execution turn afterwards; the TUI landed the plan, printed
        "plan approved", and went quiet. Live on 2026-09-11: a user approved a MuxTer
        plan into AUTO, watched nothing happen, and had to type "go" to start it.
        """
        from ramp.agent.plan import PlanRequest

        app = RampApp(runtime)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await pilot.pause()
            assert not app._execute_plan_next

            handler_task = asyncio.ensure_future(app._approve_plan(
                PlanRequest(title="Fix the sails", body="- [ ] mend")
            ))
            for _ in range(40):
                await pilot.pause()
                if type(app.screen).__name__ == "PlanDialog":
                    break
                await asyncio.sleep(0.05)
            await pilot.press("y")
            decision = await asyncio.wait_for(handler_task, timeout=10)

            assert decision.approved
            assert app._execute_plan_next, "nothing would ever start the plan"

    async def test_declining_arms_nothing(self, runtime: Runtime) -> None:
        from ramp.agent.plan import PlanRequest

        app = RampApp(runtime)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await pilot.pause()

            handler_task = asyncio.ensure_future(app._approve_plan(
                PlanRequest(title="Fix the sails", body="- [ ] mend")
            ))
            for _ in range(40):
                await pilot.pause()
                if type(app.screen).__name__ == "PlanDialog":
                    break
                await asyncio.sleep(0.05)
            await pilot.press("t")  # tweak
            decision = await asyncio.wait_for(handler_task, timeout=10)

            assert not decision.approved
            assert not app._execute_plan_next

    def test_both_front_ends_send_the_same_thing(self) -> None:
        """One constant, because both have to mean the same thing by "approved" -- and
        the headless copy was the only copy, which is how the TUI came to send nothing."""
        import inspect

        from ramp.agent.plan import EXECUTION_PROMPT
        from ramp.cli import main as cli_main
        from ramp.tui import app as tui_app

        assert "EXECUTION_PROMPT" in inspect.getsource(cli_main)
        assert "EXECUTION_PROMPT" in inspect.getsource(tui_app)
        assert EXECUTION_PROMPT.startswith("The plan has been approved.")

    async def test_tweak_stays_in_plan_mode(self, runtime: Runtime) -> None:
        from ramp.agent.plan import PlanRequest

        app = RampApp(runtime)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await pilot.pause()

            handler_task = asyncio.ensure_future(app._approve_plan(
                PlanRequest(title="Fix the sails", body="- [ ] mend the canvas")
            ))
            for _ in range(40):
                await pilot.pause()
                if type(app.screen).__name__ == "PlanDialog":
                    break
                await asyncio.sleep(0.05)
            await pilot.press("escape")
            decision = await asyncio.wait_for(handler_task, timeout=10)

            assert not decision.approved
            assert app.mode is Mode.PLAN
            assert runtime.plan_mode

    async def test_approve_into_auto(self, runtime: Runtime) -> None:
        from ramp.agent.plan import PlanRequest

        app = RampApp(runtime)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)
            await pilot.pause()
            handler_task = asyncio.ensure_future(app._approve_plan(
                PlanRequest(title="Fix the sails", body="- [ ] a single seeded step")
            ))
            for _ in range(40):
                await pilot.pause()
                if type(app.screen).__name__ == "PlanDialog":
                    break
                await asyncio.sleep(0.05)
            await pilot.press("a")
            decision = await asyncio.wait_for(handler_task, timeout=10)
            assert decision.approved and decision.preset == "auto"
            assert app.mode is Mode.AUTO


class TestRememberedLanding:
    async def test_ctrl_p_from_manual_lands_manual(self, runtime: Runtime) -> None:
        """The one-way trip to NORMAL is over: a MANUAL user who plans exits into
        MANUAL, never silently gaining auto-apply edits."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.MANUAL)
            await app.set_mode(Mode.PLAN)
            assert runtime.pre_plan_preset == "safe"
            await app.action_toggle_plan()
            assert app.mode is Mode.MANUAL

    async def test_plan_off_lands_where_you_came_from(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.AUTO)
            await dispatch(app, "plan", "")
            assert app.mode is Mode.PLAN
            await dispatch(app, "plan", "off")
            assert app.mode is Mode.AUTO


class TestMidTurnAdvisory:
    async def test_a_busy_flip_stores_exactly_one_advisory(self, runtime: Runtime) -> None:
        """The stale-prompt window, told to the model: tools change immediately, the
        system prompt only at next turn — the transcript must explain the difference."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.actor is not None
            app._busy = True
            assert app.loop is not None and app.loop.inbox is not None
            await app.set_mode(Mode.PLAN)
            # Queued for the loop's next step, which stores it where no tool call is
            # half-recorded -- and sends it: it was `hidden` once, and never reached
            # the model it was written for.
            queued = [i.message for i in app.loop.inbox.take() if i.message is not None]
            advisories = [m for m in queued if "switched mode mid-turn" in m.content]
            assert len(advisories) == 1
            assert not advisories[0].hidden

    async def test_an_idle_flip_stores_nothing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.actor is not None
            before = len(await runtime.store.get_messages(app.actor.session_id))
            await app.set_mode(Mode.PLAN)
            after = await runtime.store.get_messages(app.actor.session_id)
            assert len(after) == before


class TestPlanDialogRendered:
    """Render before believing: the choices and the body on the actual screen."""

    async def test_the_dialog_shows_plan_and_choices(
        self, runtime: Runtime, tmp_path: Path
    ) -> None:
        import re
        from html import unescape

        from ramp.tui.dialogs import PlanDialog

        app = RampApp(runtime)
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            app.push_screen(PlanDialog(
                "Fix the sails",
                "- [ ] mend the canvas\n- [ ] hoist it high",
                "NORMAL",
            ))
            await pilot.pause()
            shot = tmp_path / "plan-dialog.svg"
            app.save_screenshot(str(shot))

        rows = re.findall(r"<text[^>]*>(.*?)</text>", shot.read_text(), re.S)
        rendered = " ".join(unescape(r) for r in rows).replace("\xa0", " ")
        assert "Fix the sails" in rendered
        assert "mend the canvas" in rendered
        assert "Approve — back to NORMAL" in rendered
        assert "Approve into AUTO" in rendered
        assert "Tweak the plan" in rendered
        assert "PLAN.md" in rendered

    async def test_the_remembered_mode_entry_dedupes(self, runtime: Runtime) -> None:
        from ramp.tui.dialogs import PlanDialog

        dialog = PlanDialog("T", "- [ ] step", "AUTO")
        values = [value for _k, _l, value in dialog._choices()]
        assert values == ["approve", "manual", "tweak"], "no separate AUTO row when it IS the resume"
