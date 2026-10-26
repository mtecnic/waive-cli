"""Work the loop does per iteration that it does not need to do.

Each of these was measured, not guessed. They are asserted as counts rather than as
timings so they stay meaningful on a loaded machine.
"""

from __future__ import annotations

from pathlib import Path

from ramp.agent.compaction import PREFIX_GROWTH, CompactionEngine
from ramp.session.budget import Budget
from ramp.session.message import Message, Role


def history(n: int, start: int = 0) -> list[Message]:
    return [
        Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
        for i in range(start, start + n)
    ]


def under_pressure(fraction: float = 0.9) -> Budget:
    return Budget(window=10_000, reserve=0, parts={"conversation": int(10_000 * fraction)})


class TestThePrefixIsNotResummarisedEveryIteration:
    async def test_a_growing_transcript_summarises_once_not_per_iteration(self) -> None:
        """The guard was "have these ids been covered", which can never be true: the
        candidate set is everything but the recent tail, so it grows every iteration.
        A full-prefix completion was started on every one of them."""
        calls = 0

        async def summarise(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        messages = history(40)
        for _ in range(20):
            messages = messages + history(2, start=len(messages))
            engine.schedule_prefix_summary(messages, under_pressure())
            await _settle(engine)

        # 20 iterations x 2 messages = 40 new, refreshed every PREFIX_GROWTH, plus the
        # first. Four, against twenty before -- and the twenty were mostly cancelled
        # unfinished by `run_turn`'s `finally`.
        expected = 1 + (20 * 2) // PREFIX_GROWTH
        assert calls == expected, f"{calls} summarisations across 20 iterations"
        assert calls < 20

    async def test_enough_growth_does_trigger_a_refresh(self) -> None:
        """Gating must not mean never: a prefix that has genuinely moved on is re-read."""
        calls = 0

        async def summarise(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        messages = history(40)
        engine.schedule_prefix_summary(messages, under_pressure())
        await _settle(engine)
        first = calls

        messages = messages + history(PREFIX_GROWTH * 2, start=len(messages))
        engine.schedule_prefix_summary(messages, under_pressure())
        await _settle(engine)

        assert first == 1
        assert calls == 2, "a prefix that grew past the threshold should be re-read"

    async def test_a_roomy_window_does_not_pre_summarise_at_all(self) -> None:
        """Below the pressure floor compaction is far off, and any summary produced now
        will have been superseded several times before it is wanted."""
        calls = 0

        async def summarise(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        roomy = Budget(window=1_000_000, reserve=0, parts={"conversation": 5_000})
        engine.schedule_prefix_summary(history(60), roomy)
        await _settle(engine)

        assert calls == 0

    async def test_without_a_budget_it_still_works(self) -> None:
        """The parameter is optional; existing callers must not change behaviour."""
        calls = 0

        async def summarise(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        engine.schedule_prefix_summary(history(40))
        await _settle(engine)

        assert calls == 1


class TestCompactionUsesAPrefixStillBeingWritten:
    async def test_pass_two_folds_only_the_tail_onto_an_in_flight_pass_one(self) -> None:
        """Ignored, the running summary lands after compaction and is thrown away, and
        compaction re-summarises the whole prefix itself."""
        import asyncio

        release = asyncio.Event()
        payloads: list[str] = []

        async def summarise(_instructions: str, payload: str) -> str:
            payloads.append(payload)
            if len(payloads) == 1:
                await release.wait()  # pass 1 is still being written
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        messages = history(40)
        engine.schedule_prefix_summary(messages, under_pressure())
        await asyncio.sleep(0)
        asyncio.get_running_loop().call_soon(release.set)

        messages = messages + history(4, start=len(messages))
        outcome = await engine.compact(messages)

        assert outcome.performed
        assert len(payloads) == 2
        # The second call is the fold onto pass 1's summary, not the prefix again.
        assert payloads[1].startswith("Summary of the session so far")
        assert "user: m0\n" not in payloads[1]


async def _settle(engine: CompactionEngine) -> None:
    import asyncio

    task = engine._background
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


class TestStreamedMarkdownIsNotRebuiltPerToken:
    """`Markdown.update` re-parses the source and rebuilds its widget tree, so calling it
    once per delta is O(n^2) in the reply length. The symptom was not a stall: the
    actor's bounded event queue drops deltas when the consumer falls behind, so text went
    *missing* from the transcript."""

    async def test_a_burst_of_tokens_renders_once(self) -> None:
        from ramp.tui.widgets import AssistantMessage

        widget = AssistantMessage()
        renders = 0

        async def counted(source: str) -> None:
            nonlocal renders
            renders += 1

        widget.update = counted  # type: ignore[method-assign]
        for _ in range(200):
            await widget.add_text("token ")

        assert renders <= 2, f"{renders} re-renders for 200 tokens"
        assert widget.source == "token " * 200, "no text may be lost"

    async def test_a_newline_renders_immediately(self) -> None:
        """A finished paragraph should not wait out the interval."""
        from ramp.tui.widgets import AssistantMessage

        widget = AssistantMessage()
        renders = 0

        async def counted(source: str) -> None:
            nonlocal renders
            renders += 1

        widget.update = counted  # type: ignore[method-assign]
        await widget.add_text("a line\n")
        await widget.add_text("another\n")

        assert renders == 2

    async def test_flush_renders_what_the_interval_held_back(self) -> None:
        """Otherwise the last few tokens of every reply are never drawn."""
        from ramp.tui.widgets import AssistantMessage

        widget = AssistantMessage()
        rendered: list[str] = []

        async def capture(source: str) -> None:
            rendered.append(source)

        widget.update = capture  # type: ignore[method-assign]
        await widget.add_text("first")
        await widget.add_text(" and the tail")
        await widget.flush()

        assert rendered[-1] == "first and the tail"


class TestASummaryPointsAtTheScratchDirectory:
    """One long turn re-read files 103 times, and 98 of those followed a summary that
    had dropped the earlier read. The system prompt says to keep notes in scratch; the
    summary is where the loss lands, so that is where it is said again."""

    def test_the_summary_names_the_scratch_directory(self, tmp_path: Path) -> None:
        from ramp.agent.compaction import summary_message

        text = summary_message("**Goal:** build it", tmp_path).content
        assert str(tmp_path) in text and "keep working notes there" in text
        assert text.rstrip().endswith("[End of summary. Continue from here.]")
        assert "scratch" not in summary_message("**Goal:** build it").content, "no directory, no claim"

    def test_it_says_nothing_about_a_limit(self, tmp_path: Path) -> None:
        """Told a limit was near, the model stopped and tidied up; the reminder speaks
        about notes, never about rounds, iterations or what is left of a budget."""
        import re

        from ramp.agent.compaction import summary_message

        text = summary_message("x", tmp_path).content
        assert not re.search(r"(iteration|round)s?\s+(left|remaining)|\d+\s+of\s+\d+", text, re.I)

    async def test_the_loop_stores_it_with_the_sessions_scratch(self, harness, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        from ramp.agent.compaction import CompactionOutcome, CompactionTrigger
        from ramp.session.budget import Budget
        from tests.scripted import ScriptedProvider

        store, build, _ = harness
        loop = build(ScriptedProvider())
        scratch = tmp_path / "scratch" / "s1"
        scratch.mkdir(parents=True)
        loop.tool_context.scratch_dir = scratch

        async def compact(history, trigger):  # type: ignore[no-untyped-def]
            return CompactionOutcome(performed=True, messages_before=12, messages_after=2, summary="**Goal:** ship")

        engine = CompactionEngine(summarizer=lambda i, p: None, threshold=0.85)  # type: ignore[arg-type,return-value]
        engine.compact = compact  # type: ignore[method-assign]
        loop.compaction = engine

        class Actor:
            session_id = "s1"

            async def publish(self, event) -> None:  # type: ignore[no-untyped-def]
                pass

        await store.create_session(session_id="s1")
        assert await loop._maybe_compact(
            Actor(), "s1", [], Budget(window=1000), trigger=CompactionTrigger.OVERFLOW  # type: ignore[arg-type]
        )
        (summary,) = [m for m in await store.get_messages("s1") if m.synthetic]
        assert str(scratch) in summary.content


class TestASummaryFitsTheSummariser:
    """Measured, main can run a 262,144-token window while the summariser is a
    65,536-token box, and the whole-transcript path sent everything older than the kept
    tail in one request. A transcript too big for the summariser now goes through it in
    pieces -- a summary of the first, the rest folded in -- and nothing is cut."""

    @staticmethod
    def big(n: int) -> list[Message]:
        return [
            Message(role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}:" + "word " * 400, id=i + 1)
            for i in range(n)
        ]

    def test_pieces_fit_and_keep_order(self) -> None:
        from ramp.agent.compaction import _pieces, render_transcript
        from ramp.session.context import estimate_tokens

        messages = self.big(30)
        pieces = _pieces(messages, 3_000, summary_room=500)
        assert len(pieces) > 1
        assert [m for p in pieces for m in p] == messages, "in order, none dropped"
        assert all(estimate_tokens(render_transcript(p)) <= 2_500 for p in pieces)
        assert _pieces(messages, None, summary_room=500) == [messages]

    def test_a_message_bigger_than_the_room_is_passed_on_alone(self) -> None:
        from ramp.agent.compaction import _pieces

        huge = Message(role=Role.USER, content="x " * 20_000, id=1)
        assert _pieces([huge, *self.big(2)], 1_000, summary_room=100)[0] == [huge]

    async def test_compaction_never_sends_more_than_the_summariser_takes(self) -> None:
        from ramp.agent.compaction import SUMMARY_PROMPT, UPDATE_PROMPT, CompactionTrigger
        from ramp.session.context import estimate_tokens

        seen: list[tuple[str, int, str]] = []

        async def summarise(instructions: str, payload: str) -> str:
            kind = "summary" if instructions == SUMMARY_PROMPT else "update" if instructions == UPDATE_PROMPT else "?"
            seen.append((kind, estimate_tokens(payload), payload))
            return "**Goal:** " + "running summary. " * 40

        async def limit() -> int:
            return 4_000

        engine = CompactionEngine(summarizer=summarise, threshold=0.85, input_limit=limit)
        messages = self.big(60)
        outcome = await engine.compact(messages, CompactionTrigger.OVERFLOW)
        assert outcome.performed
        assert len(seen) > 1 and seen[0][0] == "summary" and {k for k, _, _ in seen[1:]} == {"update"}
        assert max(size for _, size, _ in seen) <= 4_000 + 500, "every request fits, trailer aside"
        folded = "".join(p for _, _, p in seen)
        older = [m for m in messages if m.id in set(outcome.hidden_ids)]  # what was summarised away
        assert all(f"m{m.id - 1}:" in folded for m in older), "every summarised message was read"

    async def test_without_a_limit_it_is_one_request_as_before(self) -> None:
        from ramp.agent.compaction import CompactionTrigger

        calls = 0

        async def summarise(_i: str, _p: str) -> str:
            nonlocal calls
            calls += 1
            return "**Goal:** " + "summary. " * 40

        await CompactionEngine(summarizer=summarise, threshold=0.85).compact(self.big(60), CompactionTrigger.OVERFLOW)
        assert calls == 1
