"""What one long, successful run exposed.

Session `d3acf488` built a game's M3 milestone from three human messages: 338 model
iterations, 48 minutes of work, 3,527 lines with a 3.4:1 test ratio, typecheck clean and
192 tests green. Reading its log line by line turned up six defects, one of which caps
how long any session can run at all.
"""

from __future__ import annotations

import pytest

from ramp.terminal.foreground import CommandResult
from ramp.terminal.timing import TimingCache, command_kind
from tests.scripted import ScriptedProvider, run_turn, text_turn


class TestCompactionCanActuallySummarise:
    """The tail of the M3 run repeats, six times:

        compaction needed but not performed: the summariser returned nothing

    Reproduced against that transcript: 105,735 chars in, and with thinking on the model
    spent 7,731 characters reasoning and emitted a zero-character summary -- the whole
    token budget gone before a word of output. With thinking off, 4,252 characters of
    summary. Third instance of this trap in ramp, after vision turns and the suggester.
    """

    async def test_the_request_disables_thinking(self, workspace, isolated_home) -> None:  # type: ignore[no-untyped-def]
        """Asserted on the request that actually goes out, because that is the property
        which silently regressed twice before."""
        from ramp.cli.runtime import Runtime
        from ramp.provider.endpoint import Endpoint
        from ramp.provider.registry import ResolvedModel
        from ramp.provider.stream import Completion

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        sent = []
        try:
            endpoint = Endpoint("test", "http://test.lan")

            async def capture(request):  # type: ignore[no-untyped-def]
                sent.append(request)
                return Completion(text="a summary")

            endpoint.complete_nonstreaming = capture  # type: ignore[method-assign]
            resolved = ResolvedModel(
                provider="test",
                model_id="test",
                endpoint=endpoint,
                context_window=100_000,
                context_window_measured=False,
            )

            async def one_endpoint(_ref=None, *, role="main"):  # type: ignore[no-untyped-def]
                return resolved

            runtime.providers.resolve = one_endpoint  # type: ignore[method-assign]
            await runtime._build_compaction().summarizer(
                "summarise", "user: hello\nassistant: hi"
            )
        finally:
            await runtime.aclose()

        assert sent, "the summariser never called the endpoint"
        assert sent[0].extra["chat_template_kwargs"] == {"enable_thinking": False}

    def test_the_budget_fits_a_real_summary(self) -> None:
        """A long transcript summarises to ~1,100 tokens; at 2,000 a big one clipped."""
        from ramp.cli.runtime import COMPACTION_TOKENS

        assert COMPACTION_TOKENS >= 4000


class TestWrappedCommandsAreNotTheCommand:
    """`timeout 60 npx vitest run …` bucketed as `timeout` -- 30 of 186 commands in the
    M3 run, because the model has adopted the pattern. That is *why* its vitest run never
    accumulated three samples and died at the default timeout."""

    @pytest.mark.parametrize(
        "command,kind",
        [
            ("timeout 60 npx vitest run src/test/x.ts", "npx-vitest"),
            ("cd /x && timeout 120 npm run typecheck", "npm-typecheck"),
            ("timeout -k 5 30 pytest -q", "pytest"),
            ("timeout 30s make test", "make-test"),
            ("nohup npx vite --port 5173", "npx-vite"),
            ("env NODE_ENV=test npx jest", "npx-jest"),
        ],
    )
    def test_the_wrapper_is_skipped(self, command: str, kind: str) -> None:
        assert command_kind(command) == kind

    def test_a_command_that_merely_takes_a_number_is_untouched(self) -> None:
        """`sleep 30` is not a wrapper, and treating it as one would bucket it as `30`."""
        assert command_kind("sleep 30") == "sleep"


class TestASearchThatFindsNothing:
    """grep exits 1 for "no matches". Ramp called that a tool error, and under `hybrid`
    reasoning every error buys the next step a full round of thinking about what went
    wrong -- twice in the M3 run, for nothing."""

    def _result(self, command: str, exit_code: int, stdout: str = "", stderr: str = "") -> CommandResult:
        return CommandResult(
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=10.0,
        )

    def test_an_empty_grep_is_a_result(self) -> None:
        result = self._result("grep -rn nothing src/", 1)

        assert result.found_nothing
        assert result.ok
        assert result.render() == "no matches"

    def test_a_real_grep_error_is_still_an_error(self) -> None:
        """Exit 2 means grep itself failed -- a bad flag, an unreadable file."""
        result = self._result("grep --bogus x f", 2, stderr="unrecognized option")

        assert not result.found_nothing
        assert not result.ok

    def test_grep_that_matched_is_unaffected(self) -> None:
        assert self._result("grep x f", 0, stdout="x\n").ok

    def test_every_other_program_keeps_the_shell_contract(self) -> None:
        """Narrow on purpose. `false` exits 1 and means what it says."""
        assert not self._result("false", 1).found_nothing
        assert not self._result("npm run build", 1).found_nothing


class TestACutOffToolCall:
    """An 8,356-character `write_file` arrived clipped mid-expression with
    `finish_reason: stop`, so the model was told only that its JSON was invalid and
    reissued the same oversized call."""

    def _detail(self, raw: str, truncated: bool = False) -> str:
        from ramp.provider.stream import _finalise_call, _PartialCall

        call = _finalise_call(
            _PartialCall(index=0, id="c1", name="write_file", args=[raw]),
            truncated=truncated,
        )
        assert call.error is not None
        return call.error.detail

    def test_an_unterminated_string_is_read_as_truncation(self) -> None:
        detail = self._detail('{"path": "a.ts", "content": "const x = 1')

        assert "cut off" in detail
        assert "in parts" in detail, "it must say what to do instead"

    def test_genuinely_malformed_json_keeps_the_old_message(self) -> None:
        detail = self._detail("{not json at all}")

        assert "not valid JSON" in detail

    def test_the_reported_finish_reason_still_counts(self) -> None:
        detail = self._detail('{"path": ', truncated=True)

        assert "cut off" in detail


class TestACommandThatOnlyEverTimesOut:
    """Killed runs are kept out of the samples -- their elapsed time is the timeout, not
    the work. But discarding them outright meant a command that only ever timed out never
    accumulated a sample, so its ceiling could never rise off the default."""

    def test_two_kills_raise_the_ceiling(self) -> None:
        cache = TimingCache()
        cache.load([])
        for _ in range(2):
            cache.observe("npx vitest run x", 120_000, completed=False)

        assert cache.timeout_for("npx vitest run x", 120, ceiling=600) > 120

    def test_one_kill_is_not_yet_evidence(self) -> None:
        cache = TimingCache()
        cache.load([])
        cache.observe("npx vitest run x", 120_000, completed=False)

        assert cache.timeout_for("npx vitest run x", 120, ceiling=600) == 120

    def test_a_kill_never_becomes_a_duration(self) -> None:
        """The original bug: feeding the timeout back as if it were how long the work
        took teaches ramp to wait ever longer for something that hung."""
        cache = TimingCache()
        cache.load([("npx vitest run x", 120_000, False)] * 5 + [("npx vitest run x", 8_000, True)] * 3)

        # Three clean runs at 8s must win over five kills at 120s.
        assert cache.timeout_for("npx vitest run x", 10, ceiling=600) == pytest.approx(20.0)

    def test_the_ceiling_still_binds(self) -> None:
        cache = TimingCache()
        cache.load([("npx vitest run x", 600_000, False)] * 4)

        assert cache.timeout_for("npx vitest run x", 120, ceiling=300) == 300


class TestTheFanOutIsAccepted:
    """The model asked for nine parallel investigations -- one per subsystem, exactly what
    the delegation prompt now asks for -- and lost a round to a refusal."""

    def test_more_goals_than_concurrency_are_allowed(self) -> None:
        from ramp.tool.builtin.delegate import MAX_TASKS

        assert MAX_TASKS >= 9, "nine is what it actually asked for"

    async def test_they_run_at_the_configured_concurrency(self) -> None:
        import asyncio

        from ramp.agent.delegation import DelegationTask, Delegator, SubagentOutcome

        running = 0
        peak = 0

        async def runner(task: DelegationTask) -> SubagentOutcome:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return SubagentOutcome(summary=task.goal, files_changed=[], diff="", workdir="")

        results = await Delegator(runner=runner, max_concurrent=3).delegate_all(
            [DelegationTask(goal=f"q{i}") for i in range(9)]
        )

        assert len(results) == 9, "every question is answered"
        assert peak <= 3, "but never more than three at once"


class TestTheSummariserSurvivesATranscriptBiggerThanItself:
    """A real session logged 273 identical failures in 52 minutes, one every six seconds:

        [context_overflow] (lan2) maximum context length is 65536 tokens. However, you
        requested 4000 output tokens and your prompt contains at least 61537 input
        tokens, for a total of at least 65537 tokens.

    Over by exactly one token, forever. Three separate defects lined up: the summariser
    was never budgeted against its own window, `mechanical` had been ranked onto the
    smallest endpoint on purpose, and a failure re-queued byte-identical work every turn.
    """

    def test_the_budget_reserves_room_for_the_output(self) -> None:
        from ramp.cli.runtime import CHARS_PER_TOKEN, COMPACTION_TOKENS, _summary_budget

        budget = _summary_budget(65536)
        assert budget > 0
        # Whatever the char estimate, the token cost must leave room for the answer.
        assert budget / CHARS_PER_TOKEN + COMPACTION_TOKENS < 65536

    def test_a_tiny_window_yields_no_budget_rather_than_a_negative_one(self) -> None:
        from ramp.cli.runtime import _summary_budget

        assert _summary_budget(1000) == 0

    def test_an_oversized_transcript_is_trimmed_to_fit(self) -> None:
        from ramp.cli.runtime import _fit

        messages = [{"role": "system", "content": "summarise this"},
                    {"role": "user", "content": "x" * 500_000}]
        out = _fit(messages, 10_000)

        assert sum(len(m["content"]) for m in out) <= 10_000
        assert out[0]["content"] == "summarise this", "only the biggest is trimmed"

    def test_trimming_keeps_both_ends(self) -> None:
        """The start of a session sets up what the end resolves; cutting either loses
        the thread a summary exists to preserve."""
        from ramp.cli.runtime import _fit

        body = "HEAD" + ("m" * 100_000) + "TAIL"
        out = _fit([{"role": "user", "content": body}], 5_000)

        assert out[0]["content"].startswith("HEAD")
        assert out[0]["content"].endswith("TAIL")
        assert "elided" in out[0]["content"]

    def test_a_transcript_that_fits_is_untouched(self) -> None:
        from ramp.cli.runtime import _fit

        messages = [{"role": "user", "content": "short"}]
        assert _fit(messages, 10_000) == messages

    async def test_a_failed_prefix_is_not_retried_with_the_same_messages(self) -> None:
        """The retry storm. `_prefix_covers` is only set on success, so nothing stopped
        the next turn re-queueing identical work that could not possibly succeed."""
        from ramp.agent.compaction import CompactionEngine
        from ramp.session.message import Message, Role

        attempts = 0

        async def always_fails(_instructions: str, _payload: str) -> str:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("context_overflow")

        engine = CompactionEngine(summarizer=always_fails, threshold=0.85)
        messages = [
            Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
            for i in range(40)
        ]

        await _settle(engine, messages)
        first = attempts

        await _settle(engine, messages)

        assert first == 1, "it should have tried once"
        assert attempts == 1, f"identical work was re-queued ({attempts} attempts)"

    async def test_new_messages_do_make_it_try_again(self) -> None:
        """Refusing to retry must not mean refusing forever -- a grown transcript is a
        different input and deserves a fresh attempt."""
        from ramp.agent.compaction import CompactionEngine
        from ramp.session.message import Message, Role

        attempts = 0

        async def always_fails(_instructions: str, _payload: str) -> str:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("boom")

        engine = CompactionEngine(summarizer=always_fails, threshold=0.85)
        base = [
            Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
            for i in range(40)
        ]

        await _settle(engine, base)
        # One new message is NOT enough any more -- deliberately. A failure with +1
        # message reproduces an overflow-class failure identically (the input is the
        # thing that does not fit), and the old equality guard let the ~2 messages
        # every iteration appends defeat it: one full-prefix attempt per iteration,
        # the 273-attempt storm. Retry now requires PREFIX_GROWTH genuinely new
        # messages -- a bounded, different input.
        from ramp.agent.compaction import PREFIX_GROWTH

        barely = [*base, Message(id=99, role=Role.USER, content="new")]
        await _settle(engine, barely)
        attempts_after_one = attempts

        grown = [
            *base,
            *(
                Message(id=100 + i, role=Role.USER, content=f"new {i}")
                for i in range(PREFIX_GROWTH)
            ),
        ]
        await _settle(engine, grown)

        assert attempts_after_one == 1, "one new message must NOT retry"
        assert attempts > attempts_after_one, "PREFIX_GROWTH new messages must retry"


async def _settle(engine: object, messages: list) -> None:
    """Schedule a prefix summary and wait for it, rather than cancelling it.

    `cancel_background` kills the task before the event loop has ever run it, so a test
    built on it observes zero attempts and proves nothing.
    """
    import asyncio

    engine.schedule_prefix_summary(messages)  # type: ignore[attr-defined]
    task = engine._background  # type: ignore[attr-defined]
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


class TestCompactionSaysWhyAndLeavesATrace:
    """Two gaps the 273-failure incident exposed.

    Compaction ran the same gentle trim whether the window was merely filling or the
    request had already been refused, and it left no record at all -- a summariser that
    silently returned nothing did so for an entire session with only a log warning.
    """

    def test_a_request_that_does_not_fit_is_overflow(self) -> None:
        from ramp.agent.compaction import CompactionEngine, CompactionTrigger
        from ramp.session.budget import Budget

        tight = Budget(window=1000, reserve=500, parts={"conversation": 900})
        assert not tight.fits()
        assert CompactionEngine.trigger_for(tight, 0.85) is CompactionTrigger.OVERFLOW

    def test_a_filling_window_is_only_pressure(self) -> None:
        from ramp.agent.compaction import CompactionEngine, CompactionTrigger
        from ramp.session.budget import Budget

        roomy = Budget(window=100_000, reserve=2048, parts={"conversation": 90_000})
        assert roomy.fits()
        assert CompactionEngine.trigger_for(roomy, 0.85) is CompactionTrigger.PRESSURE

    async def test_overflow_keeps_less_than_pressure(self) -> None:
        """The ordinary tail is sized for continuity, and continuity is worth nothing in
        a request that cannot be sent."""
        from ramp.agent.compaction import CompactionEngine, CompactionTrigger
        from ramp.session.message import Message, Role

        async def summarise(_instructions: str, _payload: str) -> str:
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85)
        messages = [
            Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
            for i in range(40)
        ]

        gentle = await engine.compact(messages, CompactionTrigger.PRESSURE)
        engine._prefix_summary, engine._prefix_covers = "", set()
        hard = await engine.compact(messages, CompactionTrigger.OVERFLOW)

        assert gentle.performed and hard.performed
        assert len(hard.hidden_ids) > len(gentle.hidden_ids)
        assert hard.messages_after < gentle.messages_after

    async def test_aggressive_compaction_still_leaves_the_current_exchange(self) -> None:
        from ramp.agent.compaction import MIN_KEEP_RECENT, CompactionEngine, CompactionTrigger
        from ramp.session.message import Message, Role

        async def summarise(_instructions: str, _payload: str) -> str:
            return "**Goal:** " + "test summary content. " * 40

        engine = CompactionEngine(summarizer=summarise, threshold=0.85, keep_recent=4)
        messages = [
            Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
            for i in range(30)
        ]
        outcome = await engine.compact(messages, CompactionTrigger.OVERFLOW)

        assert outcome.messages_after >= MIN_KEEP_RECENT + 1


class TestTheCompactionRecordSurvivesACrash:
    async def test_an_interrupted_run_stays_visibly_open(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The row is written first and finished last, so a kill mid-compaction leaves a
        detectable orphan rather than a completion that never happened."""
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(workdir=str(tmp_path), session_id="s1")
            run_id = await store.begin_compaction("s1", "overflow")

            assert await store.interrupted_compactions("s1") == [run_id]

            await store.finish_compaction(run_id, model="lan/m", max_tokens=4000)
            assert await store.interrupted_compactions("s1") == []
        finally:
            await store.close()

    async def test_the_summarising_call_is_recorded(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Which model, how much room, and whether it was allowed to think -- the three
        facts that turned out to matter when summaries came back empty."""
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(workdir=str(tmp_path), session_id="s1")
            run_id = await store.begin_compaction("s1", "pressure")
            await store.finish_compaction(
                run_id, model="lan2/small", max_tokens=4000, thinking=False,
                messages_before=40, messages_after=9, summary_chars=1200,
            )
            cursor = await store.db.execute(
                "SELECT trigger, model, max_tokens, thinking, summary_chars, error "
                "FROM compaction_runs WHERE id = ?", (run_id,)
            )
            row = await cursor.fetchone()
        finally:
            await store.close()

        assert row[0] == "pressure"
        assert row[1] == "lan2/small"
        assert row[2] == 4000
        assert row[3] == 0, "thinking off is recorded, not merely absent"
        assert row[4] == 1200
        assert row[5] is None

    async def test_a_failed_attempt_records_why(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(workdir=str(tmp_path), session_id="s1")
            run_id = await store.begin_compaction("s1", "overflow")
            await store.finish_compaction(run_id, error="the summariser returned nothing")
            cursor = await store.db.execute(
                "SELECT finished_at, error FROM compaction_runs WHERE id = ?", (run_id,)
            )
            row = await cursor.fetchone()
        finally:
            await store.close()

        assert row[0] is not None, "a failure closes the record"
        assert "returned nothing" in row[1]
        assert await _reopened_sees_no_orphan(tmp_path)


async def _reopened_sees_no_orphan(tmp_path) -> bool:  # type: ignore[no-untyped-def]
    """A closed record must not read as interrupted after a reopen."""
    from ramp.session.store import SessionStore

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        return await store.interrupted_compactions("s1") == []
    finally:
        await store.close()


class TestTrimPersists:
    """A trim is paid once and admitted to — not re-paid silently every iteration.

    The recorded failure: a read-only subagent (which also had no compaction engine)
    climbed 102%→123% of its window, dropping the same three messages from every
    request while the model was told nothing.
    """

    async def test_trimmed_rows_are_hidden_flagged_and_marked(  # type: ignore[no-untyped-def]
        self, harness, monkeypatch
    ) -> None:
        from ramp.agent import loop as loop_module
        from ramp.session.store import TRIMMED_FLAG

        store, build, _workspace = harness
        loop = build(ScriptedProvider(text_turn("done")))

        # First measure reports "does not fit", later ones fit -- so the trim block
        # runs exactly once with real history.
        class FakeUsage:
            used = 100
            window = 1000
            measured = True

            @property
            def parts(self) -> dict:
                return {}

            def __init__(self, fits: bool) -> None:
                self._fits = fits

            def fits(self) -> bool:
                return self._fits

            def over(self, _threshold: float) -> bool:
                return False

            def describe(self) -> str:
                return "fake"

        measures = {"n": 0}

        async def fake_measure(history, system, resolved, note=""):
            measures["n"] += 1
            return FakeUsage(fits=measures["n"] > 1)

        monkeypatch.setattr(loop, "_measure", fake_measure)

        dropped_count = {"n": 0}

        def fake_trim(messages, budget, *, keep_recent=4):
            dropped = [m for m in messages if m.id is not None][:2]
            dropped_count["n"] = len(dropped)
            kept = [m for m in messages if m not in dropped]
            return kept, dropped

        monkeypatch.setattr(loop_module.budgeting, "trim_to_fit", fake_trim)

        await run_turn(store, loop, "continue")
        assert dropped_count["n"] >= 1, "the fake trim must have dropped something"

        rows = await store.get_messages("s1", limit=200)
        markers = [m for m in rows if "dropped to fit the context window" in m.content]
        assert markers, "the trim must leave a stored marker"
        cursor = await store.db.execute(
            "SELECT COUNT(*) FROM message_flags WHERE flag = ?", (TRIMMED_FLAG,)
        )
        assert (await cursor.fetchone())[0] == dropped_count["n"], "every dropped row flagged"
        hidden = await store.db.execute(
            "SELECT COUNT(*) FROM messages WHERE hidden = 1"
        )
        assert (await hidden.fetchone())[0] >= dropped_count["n"], "dropped rows are hidden"


class TestSubagentsGetCompaction:
    async def test_read_only_subagents_have_a_compaction_engine(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The old condition gave compaction only to writing subagents; explorers
        overflow fastest and had none."""
        import inspect

        from ramp.cli import runtime as runtime_module

        # The loop construction moved into its own seam (2026-09-01); the lesson
        # rides with it.
        source = inspect.getsource(runtime_module.Runtime._subagent_loop)
        assert "if tree is not None else None" not in source
        assert "self._build_compaction()" in source


class TestStartupDoesNotWaitForMcp:
    """A dead MCP server must not hold the TUI black.

    Measured before the fix: 30.2s of a 30.4s startup was one unavailable server's
    initialize timeout — awaited serially inside Runtime.create despite connect_all's
    own docstring calling MCP "an optional extension, not a startup dependency".
    """

    async def test_create_returns_before_mcp_connects(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import asyncio
        import time

        from ramp.cli.runtime import Runtime
        from ramp.mcp import registry as mcp_registry

        started = asyncio.Event()

        async def hanging_connect_all(self, configs):
            started.set()
            await asyncio.sleep(3600)  # a server that never answers
            return {}

        monkeypatch.setattr(mcp_registry.MCPManager, "connect_all", hanging_connect_all)

        t0 = time.monotonic()
        runtime = await Runtime.create(workdir=tmp_path)
        create_seconds = time.monotonic() - t0
        try:
            assert create_seconds < 5, f"create blocked {create_seconds:.1f}s on MCP"
            assert runtime._mcp_task is not None
        finally:
            await runtime.aclose()  # must cancel the hanging connect promptly
        assert runtime._mcp_task.done(), "aclose settles the background connect"
