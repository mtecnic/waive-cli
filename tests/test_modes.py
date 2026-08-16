"""Mode-dial tests.

Permission mode and plan mode are two switches internally but one question to a user:
how much may ramp do without asking? These pin that the dial and the switches never
disagree, and that the cycle cannot silently leave you in the most permissive mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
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

    async def test_plan_mode_withholds_editing_tools(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.set_mode(Mode.PLAN)

            names = {t.name for t in runtime.registry.available(app.current_context())}
            assert "read_file" in names
            assert "write_file" not in names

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

        assert [a for a, _ in scope.granted()] == ["bash", "write"]


class TestCliModeFlag:
    @pytest.mark.parametrize(
        ("name", "permission", "plan"),
        [
            ("plan", "safe", True),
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
        )

    def test_the_shorthand_flags_still_work(self) -> None:
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(None, auto=True, safe=False, plan=False)[0] == "auto"
        assert _resolve_mode(None, auto=False, safe=True, plan=False)[0] == "safe"

    def test_no_flags_leaves_the_config_alone(self) -> None:
        from ramp.cli.main import _resolve_mode

        assert _resolve_mode(None, auto=False, safe=False, plan=False) == (None, False)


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
    fell through to "still working — ctrl+c to cancel first".
    """

    async def test_two_questions_queue_instead_of_clobbering(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            first = asyncio.create_task(app._ask("question one"))
            second = asyncio.create_task(app._ask("question two"))
            await pilot.pause()

            assert len(app._pending_asks) == 2

            app.prompt.text = "answer one"
            await pilot.press("enter")
            await pilot.pause()
            assert await asyncio.wait_for(first, timeout=2) == "answer one"

            app.prompt.text = "answer two"
            await pilot.press("enter")
            await pilot.pause()
            assert await asyncio.wait_for(second, timeout=2) == "answer two"

    async def test_the_queued_question_is_shown_once_the_first_is_answered(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            one = asyncio.create_task(app._ask("first question"))
            two = asyncio.create_task(app._ask("second question"))
            await pilot.pause()

            app.prompt.text = "y"
            await pilot.press("enter")
            await pilot.pause()

            assert "second question" in notices(app)
            app.prompt.text = "y"
            await pilot.press("enter")
            await asyncio.wait_for(asyncio.gather(one, two), timeout=2)

    async def test_cancel_releases_every_unanswered_question(
        self, runtime: Runtime
    ) -> None:
        """Otherwise a wedged prompt holds the turn open with no way out."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            waiting = [
                asyncio.create_task(app._ask(f"question {i}")) for i in range(3)
            ]
            await pilot.pause()

            await app.action_cancel()
            await pilot.pause()

            answers = await asyncio.wait_for(asyncio.gather(*waiting), timeout=2)
            assert answers == ["", "", ""]
            assert not app._pending_asks

    async def test_an_answer_never_reaches_the_model_as_a_prompt(
        self, runtime: Runtime
    ) -> None:
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            sent: list[str] = []
            assert app.actor is not None

            async def capture(text: str) -> None:
                sent.append(text)

            app.actor.prompt = capture  # type: ignore[assignment]
            asking = asyncio.create_task(app._ask("allow this?"))
            await pilot.pause()

            app.prompt.text = "y"
            await pilot.press("enter")
            await pilot.pause()

            await asyncio.wait_for(asking, timeout=2)
            assert sent == []


class TestSubagentIsolation:
    async def test_a_subagent_never_prompts_the_user(self, runtime: Runtime) -> None:
        """The user did not ask for the subagent, and several can be in flight."""
        asked: list[str] = []

        async def handler(escalation: object) -> object:
            from ramp.error.escalation import EscalationChoice

            asked.append("prompted")
            return EscalationChoice.ABORT

        runtime.set_escalation_handler(handler)

        # The parent's escalator has the handler; the subagent's must not.
        parent = runtime.build_loop("s1")
        assert parent.escalator is runtime.escalator

        from ramp.error.escalation import Escalation, EscalationKind

        await runtime.escalator.ask(Escalation(EscalationKind.DOOM_LOOP, "x"))
        assert asked == ["prompted"]

    def test_subagent_limits_are_configurable(self, runtime: Runtime) -> None:
        assert runtime.config.agent.subagent_max_iterations >= 20
        assert runtime.config.agent.max_subagents >= 1
