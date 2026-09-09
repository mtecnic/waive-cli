"""Old tool output is sent as a stub, and the original is still there.

A message used to have two states, whole or hidden, so a tool result rode in every
later request byte-identical until compaction hid it. These tests pin the third state
and the three things that make it safe: the full text survives in the store, in the
archive and in the full-text index; a capped argument is still valid JSON; and a pass
happens rarely enough that the prompt cache it invalidates has time to refill.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ramp.session import demote
from ramp.session.context import message_text
from ramp.session.message import Message, Role, ToolCallRecord
from ramp.session.store import SessionStore

BIG = "x" * 9_000


def call(call_id: str, name: str, arguments: str) -> ToolCallRecord:
    return ToolCallRecord(id=call_id, name=name, arguments=arguments)


def asked(call_id: str, name: str, arguments: str, mid: int) -> Message:
    return Message(
        role=Role.ASSISTANT, id=mid, tool_calls=[call(call_id, name, arguments)]
    )


def answered(call_id: str, content: str, mid: int) -> Message:
    return Message(role=Role.TOOL, id=mid, tool_call_id=call_id, content=content)


class TestSummaries:
    @pytest.mark.parametrize(
        ("tool", "arguments", "expected"),
        [
            ("terminal", '{"command": "uv run pytest -q"}', "ran `uv run pytest -q`"),
            ("read_file", '{"path": "ramp/agent/loop.py"}', "read ramp/agent/loop.py"),
            ("search_files", '{"pattern": "cache", "path": "ramp/"}', 'searched "cache" in ramp/'),
            ("list_dir", '{"path": "ramp/session"}', "listed ramp/session"),
            ("write_file", '{"path": "a.py", "content": "..."}', "wrote a.py"),
            ("patch", '{"path": "b.py"}', "patched b.py"),
            ("delegate", '{"goals": ["audit the auth flow"]}', "delegated"),
            ("web_fetch", '{"url": "https://example.invalid/x"}', "fetched https://example.invalid/x"),
        ],
        ids=lambda v: v if isinstance(v, str) and " " not in v else "",
    )
    def test_a_stub_says_what_ran(self, tool: str, arguments: str, expected: str) -> None:
        stub = demote.summarise_result(tool, arguments, BIG)
        assert expected in stub
        assert "9,000 chars omitted" in stub

    def test_every_summariser_names_a_tool_that_exists(self) -> None:
        """A summariser for a tool ramp does not have is a lookup nobody wired up."""
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        real = {tool.name for tool in registry.all_tools}
        assert set(demote.SUMMARISERS) <= real

    def test_every_stub_names_its_recovery(self) -> None:
        """The content is never destroyed, so a stub that did not say how to get it
        back would be withholding it rather than saving tokens."""
        for tool in [*demote.SUMMARISERS, "some_mcp_tool"]:
            assert "session_search" in demote.summarise_result(tool, "{}", BIG)

    def test_a_malformed_call_still_produces_a_stub(self) -> None:
        """The loop keeps malformed arguments on purpose so the model can reissue.
        Summarising history must not be the thing that fails the turn."""
        stub = demote.summarise_result("terminal", '{"command": ', BIG)
        assert "terminal" in stub and "9,000 chars omitted" in stub

    def test_an_unknown_tool_gets_an_honest_generic_stub(self) -> None:
        stub = demote.summarise_result("mcp__weather__forecast", "{}", BIG)
        assert stub.startswith("[mcp__weather__forecast --")


class TestArgumentCapping:
    def test_a_written_file_body_is_capped_but_the_path_survives(self) -> None:
        arguments = json.dumps({"path": "src/app.py", "content": "def main():\n" + BIG})
        capped = demote.cap_arguments(arguments)

        assert capped is not None
        parsed = json.loads(capped)
        assert parsed["path"] == "src/app.py", "the path is how the model re-reads it"
        assert "read the file" in parsed["content"]
        assert len(capped) < len(arguments) / 4

    def test_the_result_is_still_valid_json(self) -> None:
        """A provider rejects a call whose arguments do not parse, on every request,
        until the call leaves the window."""
        arguments = json.dumps({"path": "a.py", "content": BIG, "count": 3, "ok": True})
        parsed = json.loads(demote.cap_arguments(arguments) or "")
        assert parsed["count"] == 3 and parsed["ok"] is True

    def test_small_arguments_are_left_alone(self) -> None:
        assert demote.cap_arguments('{"path": "a.py", "offset": 1}') is None

    def test_unparseable_arguments_are_left_alone(self) -> None:
        assert demote.cap_arguments('{"path": ') is None


class TestWhatIsSent:
    def test_a_stubbed_result_is_sent_as_the_stub_and_stored_whole(self) -> None:
        message = answered("c1", BIG, 1)
        message.stub = "[terminal: ran `x` -- 9,000 chars omitted. Recover…]"

        assert message.to_openai()["content"] == message.stub
        assert message.content == BIG, "the original is untouched"
        assert message.to_archive()["content"] == BIG, "the archive stays lossless"

    def test_a_stubbed_assistant_sends_capped_arguments(self) -> None:
        arguments = json.dumps({"path": "a.py", "content": BIG})
        message = asked("c1", "write_file", arguments, 1)
        message.stub = demote.argument_stub(message)

        sent = message.to_openai()["tool_calls"][0]["function"]["arguments"]
        assert json.loads(sent)["path"] == "a.py"
        assert len(sent) < len(arguments) / 4

    def test_a_malformed_stub_sends_the_call_whole(self) -> None:
        """Losing the record of what it did is worse than the tokens it costs."""
        arguments = json.dumps({"path": "a.py", "content": BIG})
        message = asked("c1", "write_file", arguments, 1)
        message.stub = "not json"

        assert message.to_openai()["tool_calls"][0]["function"]["arguments"] == arguments

    def test_the_budget_counts_the_stub(self) -> None:
        message = answered("c1", BIG, 1)
        whole = len(message_text(message))
        message.stub = "[terminal -- 9,000 chars omitted.]"
        assert len(message_text(message)) < whole / 10


class TestPlan:
    def test_the_tail_is_never_stubbed(self) -> None:
        history: list[Message] = []
        for n in range(1, 7):
            history.append(asked(f"c{n}", "terminal", '{"command": "ls"}', n * 2))
            history.append(answered(f"c{n}", BIG + str(n), n * 2 + 1))

        proposal = demote.plan(history, keep_recent=4)
        stubbed = {mid for mid, kind, _, _ in proposal.stubs if kind != "duplicate"}
        tail = {m.id for m in history[-4:]}
        assert stubbed, "something older than the tail should have been stubbed"
        assert not (stubbed & tail), "the current exchange is never shrunk"

    def test_small_results_are_left_alone(self) -> None:
        history = [asked("c1", "terminal", "{}", 1), answered("c1", "ok", 2)]
        assert not demote.plan(history, keep_recent=0)

    def test_a_repeated_result_points_at_the_newest_copy(self) -> None:
        """Lossless, so it applies anywhere -- the newest copy is always kept whole."""
        history = [
            asked("c1", "read_file", '{"path": "a.py"}', 1),
            answered("c1", BIG, 2),
            asked("c2", "read_file", '{"path": "a.py"}', 3),
            answered("c2", BIG, 4),
        ]

        proposal = demote.plan(history, keep_recent=0)
        kinds = {mid: kind for mid, kind, _, _ in proposal.stubs}
        assert kinds[2] == "duplicate"
        assert "identical to a later result" in dict(
            (mid, stub) for mid, _, stub, _ in proposal.stubs
        )[2]
        assert kinds.get(4) != "duplicate", "the newest copy is kept whole"

    def test_an_already_stubbed_message_is_not_re_costed(self) -> None:
        history = [asked("c1", "terminal", "{}", 1), answered("c1", BIG, 2)]
        assert not demote.plan(history, keep_recent=0, already={2})


class TestThroughTheStore:
    async def test_a_stub_survives_a_round_trip_and_can_be_undone(
        self, tmp_path: Path
    ) -> None:
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session(workdir=str(tmp_path))
            asked_msg = await store.add_message(
                session.id, asked("c1", "terminal", '{"command": "ls"}', 0)
            )
            # Real words: the full-text index tokenises on them, and the point of this
            # test is that the original is still findable after it has been stubbed.
            body = "the quick brown fox jumps over the lazy dog\n" * 200
            answer = await store.add_message(session.id, answered("c1", body, 0))

            await store.record_stubs(
                session.id, [(answer.id or 0, "result", "[terminal -- omitted]", len(body))]
            )
            loaded = await store.get_messages(session.id)
            stubbed = next(m for m in loaded if m.id == answer.id)

            assert stubbed.stub == "[terminal -- omitted]"
            assert stubbed.content == body, "the store keeps the original"
            assert await store.stubbed_ids(session.id) == {answer.id}

            # Still findable: the full-text index was never rewritten, which is the
            # whole reason a stub can honestly say "recover it with session_search".
            found = await store.search("jumps", session_id=session.id)
            assert any(hit.message_id == answer.id for hit in found)

            assert await store.clear_stubs(session.id) == 1
            restored = await store.get_messages(session.id)
            assert all(m.stub is None for m in restored)
            assert asked_msg.id is not None
        finally:
            await store.close()


class TestHysteresis:
    """The property the whole design rests on.

    Every pass rewrites messages the provider has already cached, ending its prefix.
    A rule that stubbed a little on every iteration would break the cache every turn
    and could cost more than it saves -- which is why hermes ships its equivalent off
    by default. Passes must be rare, and a pass that reclaims little must not run.
    """

    async def test_a_growing_session_is_stubbed_a_few_times_not_every_turn(
        self, harness
    ) -> None:  # type: ignore[no-untyped-def]
        from ramp.session.budget import Budget
        from tests.scripted import ScriptedProvider, text_turn

        store, build, _workspace = harness
        loop = build(ScriptedProvider(text_turn("ok")), demote_threshold=0.5,
                     demote_min_chars=1_000, demote_min_reclaim_tokens=1_000)
        session = await store.create_session(session_id="hyst")

        history: list[Message] = []
        passes = 0
        for turn in range(30):
            history.append(
                await store.add_message(
                    session.id, asked(f"c{turn}", "read_file", '{"path": "a.py"}', 0)
                )
            )
            history.append(
                await store.add_message(
                    session.id, answered(f"c{turn}", f"line {turn}\n" + BIG, 0)
                )
            )
            loaded = await store.get_messages(session.id)
            used = sum(len(message_text(m)) for m in loaded) // 3
            if await loop._maybe_demote(
                session.id, loaded, Budget(window=100_000, reserve=0, parts={"conversation": used})
            ):
                passes += 1

        assert passes >= 1, "a session this size should have been stubbed at least once"
        assert passes <= 4, f"stubbing every turn would break the cache every turn: {passes}"

    async def test_a_pass_that_would_reclaim_little_does_not_run(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A cache break costs the whole prefix; a small saving is a net loss."""
        from ramp.session.budget import Budget
        from tests.scripted import ScriptedProvider, text_turn

        store, build, _workspace = harness
        loop = build(ScriptedProvider(text_turn("ok")), demote_threshold=0.1,
                     demote_min_chars=1_000, demote_min_reclaim_tokens=100_000)
        session = await store.create_session(session_id="small")
        for turn in range(6):
            await store.add_message(session.id, asked(f"c{turn}", "read_file", "{}", 0))
            await store.add_message(session.id, answered(f"c{turn}", BIG, 0))

        loaded = await store.get_messages(session.id)
        ran = await loop._maybe_demote(
            session.id, loaded, Budget(window=100_000, reserve=0, parts={"conversation": 90_000})
        )

        assert ran is False
        assert await store.stubbed_ids(session.id) == set()


class TestTheSavingIsReal:
    """The number that justifies the whole mechanism.

    Replayed against the real store on the machine this was built for -- the ten
    largest sessions, 5.13M chars of rendered history -- stubbing above 2,000 chars cut
    38.3% of what would be re-sent, ~614,000 tokens. That store is private, so this
    rebuilds a transcript with the measured shape instead: tool results at the recorded
    median and p90, a repeated read of one file, and `write_file` calls carrying whole
    file bodies (42% of the real bytes were tool-call arguments).

    It exists so that an edit which quietly stops the mechanism working fails here
    rather than in a month's token bill.
    """

    def _transcript(self) -> list[Message]:
        history: list[Message] = []
        repeated = "config " * 300  # the same file read again and again
        for turn in range(30):
            mid = turn * 4
            if turn % 5 == 0:
                body = json.dumps({"path": f"src/mod{turn}.py", "content": "code\n" * 900})
                history.append(asked(f"w{turn}", "write_file", body, mid))
                history.append(answered(f"w{turn}", "written", mid + 1))
            history.append(
                asked(f"r{turn}", "read_file", json.dumps({"path": "src/config.py"}), mid + 2)
            )
            history.append(answered(f"r{turn}", repeated, mid + 3))
        return history

    def test_a_long_session_sheds_a_third_of_what_it_re_sends(self) -> None:
        history = self._transcript()
        before = sum(len(message_text(m)) for m in history)

        proposal = demote.plan(history, min_chars=demote.DEFAULT_MIN_CHARS)
        by_id = {mid: stub for mid, _kind, stub, _chars in proposal.stubs}
        for message in history:
            if message.id in by_id:
                message.stub = by_id[message.id]
        after = sum(len(message_text(m)) for m in history)

        saved = (before - after) / before
        assert 0.25 <= saved <= 0.95, f"saved {saved:.1%} of {before:,} chars"

    def test_every_stubbed_message_still_renders_and_says_how_to_recover(self) -> None:
        history = self._transcript()
        proposal = demote.plan(history, min_chars=demote.DEFAULT_MIN_CHARS)
        by_id = {mid: stub for mid, _kind, stub, _chars in proposal.stubs}
        assert by_id, "nothing was stubbed"

        for message in history:
            if message.id not in by_id:
                continue
            message.stub = by_id[message.id]
            rendered = message.to_openai()
            if message.role is Role.TOOL:
                assert "session_search" in rendered["content"]
            else:
                for outgoing in rendered["tool_calls"]:
                    json.loads(outgoing["function"]["arguments"])


class TestDuplicatesLearnedFromALiveRun:
    """A live run collapsed three of the model's own results mid-turn.

    It had asked for four files, watched three answers become pointers while it was
    still working, and fell back to `grep` to finish. Two lessons: a pointer has to
    say what it points at, and the current exchange is not a place to save tokens.
    """

    def test_a_duplicate_names_the_result_it_points_at(self) -> None:
        history = [
            asked("c1", "read_file", '{"path": "mod1.py"}', 1),
            answered("c1", BIG, 2),
            asked("c2", "read_file", '{"path": "mod4.py"}', 3),
            answered("c2", BIG, 4),
        ]

        proposal = demote.plan(history, keep_recent=0)
        stub = next(stub for mid, _k, stub, _c in proposal.stubs if mid == 2)

        assert "mod4.py" in stub, "a pointer that does not say where is not a pointer"

    def test_a_duplicate_inside_the_tail_is_left_whole(self) -> None:
        history = [
            asked("c1", "read_file", '{"path": "a.py"}', 1),
            answered("c1", BIG, 2),
            asked("c2", "read_file", '{"path": "b.py"}', 3),
            answered("c2", BIG, 4),
        ]

        proposal = demote.plan(history, keep_recent=4)

        assert not proposal.stubs, "the exchange in progress is never shrunk"


class TestTheRearmNeedsRunway:
    """A live run turned five passes of one message each into two batched ones.

    The mark was set to the size at the moment of the pass, which the next turn's own
    messages clear immediately -- so the gate let a pass through on nearly every
    request, each ending the provider's cached prefix to save a few thousand tokens.
    It has to require the transcript to regrow roughly what the pass freed.
    """

    async def test_a_pass_leaves_the_mark_above_where_it_fired(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.session.budget import Budget
        from tests.scripted import ScriptedProvider, text_turn

        store, build, _workspace = harness
        loop = build(ScriptedProvider(text_turn("ok")), demote_threshold=0.1,
                     demote_min_chars=1_000, demote_min_reclaim_tokens=500)
        session = await store.create_session(session_id="rearm")
        for turn in range(10):
            await store.add_message(session.id, asked(f"c{turn}", "read_file", "{}", 0))
            await store.add_message(session.id, answered(f"c{turn}", BIG + str(turn), 0))

        history = await store.get_messages(session.id)
        used = 50_000
        assert await loop._maybe_demote(
            session.id, history, Budget(window=100_000, reserve=0, parts={"c": used})
        )

        assert loop._demote_rearm > used, (
            "the mark must sit above the size that triggered the pass, or the next "
            "turn's own messages clear it and the cache breaks again immediately"
        )
