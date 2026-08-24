"""The history cap: a long session must still see its own present."""
from __future__ import annotations

import pytest

from ramp.session.message import Message, Role
from ramp.session.store import SessionStore


@pytest.fixture
async def store(tmp_path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "s.db")
    await s.open()
    yield s
    await s.close()


class TestALongSessionSeesThePresent:
    async def test_the_newest_messages_survive_the_cap(self, store: SessionStore) -> None:
        """Past the cap the loop was fed the OLDEST rows forever, so the model never saw
        the current question. A live session reached 5,323 messages; 4,323 of them were
        invisible to it."""
        session = await store.create_session()
        for index in range(1200):
            await store.add_message(
                session.id, Message(role=Role.USER, content=f"m{index}")
            )

        history = await store.get_messages(session.id)

        assert history[-1].content == "m1199", (
            f"the newest message is missing; got {history[-1].content!r}"
        )

    async def test_order_is_still_chronological(self, store: SessionStore) -> None:
        session = await store.create_session()
        for index in range(20):
            await store.add_message(
                session.id, Message(role=Role.USER, content=f"m{index}")
            )
        history = await store.get_messages(session.id)
        assert [m.content for m in history] == [f"m{i}" for i in range(20)]

    async def test_a_short_session_is_unaffected(self, store: SessionStore) -> None:
        session = await store.create_session()
        for index in range(5):
            await store.add_message(
                session.id, Message(role=Role.USER, content=str(index))
            )
        assert [m.content for m in await store.get_messages(session.id)] == list("01234")
