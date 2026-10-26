"""Goal-loop tests.

The interesting part is not looping, it is stopping. Every test here is about a
termination condition, because a goal loop that fails to stop is worse than no loop:
it burns the user's time and tokens while looking busy.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ramp.agent.goal import (
    HARD_MAX_TURNS,
    GoalRunner,
    GoalTurn,
    StopReason,
    TurnResult,
    parse_judgement,
)


def fixed(passed: bool, output: str) -> Any:
    """A verifier that always gives the same verdict."""

    async def verify() -> tuple[bool, str]:
        return passed, output

    return verify



def runner_returning(*replies: tuple[str, list[str]]):  # type: ignore[no-untyped-def]
    """A turn runner that plays a fixed script, repeating the last reply."""
    calls: list[str] = []

    async def run(prompt: str) -> TurnResult:
        calls.append(prompt)
        index = min(len(calls) - 1, len(replies) - 1)
        text, changed = replies[index]
        return TurnResult(text=text, files_changed=changed)

    run.calls = calls  # type: ignore[attr-defined]
    return run


class TestVerifiedCompletion:
    async def test_stops_the_moment_the_command_passes(self) -> None:
        attempts = 0

        async def verify() -> tuple[bool, str]:
            nonlocal attempts
            attempts += 1
            return attempts >= 2, "output"

        runner = runner_returning(("working", ["a.py"]))
        outcome = await GoalRunner(runner=runner, verify=verify, max_turns=10).run("fix it")

        assert outcome.succeeded
        assert outcome.reason is StopReason.GOAL_MET
        assert len(outcome.turns) == 2

    async def test_gives_up_when_the_command_never_passes(self) -> None:
        runner = runner_returning(("trying", ["a.py"]))
        outcome = await GoalRunner(
            runner=runner, verify=fixed(False, "still broken"), max_turns=3
        ).run("fix it")

        assert not outcome.succeeded
        assert outcome.reason is StopReason.BUDGET_EXHAUSTED
        assert len(outcome.turns) == 3

    async def test_the_failure_output_reaches_the_next_prompt(self) -> None:
        """The agent cannot fix what it cannot see."""
        runner = runner_returning(("trying", ["a.py"]))
        await GoalRunner(
            runner=runner,
            verify=fixed(False, "AssertionError: expected 2 got 1"),
            max_turns=2,
        ).run("fix the test")

        assert "AssertionError: expected 2 got 1" in runner.calls[1]  # type: ignore[attr-defined]

    async def test_a_verifier_means_no_judging_turns(self) -> None:
        """An objective check beats an opinion, and a judging turn is not free."""
        runner = runner_returning(("done", ["a.py"]))
        await GoalRunner(
            runner=runner, verify=fixed(True, ""), max_turns=5
        ).run("goal")

        assert len(runner.calls) == 1, "no extra judging turn"  # type: ignore[attr-defined]


class TestJudgedCompletion:
    async def test_a_done_judgement_stops_the_loop(self) -> None:
        replies = iter([("worked on it", ["a.py"]), ("DONE\nthe function now exists", [])])

        async def run(prompt: str) -> TurnResult:
            text, changed = next(replies)
            return TurnResult(text=text, files_changed=changed)

        outcome = await GoalRunner(runner=run, max_turns=5).run("add a function")

        assert outcome.succeeded
        assert "function now exists" in outcome.detail

    async def test_a_continue_judgement_keeps_going(self) -> None:
        calls = 0

        async def run(prompt: str) -> TurnResult:
            nonlocal calls
            calls += 1
            if "DONE or CONTINUE" in prompt:
                return TurnResult(text="CONTINUE\ntests are still missing")
            return TurnResult(text="did some work", files_changed=["a.py"])

        outcome = await GoalRunner(runner=run, max_turns=2).run("add tests")

        assert not outcome.succeeded
        assert outcome.reason is StopReason.BUDGET_EXHAUSTED

    async def test_what_is_outstanding_reaches_the_next_prompt(self) -> None:
        prompts: list[str] = []

        async def run(prompt: str) -> TurnResult:
            prompts.append(prompt)
            if "DONE or CONTINUE" in prompt:
                return TurnResult(text="CONTINUE\nthe error path is untested")
            return TurnResult(text="work", files_changed=["a.py"])

        await GoalRunner(runner=run, max_turns=2).run("cover the module")

        work_prompts = [p for p in prompts if "DONE or CONTINUE" not in p]
        assert "the error path is untested" in work_prompts[1]

    async def test_judging_can_be_switched_off(self) -> None:
        runner = runner_returning(("work", ["a.py"]))
        await GoalRunner(runner=runner, max_turns=2, judge=False).run("goal")

        assert all("DONE or CONTINUE" not in c for c in runner.calls)  # type: ignore[attr-defined]

    async def test_a_failed_judgement_does_not_end_the_loop(self) -> None:
        async def run(prompt: str) -> TurnResult:
            if "DONE or CONTINUE" in prompt:
                raise RuntimeError("model unreachable")
            return TurnResult(text="work", files_changed=["a.py"])

        outcome = await GoalRunner(runner=run, max_turns=2).run("goal")
        assert outcome.reason is StopReason.BUDGET_EXHAUSTED


class TestParseJudgement:
    @pytest.mark.parametrize(
        ("text", "done"),
        [
            ("DONE\nall tests pass", True),
            ("done", True),
            ("DONE.", True),
            ("CONTINUE\nstill failing", False),
            ("continue", False),
            ("", False),
            ("I think maybe it's finished?", False),
            ("Well, it is DONE but CONTINUE checking", False),
        ],
    )
    def test_only_an_unambiguous_done_counts(self, text: str, done: bool) -> None:
        """Treating an ambiguous answer as completion stops with the work half done."""
        assert parse_judgement(text)[0] is done

    def test_the_reason_is_carried_through(self) -> None:
        assert parse_judgement("CONTINUE\nthe CLI flag is missing")[1] == (
            "the CLI flag is missing"
        )


class TestNoProgressGuard:
    async def test_stops_when_nothing_changes(self) -> None:
        """Stuck is stuck, whatever the model says about it."""
        runner = runner_returning(("thinking about it", []))
        outcome = await GoalRunner(
            runner=runner, verify=fixed(False, ""), max_turns=20, no_progress_limit=3
        ).run("goal")

        assert outcome.reason is StopReason.NO_PROGRESS
        assert len(outcome.turns) == 3

    async def test_progress_resets_the_counter(self) -> None:
        sequence = [
            ("idle", []),
            ("idle", []),
            ("changed something", ["a.py"]),
            ("idle", []),
            ("idle", []),
        ]
        calls = 0

        async def run(prompt: str) -> TurnResult:
            nonlocal calls
            text, changed = sequence[min(calls, len(sequence) - 1)]
            calls += 1
            return TurnResult(text=text, files_changed=changed)

        outcome = await GoalRunner(
            runner=run, verify=fixed(False, ""), max_turns=20, no_progress_limit=3
        ).run("goal")

        assert len(outcome.turns) > 3, "the change in turn 3 should reset the guard"


class TestBudgets:
    async def test_the_hard_ceiling_cannot_be_exceeded(self) -> None:
        """Beyond this a loop is thrashing, and finding out costs real time."""
        runner = GoalRunner(runner=runner_returning(("x", [])), max_turns=100_000)
        assert runner.max_turns == HARD_MAX_TURNS

    async def test_zero_turns_is_clamped_to_one(self) -> None:
        assert GoalRunner(runner=runner_returning(("x", [])), max_turns=0).max_turns == 1

    async def test_a_hundred_turns_is_allowed(self) -> None:
        assert GoalRunner(runner=runner_returning(("x", [])), max_turns=100).max_turns == 100


class TestStopping:
    async def test_cancellation_is_honoured_between_turns(self) -> None:
        stop = False

        async def run(prompt: str) -> TurnResult:
            nonlocal stop
            stop = True
            return TurnResult(text="work", files_changed=["a.py"])

        outcome = await GoalRunner(
            runner=run, verify=fixed(False, ""), max_turns=10,
            should_stop=lambda: stop,
        ).run("goal")

        assert outcome.reason is StopReason.CANCELLED
        assert len(outcome.turns) == 1

    async def test_a_failing_turn_ends_the_loop_with_a_reason(self) -> None:
        async def run(prompt: str) -> TurnResult:
            raise RuntimeError("the endpoint went away")

        outcome = await GoalRunner(runner=run, max_turns=5).run("goal")

        assert outcome.reason is StopReason.FAILED
        assert "endpoint went away" in outcome.detail


class TestOutcome:
    async def test_changed_files_are_accumulated_without_duplicates(self) -> None:
        sequence = [("a", ["x.py"]), ("b", ["x.py", "y.py"]), ("c", ["y.py"])]
        calls = 0

        async def run(prompt: str) -> TurnResult:
            nonlocal calls
            text, changed = sequence[min(calls, len(sequence) - 1)]
            calls += 1
            return TurnResult(text=text, files_changed=changed)

        outcome = await GoalRunner(
            runner=run, verify=fixed(False, ""), max_turns=3
        ).run("goal")

        assert outcome.files_changed == ["x.py", "y.py"]

    def test_the_summary_says_why_it_stopped(self) -> None:
        from ramp.agent.goal import GoalOutcome

        outcome = GoalOutcome(
            goal="g",
            reason=StopReason.NO_PROGRESS,
            turns=[GoalTurn(number=1, files_changed=["a.py"])],
            detail="nothing changed for 3 turns",
        )
        summary = outcome.summary()

        assert "no progress" in summary
        assert "a.py" in summary


class TestArgParsing:
    @pytest.mark.parametrize(
        ("text", "goal", "turns", "until"),
        [
            ("make the tests pass", "make the tests pass", 25, None),
            ("--turns 100 do the thing", "do the thing", 100, None),
            ("-n 5 do it", "do it", 5, None),
            ("--until 'pytest -q' fix tests", "fix tests", 25, "pytest -q"),
            ("--turns 40 --until 'make' build it", "build it", 40, "make"),
        ],
    )
    def test_flags_are_pulled_out_of_the_goal_text(
        self, text: str, goal: str, turns: int, until: str | None
    ) -> None:
        from ramp.tui.commands import _parse_goal_args

        assert _parse_goal_args(text) == (goal, turns, until)

    def test_a_bad_turn_count_falls_back_to_the_default(self) -> None:
        from ramp.tui.commands import _parse_goal_args

        assert _parse_goal_args("--turns lots do it")[1] == 25


class TestTuiIntegration:
    @pytest.fixture
    async def runtime(self, workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
        from ramp.cli.runtime import Runtime

        rt = await Runtime.create(workdir=workspace, home=isolated_home)
        yield rt
        await rt.aclose()

    async def test_goal_is_registered_with_usage(self) -> None:
        from ramp.tui.commands import COMMANDS

        command = COMMANDS.find("goal")
        assert command is not None
        assert "--turns" in command.usage

    async def test_an_empty_goal_asks_for_text(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.tui.app import RampApp
        from ramp.tui.commands import dispatch
        from ramp.tui.widgets import Notice

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "goal", "")
            await pilot.pause()

            text = "\n".join(
                w.notice_text for w in app.transcript.children if isinstance(w, Notice)
            )
            assert "/goal" in text

    async def test_a_turn_result_is_delivered_to_a_waiting_loop(self, runtime) -> None:  # type: ignore[no-untyped-def]
        """The loop waits on each turn; a cancelled turn must still release it."""
        from ramp.session import events as ev
        from ramp.tui.app import RampApp

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            waiter = asyncio.get_running_loop().create_future()
            app._turn_done = waiter

            await app._render(ev.TurnCancelled("s", "stopped"))
            await pilot.pause()

            assert waiter.done(), "a cancelled turn must not hang the goal loop"


class TestIterationLimitFeedback:
    """A turn cut short must be reported, or the agent re-explores from scratch.

    Observed live: with a tight max_iterations the agent spent every turn exploring,
    never edited, and three such turns are indistinguishable from being stuck.
    """

    async def test_the_next_prompt_says_the_turn_was_cut_short(self) -> None:
        prompts: list[str] = []

        async def run(prompt: str) -> TurnResult:
            prompts.append(prompt)
            return TurnResult(text="ran out", files_changed=["a.py"], hit_limit=True)

        await GoalRunner(
            runner=run, verify=fixed(False, "nope"), max_turns=2
        ).run("do the thing")

        assert "ran out of steps" in prompts[1]

    async def test_a_normal_turn_gets_no_such_note(self) -> None:
        prompts: list[str] = []

        async def run(prompt: str) -> TurnResult:
            prompts.append(prompt)
            return TurnResult(text="finished", files_changed=["a.py"])

        await GoalRunner(
            runner=run, verify=fixed(False, "nope"), max_turns=2
        ).run("do the thing")

        assert "ran out of steps" not in prompts[1]

    async def test_the_flag_is_carried_onto_the_turn_record(self) -> None:
        async def run(prompt: str) -> TurnResult:
            return TurnResult(text="x", files_changed=["a.py"], hit_limit=True)

        outcome = await GoalRunner(
            runner=run, verify=fixed(False, ""), max_turns=1
        ).run("goal")
        assert outcome.turns[0].hit_limit
