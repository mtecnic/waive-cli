"""Session store, message rendering, context accounting and actor tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ramp.session.actor import SessionActor
from ramp.session.context import (
    TokenUsage,
    count_context,
    estimate_messages,
    estimate_tokens,
)
from ramp.session.events import TurnComplete
from ramp.session.message import Message, Role, ToolCallRecord, to_openai_messages
from ramp.session.store import InboxStatus, SessionStore


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "sessions.db")
    await s.open()
    yield s
    await s.close()


def assistant_with_call(call_id: str = "c1", name: str = "read_file") -> Message:
    return Message(
        role=Role.ASSISTANT,
        content="",
        tool_calls=[ToolCallRecord(id=call_id, name=name, arguments='{"path":"a"}')],
    )


class TestMessageRendering:
    def test_user_message(self) -> None:
        assert Message(role=Role.USER, content="hi").to_openai() == {
            "role": "user",
            "content": "hi",
        }

    def test_assistant_with_tool_calls_sends_null_content(self) -> None:
        payload = assistant_with_call().to_openai()
        assert payload["content"] is None
        assert payload["tool_calls"][0]["function"]["name"] == "read_file"

    def test_tool_message_carries_call_id(self) -> None:
        payload = Message(role=Role.TOOL, content="ok", tool_call_id="c1").to_openai()
        assert payload == {"role": "tool", "tool_call_id": "c1", "content": "ok"}

    def test_reasoning_is_not_sent_back_to_the_provider(self) -> None:
        """Providers reject unknown assistant fields, and replayed reasoning loops."""
        payload = Message(role=Role.ASSISTANT, content="a", reasoning="thinking").to_openai()
        assert "reasoning" not in payload

    def test_tool_calls_round_trip_through_storage_encoding(self) -> None:
        message = assistant_with_call()
        decoded = Message.decode_tool_calls(message.encode_tool_calls())
        assert decoded[0].id == "c1"
        assert decoded[0].arguments == '{"path":"a"}'

    def test_corrupt_stored_tool_calls_decode_to_empty(self) -> None:
        assert Message.decode_tool_calls("{not json") == []


class TestOrphanRepair:
    """Compaction can strip half of a call/result pair; providers reject that outright."""

    def test_tool_result_without_its_call_is_dropped(self) -> None:
        rendered = to_openai_messages(
            [
                Message(role=Role.USER, content="go"),
                Message(role=Role.TOOL, content="result", tool_call_id="gone"),
            ]
        )
        assert [m["role"] for m in rendered] == ["user"]

    def test_assistant_call_without_a_result_is_dropped(self) -> None:
        rendered = to_openai_messages(
            [Message(role=Role.USER, content="go"), assistant_with_call()]
        )
        assert [m["role"] for m in rendered] == ["user"]

    def test_assistant_text_survives_when_its_calls_are_dropped(self) -> None:
        message = assistant_with_call()
        message.content = "I will read it."
        rendered = to_openai_messages([Message(role=Role.USER, content="go"), message])

        assert rendered[-1]["content"] == "I will read it."
        assert "tool_calls" not in rendered[-1]

    def test_partially_answered_calls_are_trimmed_to_the_answered_ones(self) -> None:
        message = Message(
            role=Role.ASSISTANT,
            tool_calls=[
                ToolCallRecord(id="a", name="f", arguments="{}"),
                ToolCallRecord(id="b", name="g", arguments="{}"),
            ],
        )
        rendered = to_openai_messages(
            [message, Message(role=Role.TOOL, content="ok", tool_call_id="a")]
        )
        assistant = next(m for m in rendered if m["role"] == "assistant")
        assert [c["id"] for c in assistant["tool_calls"]] == ["a"]

    def test_intact_pair_is_preserved(self) -> None:
        rendered = to_openai_messages(
            [
                Message(role=Role.USER, content="go"),
                assistant_with_call(),
                Message(role=Role.TOOL, content="ok", tool_call_id="c1"),
            ],
            system="sys",
        )
        assert [m["role"] for m in rendered] == ["system", "user", "assistant", "tool"]

    def test_hidden_messages_are_excluded(self) -> None:
        rendered = to_openai_messages(
            [
                Message(role=Role.USER, content="old", hidden=True),
                Message(role=Role.USER, content="new"),
            ]
        )
        assert len(rendered) == 1
        assert rendered[0]["content"] == "new"


class TestSessionStore:
    async def test_create_and_fetch(self, store: SessionStore) -> None:
        session = await store.create_session(workdir="/tmp", model="lan/qwen")
        fetched = await store.get_session(session.id)
        assert fetched is not None
        assert fetched.model == "lan/qwen"

    async def test_messages_round_trip_with_all_fields(self, store: SessionStore) -> None:
        session = await store.create_session()
        original = assistant_with_call()
        original.reasoning = "thinking"
        original.tokens = 42
        await store.add_message(session.id, original)

        [loaded] = await store.get_messages(session.id)
        assert loaded.reasoning == "thinking"
        assert loaded.tokens == 42
        assert loaded.tool_calls[0].name == "read_file"

    async def test_messages_come_back_in_order(self, store: SessionStore) -> None:
        session = await store.create_session()
        for index in range(5):
            await store.add_message(session.id, Message(role=Role.USER, content=str(index)))
        assert [m.content for m in await store.get_messages(session.id)] == list("01234")

    async def test_hiding_keeps_the_row_but_excludes_it_from_the_model(
        self, store: SessionStore
    ) -> None:
        session = await store.create_session()
        first = await store.add_message(session.id, Message(role=Role.USER, content="old"))
        await store.add_message(session.id, Message(role=Role.USER, content="new"))

        assert first.id is not None
        await store.hide_messages([first.id])

        stored = await store.get_messages(session.id)
        assert len(stored) == 2, "transcript keeps everything"
        assert len(to_openai_messages(stored)) == 1, "model sees only the visible one"

    async def test_deleting_a_session_cascades(self, store: SessionStore) -> None:
        session = await store.create_session()
        await store.add_message(session.id, Message(role=Role.USER, content="x"))
        await store.delete_session(session.id)
        assert await store.count_messages(session.id) == 0

    async def test_listing_orders_by_recency(self, store: SessionStore) -> None:
        first = await store.create_session(title="first")
        second = await store.create_session(title="second")
        await store.touch_session(first.id, title="first")

        titles = [s.title for s in await store.list_sessions()]
        assert titles[0] == "first"
        assert second.id in {s.id for s in await store.list_sessions()}

    async def test_archived_sessions_are_hidden_by_default(self, store: SessionStore) -> None:
        session = await store.create_session()
        await store.archive_session(session.id)
        assert await store.list_sessions() == []
        assert len(await store.list_sessions(include_archived=True)) == 1


class TestSearch:
    async def test_finds_a_message_and_highlights_it(self, store: SessionStore) -> None:
        session = await store.create_session(title="t")
        await store.add_message(
            store_id := session.id, Message(role=Role.USER, content="how do I parse SSE streams")
        )
        await store.add_message(store_id, Message(role=Role.USER, content="unrelated content"))

        hits = await store.search("SSE")
        assert len(hits) == 1
        assert "[SSE]" in hits[0].snippet
        assert hits[0].session_title == "t"

    async def test_index_follows_deletes(self, store: SessionStore) -> None:
        """External-content FTS5 goes stale without the delete trigger."""
        session = await store.create_session()
        await store.add_message(session.id, Message(role=Role.USER, content="findme"))
        assert await store.search("findme")

        await store.delete_session(session.id)
        assert await store.search("findme") == []

    async def test_punctuation_in_a_query_does_not_raise(self, store: SessionStore) -> None:
        """User input must never be interpreted as FTS5 syntax."""
        session = await store.create_session()
        await store.add_message(session.id, Message(role=Role.USER, content="call foo(bar)"))

        assert await store.search("foo(bar)") != []
        assert await store.search('"') == []

    async def test_scoped_search(self, store: SessionStore) -> None:
        a = await store.create_session()
        b = await store.create_session()
        await store.add_message(a.id, Message(role=Role.USER, content="shared word"))
        await store.add_message(b.id, Message(role=Role.USER, content="shared word"))

        assert len(await store.search("shared")) == 2
        assert len(await store.search("shared", session_id=a.id)) == 1


class TestDurableInbox:
    async def test_tool_call_is_recorded_as_executing_before_it_runs(
        self, store: SessionStore
    ) -> None:
        session = await store.create_session()
        await store.record_tool_call(session.id, "c1", "read_file", {"path": "a"})

        pending = await store.pending_entries(session.id)
        assert len(pending) == 1
        assert pending[0].status is InboxStatus.EXECUTING
        assert pending[0].payload["name"] == "read_file"

    async def test_completed_entries_stop_being_pending(self, store: SessionStore) -> None:
        session = await store.create_session()
        entry_id = await store.record_tool_call(session.id, "c1", "read_file", {})
        await store.complete_entry(entry_id, result="ok")

        assert await store.pending_entries(session.id) == []
        assert (await store.inbox_stats(session.id))["completed"] == 1

    async def test_prompts_do_not_leak_as_pending_forever(self, store: SessionStore) -> None:
        """The prior implementation never transitioned prompt rows, so they piled up."""
        session = await store.create_session()
        entry_id = await store.admit_prompt(session.id, "hello")
        await store.complete_entry(entry_id)

        assert await store.pending_entries(session.id) == []

    async def test_abandon_marks_entries_so_recovery_is_not_offered_twice(
        self, store: SessionStore
    ) -> None:
        session = await store.create_session()
        entry_id = await store.record_tool_call(session.id, "c1", "f", {})

        await store.abandon_entries([entry_id])
        assert await store.pending_entries(session.id) == []
        assert (await store.inbox_stats(session.id))["abandoned"] == 1

    async def test_pruning_keeps_unfinished_work(self, store: SessionStore) -> None:
        session = await store.create_session()
        await store.record_tool_call(session.id, "c1", "f", {})
        await store.prune_inbox(session.id, keep_days=0)

        assert len(await store.pending_entries(session.id)) == 1, "never prune live work"

    async def test_pruning_reaches_every_session(self, store: SessionStore) -> None:
        """The defect this exists for: retention scoped to one session prunes nothing.

        `durable_inbox` is read across sessions -- `command_timings` joins it by
        workdir -- but the pruner took a `session_id` and was handed the session being
        opened. A session's own rows are written during its own lifetime, so none of
        them is ever past the window while it is the current one. On a real store that
        left 13,309 of 13,795 rows settled and past the policy.
        """
        old_session = await store.create_session()
        settled = await store.record_tool_call(old_session.id, "c1", "f", {})
        await store.complete_entry(settled, "done")
        stranded = await store.record_tool_call(old_session.id, "c2", "f", {})

        opening = await store.create_session()
        assert await store.prune_inbox(opening.id, keep_days=0) == 0, (
            "pruning the session being opened cannot reach another session's rows"
        )
        assert (await store.inbox_stats(old_session.id))["completed"] == 1

        assert await store.prune_inbox(keep_days=0) == 1, "the default reaches them"
        assert "completed" not in await store.inbox_stats(old_session.id)
        assert [e.id for e in await store.pending_entries(old_session.id)] == [stranded], (
            "recovery rows survive at any age -- a crash may be resumed past the window"
        )


class TestContextAccounting:
    def test_estimate_counts_tool_arguments(self) -> None:
        """A large JSON argument occupies just as much window as prose."""
        plain = Message(role=Role.ASSISTANT, content="hi")
        with_args = Message(
            role=Role.ASSISTANT,
            content="hi",
            tool_calls=[
                ToolCallRecord(
                    id="a", name="write", arguments=json.dumps({"content": "x" * 400})
                )
            ],
        )
        assert estimate_messages([with_args]) > estimate_messages([plain]) + 50

    def test_a_malformed_argument_counts_as_what_is_actually_sent(self) -> None:
        """`ToolCallRecord.to_openai` repairs an unparseable argument to `{}` before
        it goes on the wire, so the window holds two characters and not four hundred.
        Counting the stored string would be the same fiction as reserving one number
        and requesting another."""
        plain = Message(role=Role.ASSISTANT, content="hi")
        malformed = Message(
            role=Role.ASSISTANT,
            content="hi",
            tool_calls=[ToolCallRecord(id="a", name="write", arguments="x" * 400)],
        )
        assert estimate_messages([malformed]) < estimate_messages([plain]) + 20

    def test_hidden_messages_do_not_count(self) -> None:
        visible = [Message(role=Role.USER, content="x" * 100)]
        hidden = [*visible, Message(role=Role.USER, content="y" * 100, hidden=True)]
        assert estimate_messages(hidden) == estimate_messages(visible)

    async def test_exact_count_is_used_and_flagged_measured(self) -> None:
        async def counter(text: str) -> int | None:
            return 123

        usage = await count_context(
            [Message(role=Role.USER, content="hi")], "sys", 1000, counter
        )
        assert usage.used == 123
        assert usage.measured

    async def test_falls_back_to_estimate_and_says_so(self) -> None:
        async def counter(text: str) -> int | None:
            return None

        usage = await count_context(
            [Message(role=Role.USER, content="hi")], "sys", 1000, counter
        )
        assert usage.used > 0
        assert not usage.measured, "callers must be able to tell a guess from a measurement"

    def test_threshold_and_display(self) -> None:
        usage = TokenUsage(used=8500, window=10000, measured=True)
        assert usage.over(0.85)
        assert not usage.over(0.90)
        assert usage.remaining == 1500
        assert usage.describe() == "8,500/10,000 (85%)"

    def test_estimated_usage_is_marked_in_display(self) -> None:
        assert TokenUsage(used=10, window=100, measured=False).describe().startswith("~")

    def test_zero_window_does_not_divide_by_zero(self) -> None:
        assert TokenUsage(used=5, window=0, measured=False).fraction == 0.0

    def test_empty_text_is_zero_tokens(self) -> None:
        assert estimate_tokens("") == 0


class TestSessionActor:
    async def test_runs_a_turn_and_publishes(self) -> None:
        async def runner(actor: SessionActor, text: str) -> None:
            await actor.publish(TurnComplete(actor.session_id, text=text.upper(), iterations=1))

        actor = SessionActor("s1", runner)
        actor.start()
        await actor.prompt("hello")

        async for event in actor.events():
            if isinstance(event, TurnComplete):
                assert event.text == "HELLO"
                break
        await actor.stop()

    async def test_cancel_token_is_the_one_the_turn_observes(self) -> None:
        """The bug that made Ctrl-C a no-op: two different Event objects."""
        observed: list[bool] = []
        started = asyncio.Event()

        async def runner(actor: SessionActor, text: str) -> None:
            started.set()
            for _ in range(50):
                if actor.cancel_token.is_set():
                    observed.append(True)
                    return
                await asyncio.sleep(0.01)
            observed.append(False)

        actor = SessionActor("s1", runner)
        actor.start()
        await actor.prompt("go")
        await started.wait()
        await actor.request_cancel()
        await asyncio.sleep(0.15)

        assert observed == [True], "the turn must see the actor's own cancel token"
        await actor.stop()

    async def test_each_turn_gets_a_fresh_cancel_token(self) -> None:
        tokens: list[bool] = []

        async def runner(actor: SessionActor, text: str) -> None:
            tokens.append(actor.cancel_token.is_set())

        actor = SessionActor("s1", runner)
        actor.start()
        await actor.prompt("one")
        await asyncio.sleep(0.05)
        await actor.request_cancel()
        await asyncio.sleep(0.05)
        await actor.prompt("two")
        await asyncio.sleep(0.05)

        assert tokens == [False, False], "a stale cancel must not pre-cancel the next turn"
        await actor.stop()

    async def test_a_failing_turn_does_not_kill_the_actor(self) -> None:
        from ramp.session.events import ErrorEvent

        calls = 0

        async def runner(actor: SessionActor, text: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            await actor.publish(TurnComplete(actor.session_id, text="recovered", iterations=1))

        actor = SessionActor("s1", runner)
        actor.start()
        await actor.prompt("first")
        await actor.prompt("second")

        seen: list[str] = []
        async for event in actor.events():
            if isinstance(event, ErrorEvent):
                seen.append("error")
            elif isinstance(event, TurnComplete):
                seen.append(event.text)
                break

        assert seen == ["error", "recovered"]
        await actor.stop()

    async def test_events_terminate_on_shutdown(self) -> None:
        async def runner(actor: SessionActor, text: str) -> None:
            return None

        actor = SessionActor("s1", runner)
        actor.start()

        async def drain() -> int:
            return len([e async for e in actor.events()])

        task = asyncio.create_task(drain())
        await actor.stop()
        assert await asyncio.wait_for(task, timeout=2.0) >= 0


class TestMalformedArgumentsStayOffTheWire:
    """A stored malformed call must not poison every later request.

    Live failure: `'{"limit": '` was persisted verbatim, and every subsequent request
    replayed it — HTTP 400 from all five endpoints, on every retry, forever; the
    session's inbox row is the corpus's one `failed`. Storage stays lossless (the
    archive keeps the raw string; the model already saw it in the error result); the
    WIRE form is repaired to `{}`.
    """

    def test_the_wire_form_is_always_valid_json(self) -> None:
        import json

        from ramp.session.message import ToolCallRecord

        record = ToolCallRecord(id="c1", name="read_file", arguments='{"limit": ')
        wire = record.to_openai()
        json.loads(wire["function"]["arguments"])  # must not raise
        assert wire["function"]["arguments"] == "{}"

    def test_valid_arguments_pass_through_untouched(self) -> None:
        from ramp.session.message import ToolCallRecord

        record = ToolCallRecord(id="c1", name="read_file", arguments='{"path": "x.py"}')
        assert record.to_openai()["function"]["arguments"] == '{"path": "x.py"}'

    def test_storage_stays_lossless(self) -> None:
        """`from_archive(to_archive(m)) == m` — the raw string survives storage."""
        from ramp.session.message import Message, Role, ToolCallRecord

        message = Message(
            role=Role.ASSISTANT,
            content="",
            tool_calls=[ToolCallRecord(id="c1", name="read_file", arguments='{"limit": ')],
        )
        rebuilt = Message.from_archive(message.to_archive())
        assert rebuilt.tool_calls[0].arguments == '{"limit": '
