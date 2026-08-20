"""The per-turn iteration budget, and the notes that make it visible.

Three turns of one ten-hour session hit the 50-iteration ceiling and stopped mid-edit.
The user restarted each by typing "continue" -- which is the whole feature, done by
hand. Nothing had ever told the model a ceiling existed, so it spent its last rounds
re-navigating a browser rather than finishing.
"""

from __future__ import annotations

from ramp.agent import notes
from ramp.session import events as ev
from ramp.tool.builtin.todo import TodoList, TodoState
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn


def _reads(count: int) -> list[object]:
    """Distinct calls, so the doom detector does not stop the turn first."""
    return [tool_turn((f"c{i}", "read_file", {"path": f"f{i}.txt"})) for i in range(count)]


class TestEarningMoreIterations:
    async def test_a_model_that_asks_gets_another_block(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *_reads(2),
            text_turn("CONTINUE: still wiring up the parser"),
            *_reads(1),
            text_turn("Done."),
        )

        events = await run_turn(store, build(provider, max_iterations=2), "build it")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "Done."
        assert not complete.hit_iteration_limit
        assert complete.iterations == 4, "two blocks of two"

    async def test_the_reason_reaches_the_user(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A grant the user cannot see is a runaway. Each one is announced."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *_reads(1),
            text_turn("CONTINUE: the tests have not run yet"),
            text_turn("Finished."),
        )

        events = await run_turn(store, build(provider, max_iterations=1), "go")

        said = " ".join(e.text for e in events if isinstance(e, ev.StatusEvent))
        assert "the tests have not run yet" in said

    async def test_a_model_that_does_not_ask_stops(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The gate is the model's to open. Silence means stop, as before."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *_reads(1), text_turn("I got about halfway and here is where I stopped.")
        )

        events = await run_turn(store, build(provider, max_iterations=1), "go")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit
        assert complete.text == "I got about halfway and here is where I stopped.", (
            "the model's own summary beats ramp's canned one"
        )

    async def test_the_extension_does_not_leak_into_the_next_turn(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The budget is per turn. Writing `self.max_iterations` would raise the ceiling
        for the rest of the session, which is not what anyone agreed to."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *_reads(1),
            text_turn("CONTINUE: one more thing"),
            text_turn("Done."),
            # Second turn: one round, then the gate again.
            *_reads(1),
            text_turn("Stopping here."),
        )
        loop = build(provider, max_iterations=1)

        await run_turn(store, loop, "first")
        events = await run_turn(store, loop, "second", session_id="s2")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit, "the budget reset to 1"

    async def test_the_cap_holds(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *_reads(1),
            text_turn("CONTINUE: more please"),
            *_reads(1),
            text_turn("CONTINUE: even more"),
        )

        events = await run_turn(
            store, build(provider, max_iterations=1, max_extensions=1), "go"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit

    async def test_an_unattended_run_does_not_extend_itself(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Cron and evals stay bounded and reproducible."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(1), text_turn("CONTINUE: please"))

        events = await run_turn(
            store, build(provider, max_iterations=1, auto_extend=False), "go"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit
        assert provider.turns == 1, "it did not even ask"


class TestTheNote:
    def test_nothing_to_say_is_no_message_at_all(self) -> None:
        """A note on every request would change the tail of every prompt."""
        assert notes.render(None, iterations=1, budget=50) == ""
        assert notes.append([{"role": "user", "content": "hi"}], "") == [
            {"role": "user", "content": "hi"}
        ]

    def test_the_task_list_comes_back(self) -> None:
        """The reason the list went stale: after one `todo` call the model never saw it
        again -- the result scrolled away and compaction collapsed it."""
        todos = TodoList(
            items=[("build it", TodoState.COMPLETED), ("test it", TodoState.IN_PROGRESS)]
        )

        text = notes.render(todos)

        assert "[x] build it" in text
        assert "[~] test it" in text
        assert "1/2 done" in text

    def test_the_budget_warning_arrives_before_the_wall(self) -> None:
        assert notes.render(None, iterations=39, budget=50) == ""
        warning = notes.render(None, iterations=40, budget=50)
        assert "40 of 50" in warning and "10 left" in warning

    def test_the_note_says_it_is_not_the_user(self) -> None:
        """Unmarked, the model reads it as the user speaking and apologises to them
        about its own iteration budget."""
        assert notes.message("anything")["content"].startswith(notes.PREFIX)

    async def test_it_reaches_the_model_without_being_stored(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("done"))
        loop = build(provider)
        loop.tool_context.todos = TodoList(items=[("ship it", TodoState.IN_PROGRESS)])

        await run_turn(store, loop, "go")

        sent = provider.requests[0]["messages"]
        assert notes.PREFIX in sent[-1]["content"], "the note is the last message"
        assert "ship it" in sent[-1]["content"]

        stored = [m.content for m in await store.get_messages("s1")]
        assert not any(notes.PREFIX in c for c in stored), "notes are never persisted"


class TestBatching:
    """Across every archived session, 863 of 1,291 tool-issuing rounds (67%) carried a
    single call. In the session that hit the 50-iteration ceiling six times it was 286 of
    345 -- 83% -- with `max_parallel_tools` sitting at 4 the whole time. The prompt has
    always said to batch; saying it once at the top of a 40-round turn is not enough."""

    def test_a_run_of_single_call_rounds_is_named(self) -> None:
        text = notes.render(None, solo_rounds=5)

        assert "5 rounds" in text
        assert "one round" in text

    def test_four_is_not_yet_worth_mentioning(self) -> None:
        assert notes.render(None, solo_rounds=4) == ""

    async def test_only_batchable_calls_count(self, harness) -> None:  # type: ignore[no-untyped-def]
        """`browser` is one page behind one lock, so batching it would be wrong rather
        than merely wasteful -- a run of browser calls must not provoke the advice."""
        from ramp.agent.loop import BATCHABLE

        assert "browser" not in BATCHABLE
        assert "patch" not in BATCHABLE and "write_file" not in BATCHABLE
        assert {"read_file", "search_files", "terminal"} <= BATCHABLE

    async def test_the_counter_resets_when_it_batches(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for name in ("a", "b", "c"):
            (workspace / f"{name}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})),
            tool_turn(("c2", "read_file", {"path": "b.txt"})),
            # Two calls in one round: the run is broken here.
            tool_turn(
                ("c3", "read_file", {"path": "c.txt"}),
                ("c4", "list_dir", {"path": "."}),
            ),
            text_turn("done"),
        )
        loop = build(provider)

        await run_turn(store, loop, "look around")

        # The note never appeared, because no run reached five.
        sent = [m.get("content") or "" for m in provider.requests[-1]["messages"]]
        assert all(notes.PREFIX not in str(c) for c in sent)
