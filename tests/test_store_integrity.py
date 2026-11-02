"""The session store as a transaction boundary, and as something that can change shape.

One connection serves the main loop, every subagent, the archiver and the permission
sink. These pin the two things that used to go wrong on it: a write split by another
coroutine's commit, and a schema that could only ever grow new tables.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from ramp.session.message import Message, Role
from ramp.session.store import SCHEMA_VERSION, SessionStore


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "s.db")
    await s.open()
    await s.create_session(session_id="s1")
    yield s
    await s.close()


async def test_a_transaction_commits_together(store: SessionStore) -> None:
    async with store.transaction():
        first = await store.add_message("s1", Message(role=Role.USER, content="one"))
        await store.add_message("s1", Message(role=Role.USER, content="two"))
        await store.hide_messages([first.id])  # type: ignore[list-item]
    messages = await store.get_messages("s1")
    assert [m.content for m in messages if not m.hidden] == ["two"]


async def test_a_failed_transaction_leaves_nothing(store: SessionStore) -> None:
    with pytest.raises(RuntimeError):
        async with store.transaction():
            await store.add_message("s1", Message(role=Role.USER, content="summary"))
            raise RuntimeError("crash between the summary and the hide")
    assert await store.get_messages("s1") == []


async def test_concurrent_writers_never_commit_each_others_halves(store: SessionStore) -> None:
    """A transaction that yields mid-way must not be committed by another coroutine."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow() -> None:
        with pytest.raises(RuntimeError):
            async with store.transaction():
                await store.add_message("s1", Message(role=Role.USER, content="half"))
                entered.set()
                await release.wait()
                raise RuntimeError("abandoned")

    task = asyncio.create_task(slow())
    await entered.wait()
    other = asyncio.create_task(store.add_message("s1", Message(role=Role.USER, content="other")))
    await asyncio.sleep(0.05)
    assert not other.done(), "the second writer waits for the first transaction"
    release.set()
    await task
    await other
    assert [m.content for m in await store.get_messages("s1")] == ["other"]


async def test_a_swallowed_integrity_error_leaves_no_pending_delete(store: SessionStore) -> None:
    """save_todos deletes, then fails its insert on a missing session; the delete must
    not ride along on the next writer's commit."""
    await store.save_todos("s1", [("keep me", "pending")])
    await store.save_todos("ghost", [("x", "pending")])
    await store.add_message("s1", Message(role=Role.USER, content="next write"))
    assert [t for t, _ in await store.load_todos("s1")] == ["keep me"]


async def test_a_version_one_database_is_migrated_and_backed_up(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    store = SessionStore(path)
    await store.open()
    await store.create_session(session_id="s1")
    await store.close()
    # Make it a version-1 file: the old CHECK, the old version row, one recorded event.
    db = sqlite3.connect(path)
    db.executescript(
        """
        DROP TABLE permission_events;
        CREATE TABLE permission_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            subagent_session_id TEXT, ts TEXT NOT NULL, tool TEXT, action TEXT NOT NULL,
            resource TEXT, mode TEXT NOT NULL, allowed INTEGER NOT NULL,
            reason TEXT NOT NULL CHECK (reason IN ('preset_allow','user_denied')),
            prompted INTEGER NOT NULL DEFAULT 0, findings TEXT NOT NULL DEFAULT '', detail TEXT
        );
        INSERT INTO permission_events(session_id, ts, action, mode, allowed, reason)
            VALUES ('s1', 't', 'bash', 'dev', 0, 'user_denied');
        UPDATE meta SET value = '1' WHERE key = 'schema_version';
        """
    )
    db.commit()
    db.close()

    store = SessionStore(path)
    await store.open()
    try:
        async with store.db.execute("SELECT value FROM meta WHERE key='schema_version'") as cur:
            assert int((await cur.fetchone())["value"]) == SCHEMA_VERSION
        async with store.db.execute("SELECT reason FROM permission_events") as cur:
            assert [r["reason"] for r in await cur.fetchall()] == ["user_denied"], "rows survive"
        await store.db.execute(
            "INSERT INTO permission_events(session_id, ts, action, mode, allowed, reason) "
            "VALUES ('s1', 't', 'bash', 'auto', 0, 'reviewer_veto')"
        )
    finally:
        await store.close()
    assert (tmp_path / "old.db.bak-v1").exists()


async def test_a_fresh_database_starts_at_the_current_version(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "new.db")
    await store.open()
    try:
        async with store.db.execute("SELECT value FROM meta WHERE key='schema_version'") as cur:
            assert int((await cur.fetchone())["value"]) == SCHEMA_VERSION
    finally:
        await store.close()
    assert not list(tmp_path.glob("*.bak-*"))
