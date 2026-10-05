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


class TestExtendingSilently:
    """The model is never told a ceiling exists.

    It used to be. Warned it had ten rounds left, it stopped working and started winding
    down -- "I'm at my call budget, so I'm going to make the repo clean and verified
    before stopping" -- and spent its last ten iterations on ceremony. Then it hit the
    wall with 10 extensions available and was stopped anyway, because its reply was
    "Let me see the failures" rather than the literal token `CONTINUE:`.
    """

    async def test_it_extends_without_asking(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for index in range(4):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(4), text_turn("Done."))

        events = await run_turn(store, build(provider, max_iterations=2), "build it")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "Done."
        assert not complete.hit_iteration_limit
        assert complete.iterations == 5, "it sailed past the ceiling"
        assert provider.turns == 5, "and spent no round trip asking permission"

    async def test_the_user_sees_it_happen(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Silent to the model, not to the person watching."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(1), text_turn("Done."))

        events = await run_turn(store, build(provider, max_iterations=1), "go")

        said = " ".join(e.text for e in events if isinstance(e, ev.StatusEvent))
        assert "continuing" in said

    async def test_the_cap_still_holds(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for index in range(6):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(6), text_turn("Done."))

        events = await run_turn(
            store, build(provider, max_iterations=1, max_extensions=2), "go"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit
        assert complete.iterations == 3, "one block plus two extensions"

    async def test_the_extension_does_not_leak_into_the_next_turn(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The budget is per turn. Writing `self.max_iterations` would raise the ceiling
        for the rest of the session, which is not what anyone agreed to."""
        store, build, workspace = harness
        for index in range(4):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(2), *_reads(2))
        loop = build(provider, max_iterations=1, max_extensions=1)

        first = await run_turn(store, loop, "first")
        second = await run_turn(store, loop, "second", session_id="s2")

        for events in (first, second):
            complete = next(e for e in events if isinstance(e, ev.TurnComplete))
            assert complete.iterations == 2, "each turn gets its own block plus one"

    async def test_an_unattended_run_does_not_extend_itself(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Cron and evals stay bounded and reproducible."""
        store, build, workspace = harness
        (workspace / "f0.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(*_reads(1), text_turn("never reached"))

        events = await run_turn(
            store, build(provider, max_iterations=1, auto_extend=False), "go"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.hit_iteration_limit
        assert provider.turns == 1

    async def test_the_count_never_reaches_the_model(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The regression that matters: ramp must never tell the model how many
        iterations it has used or has left.

        Matched as a pattern, not a keyword. The first version of this scanned for the
        bare word and failed on its own name -- pytest's tmp_path contains the test's
        name, and the workspace root is printed in the environment block.
        """
        import re

        store, build, workspace = harness
        for index in range(3):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        disclosure = re.compile(
            r"\d+\s+of\s+\d+\s+(tool-call\s+)?(iteration|round)"
            r"|(iteration|round)s?\s+(left|remaining)"
            r"|used\s+all\s+\d+",
            re.IGNORECASE,
        )

        provider = ScriptedProvider(*_reads(3))
        await run_turn(store, build(provider, max_iterations=1), "go")

        for request in provider.requests:
            for message in request["messages"]:
                body = str(message.get("content") or "")
                assert not disclosure.search(body), f"budget disclosed: {body[:120]!r}"


class TestTheNote:
    def test_nothing_to_say_is_no_message_at_all(self) -> None:
        """A note on every request would change the tail of every prompt."""
        assert notes.render(None) == ""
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

    def test_mid_task_the_note_rides_in_the_last_tool_result(self) -> None:
        """As a trailing user message the note invited a reply, and a reply ends the
        turn: replayed on a request that stopped mid-task, 4/8 kept working with the
        note as its own message, 8/8 with it inside the last tool result."""
        rendered = [
            {"role": "user", "content": "fix the build"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "tests: 3 failed"},
        ]
        out = notes.append(rendered, "Your task list (0/2 done)")
        assert len(out) == 3 and out[-1]["role"] == "tool"
        assert out[-1]["content"] == f"tests: 3 failed\n\n{notes.PREFIX}\nYour task list (0/2 done)"
        assert out[-1]["tool_call_id"] == "c1"
        assert rendered[-1]["content"] == "tests: 3 failed", "the input is not mutated"

    def test_with_no_tool_result_to_ride_in_it_is_its_own_message(self) -> None:
        start = [{"role": "user", "content": "fix the build"}]
        assert notes.append(start, "note")[-1] == notes.message("note")
        picture = [{"role": "tool", "tool_call_id": "c1", "content": [{"type": "image_url"}]}]
        assert notes.append(picture, "note")[-1] == notes.message("note"), "an image result is left alone"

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
