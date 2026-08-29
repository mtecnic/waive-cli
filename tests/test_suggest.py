"""The suggested next prompt.

A suggestion lands in the input box, which is the most trusted surface in the UI, so
most of this is about the ways it declines: malformed, too long, too slow, or arriving
after the user has started typing. Showing nothing is always an acceptable outcome;
showing something wrong is not.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ramp.agent.suggest import MAX_CHARS, suggest_next
from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tui.app import RampApp


def answering(text: str):  # type: ignore[no-untyped-def]
    async def complete(messages: list[dict[str, str]]) -> str:
        return text

    return complete


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


class TestWhatComesBack:
    async def test_a_plain_suggestion_passes_through(self) -> None:
        result = await suggest_next(
            answering("run the tests to check nothing else broke"),
            task="fix the mean() bug",
            answer="Fixed an off-by-one in stats.py",
        )
        assert result == "run the tests to check nothing else broke"

    @pytest.mark.parametrize(
        "raw",
        [
            '"run the tests"',
            "- run the tests",
            "* run the tests",
            "1. run the tests",
            "run the tests.",
            "  run the tests  ",
            "run the tests\nand then commit",
        ],
    )
    async def test_the_wrappers_a_model_adds_anyway_are_stripped(self, raw: str) -> None:
        """It is told not to do any of these. It does them."""
        result = await suggest_next(answering(raw), task="t", answer="a")
        assert result == "run the tests"

    async def test_an_explicit_refusal_offers_nothing(self) -> None:
        assert await suggest_next(answering("NONE"), task="t", answer="a") == ""

    async def test_an_empty_answer_offers_nothing(self) -> None:
        assert await suggest_next(answering("   "), task="t", answer="a") == ""

    async def test_an_over_long_suggestion_is_dropped_not_truncated(self) -> None:
        """A truncated one leaves half a sentence sitting in the input box. Losing a
        hint nobody saw beats showing a broken one."""
        result = await suggest_next(answering("x" * (MAX_CHARS + 10)), task="t", answer="a")
        assert result == ""

    async def test_a_prose_paragraph_is_reduced_to_its_first_line(self) -> None:
        result = await suggest_next(
            answering("commit the fix\n\nThis makes sense because the tests now pass."),
            task="t",
            answer="a",
        )
        assert result == "commit the fix"


class TestItNeverBreaksTheSession:
    async def test_a_provider_error_offers_nothing(self) -> None:
        async def broken(messages: list[dict[str, str]]) -> str:
            raise ConnectionError("endpoint is down")

        assert await suggest_next(broken, task="t", answer="a") == ""

    async def test_a_hanging_provider_gives_up(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A stalled endpoint must not leave a worker pending for the session."""
        import ramp.agent.suggest as suggest

        monkeypatch.setattr(suggest, "TIMEOUT", 0.05)

        async def slow(messages: list[dict[str, str]]) -> str:
            await asyncio.sleep(5)
            return "too late"

        assert await suggest_next(slow, task="t", answer="a") == ""

    async def test_nothing_to_go_on_makes_no_call(self) -> None:
        called = False

        async def complete(messages: list[dict[str, str]]) -> str:
            nonlocal called
            called = True
            return "something"

        assert await suggest_next(complete, task="", answer="") == ""
        assert not called, "an empty exchange should not cost a round trip"


class TestWhatIsSent:
    async def test_the_exchange_and_the_files_reach_the_model(self) -> None:
        seen: list[dict[str, str]] = []

        async def capture(messages: list[dict[str, str]]) -> str:
            seen.extend(messages)
            return "next thing"

        await suggest_next(
            capture,
            task="add a --json flag",
            answer="Added the flag to main()",
            files_changed=["cli.py", "test_cli.py"],
        )
        prompt = seen[-1]["content"]
        assert "add a --json flag" in prompt
        assert "Added the flag to main()" in prompt
        assert "cli.py, test_cli.py" in prompt


class TestGhostText:
    async def test_tab_accepts_it_into_the_prompt(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("run the tests")
            assert app.prompt.placeholder.startswith("run the tests")
            # The accept hint is part of the offer: the greeting is also ghost text
            # and reads like a suggestion, so the one that accepts must say so.
            assert "tab" in app.prompt.placeholder

            app.prompt.focus()
            await pilot.press("tab")
            assert app.prompt.text == "run the tests"
            assert app.prompt.suggestion == "", "accepting consumes the offer"

    async def test_tab_still_completes_a_slash_command(self, runtime: Runtime) -> None:
        """The two uses never overlap -- a suggestion is only offered on an empty box --
        but the completion path has to keep working."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("run the tests")
            app.prompt.text = "/skil"
            app.prompt.focus()
            await pilot.press("tab")

            assert app.prompt.text.startswith("/skills")

    async def test_clearing_restores_the_greeting(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("run the tests")
            app.prompt.suggest("")

            assert app.prompt.placeholder != "run the tests"
            assert app.prompt.placeholder.strip()

    async def test_submitting_clears_a_stale_offer(self, runtime: Runtime) -> None:
        """The suggestion belonged to the previous turn."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("run the tests")
            from ramp.tui.input import PromptInput

            await app.on_submit(PromptInput.Submitted("do something else"))
            await pilot.pause()

            assert app.prompt.suggestion == ""


class TestTheSwitch:
    async def test_disabling_it_makes_no_call(self, runtime: Runtime) -> None:
        runtime.config.tui.suggest_next = False
        called = False

        def suggester():  # type: ignore[no-untyped-def]
            async def run(task: str, answer: str, files: list[str]) -> str:
                nonlocal called
                called = True
                return "nope"

            return run

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            runtime.suggester = suggester  # type: ignore[method-assign]
            await app._render(
                ev.TurnComplete("s", "done", 1, 10, 5, 1.0, 1, 100, True, files_changed=[])
            )
            await pilot.pause()
            await pilot.pause()

            assert not called
            assert app.prompt.suggestion == ""


class TestTheGreetingHoldsStill:
    async def test_clearing_a_suggestion_restores_the_same_greeting(
        self, runtime: Runtime
    ) -> None:
        """opening() picks at random, so re-deriving it on every clear made the
        placeholder change wording after each turn for no reason."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app.prompt.placeholder

            for _ in range(5):
                app.prompt.suggest("run the tests")
                app.prompt.suggest("")
                assert app.prompt.placeholder == original


class TestItDoesNotKillTheEventLoop:
    """The suggestion worker is `exclusive`, and Textual's `exclusive` cancels every
    worker in the same *group* on the same node. Workers default to the group
    "default" -- which is where `consume_events` lives. Unscoped, the first completed
    turn cancelled the session event loop: the next prompt was sent and nothing ever
    rendered again."""

    async def test_consume_events_survives_a_suggestion(self, runtime: Runtime) -> None:
        """The behavioural half: the decorator metadata could be right and the wiring
        still wrong, so this checks the worker is actually still running."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert any(w.name == "consume_events" for w in app.workers)

            app._suggest_next("an answer", [])
            await pilot.pause()
            await pilot.pause()

            running = {w.name for w in app.workers if w.state.name == "RUNNING"}
            assert "consume_events" in running, (
                "the session event loop was cancelled by the suggestion worker"
            )

    async def test_events_still_render_after_a_turn_completes(
        self, runtime: Runtime
    ) -> None:
        """End to end: a second turn's events must still reach the transcript."""
        from ramp.tui.widgets import AssistantMessage

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.TurnComplete("s", "done", 1, 10, 5, 1.0, 1, 100, True, files_changed=[])
            )
            await pilot.pause()

            assert app.actor is not None
            await app.actor.publish(ev.TextDeltaEvent("a second turn speaking"))
            for _ in range(20):
                await pilot.pause()
                text = "".join(
                    w.source for w in app.query(AssistantMessage)
                )
                if "a second turn speaking" in text:
                    return
            raise AssertionError("the event never rendered; the consumer is dead")


class TestGhostTextIsHonest:
    """Two kinds of ghost text; only one accepts on tab, and only that one says so."""

    async def test_the_greeting_never_claims_tab(self, runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert "tab" not in app.prompt.placeholder
            # And tab on the greeting is a harmless no-op, not an accept.
            await pilot.press("tab")
            await pilot.pause()
            assert app.prompt.text == ""

    async def test_a_real_suggestion_claims_tab_and_delivers(self, runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("fix the failing test in test_api.py")
            assert "tab accepts" in app.prompt.placeholder
            await pilot.press("tab")
            await pilot.pause()
            # The hint is presentation; what lands in the box is the clean suggestion.
            assert app.prompt.text == "fix the failing test in test_api.py"

    async def test_clearing_restores_the_greeting_without_the_hint(self, runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.suggest("something")
            app.prompt.suggest("")
            assert "tab" not in app.prompt.placeholder
            assert app.prompt.placeholder == app.prompt.greeting
