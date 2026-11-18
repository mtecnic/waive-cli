"""SQLite session store with FTS5 search and a durable inbox (ARCH.md §4).

Async throughout via aiosqlite -- a synchronous sqlite3 call inside the event loop
blocks every other session in the process.

The ``durable_inbox`` table is the load-bearing part. A tool call is written there
*before* it executes and updated after, so a crash mid-execution leaves a row that
recovery can find. That claim is only worth making if it is tested against a real
SIGKILL, which ``tests/test_durability.py`` does.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

import aiosqlite

from ramp.session.friction import (
    FrictionReport,
    error_kind,
    failure_key,
    is_command_failure,
    longest_run,
    rank,
    tally,
)
from ramp.session.message import ARCHIVE_VERSION, Message, Role
from ramp.util.log import get_logger

log = get_logger(__name__)

SCHEMA_VERSION = 2

#: Why a hidden row was hidden without a summary: it was trimmed to fit the window.
TRIMMED_FLAG = "trimmed"

#: Ceiling on `pending_archive_count`. Past this the exact figure tells a reader nothing
#: they would act on, and reaching it costs a scan of every message in the profile.
PENDING_ARCHIVE_CAP = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    model      TEXT,
    workdir    TEXT,
    profile    TEXT NOT NULL DEFAULT 'default',
    archived   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role          TEXT NOT NULL CHECK (role IN ('system','user','assistant','tool')),
    content       TEXT NOT NULL DEFAULT '',
    reasoning     TEXT NOT NULL DEFAULT '',
    tool_calls    TEXT,
    tool_call_id  TEXT,
    is_error      INTEGER NOT NULL DEFAULT 0,
    model         TEXT,
    tokens        INTEGER,
    hidden        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

-- External-content FTS5: the index stores no copy of the text, it points at
-- messages.rowid. The triggers below are mandatory for that to stay consistent.
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    content='messages',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TABLE IF NOT EXISTS durable_inbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('prompt','tool_call')),
    payload      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','executing','completed','failed','abandoned')),
    result       TEXT,
    created_at   TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_inbox_pending
    ON durable_inbox(session_id, status, id);

-- Every permission decision, written before it is returned (like the inbox row
-- before a tool runs). `session_id` is the user-visible session; a subagent's own
-- session goes in `subagent_session_id`, so `waive audit <id>` shows everything the
-- user's session caused. A new table, not columns -- see compaction_runs below.
CREATE TABLE IF NOT EXISTS permission_events (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    subagent_session_id TEXT,
    ts                  TEXT NOT NULL,
    tool                TEXT,
    action              TEXT NOT NULL,
    resource            TEXT,
    mode                TEXT NOT NULL,
    allowed             INTEGER NOT NULL,
    reason              TEXT NOT NULL CHECK (reason IN (
                            'preset_allow','preset_deny','rule_match','session_grant',
                            'user_allowed','user_denied','no_handler','non_interactive',
                            'risk_finding','hook_blocked','reviewer_veto')),
    prompted            INTEGER NOT NULL DEFAULT 0,
    findings            TEXT NOT NULL DEFAULT '',
    detail              TEXT
);

CREATE INDEX IF NOT EXISTS idx_permission_events_session
    ON permission_events(session_id, id);

-- `command_timings` searches by kind and status across every session, which the index
-- above cannot serve -- it led with session_id, so the query fell back to a full reverse
-- scan of a table that grows by one row per tool call and is never smaller tomorrow.
CREATE INDEX IF NOT EXISTS idx_inbox_kind
    ON durable_inbox(kind, status, id DESC);

-- Git tree snapshots taken before a turn's first mutating tool call. Persisted
-- rather than held in memory so `waive undo` still works in a later process.
CREATE TABLE IF NOT EXISTS checkpoints (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    tree          TEXT NOT NULL,
    label         TEXT NOT NULL DEFAULT '',
    files_tracked INTEGER NOT NULL DEFAULT 0,
    workdir       TEXT,
    prompt        TEXT NOT NULL DEFAULT '',
    restored      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checkpoints_session
    ON checkpoints(session_id, id DESC);

-- Facts about a message that are not the message. `synthetic` marks a row ramp wrote
-- in the user's voice -- today only the compaction summary, which has to be role='user'
-- because a second system message mid-conversation confuses local models. Stored here
-- rather than as a column for the reason above: a new column lands on a fresh database
-- and silently does nothing on an existing one.
-- One row per provider completion: what the window held, what came back, from whom,
-- how long. `waive usage` rolls these up; the telemetry sinks see the same record as
-- an event. Errors are rows too (`outcome` != 'ok'), so a failing endpoint shows up in
-- the rollup rather than vanishing from it.
CREATE TABLE IF NOT EXISTS usage_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        TEXT NOT NULL,
    ts                TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model             TEXT NOT NULL,
    role              TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
    duration_ms       REAL NOT NULL DEFAULT 0,
    outcome           TEXT NOT NULL DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);

-- Which sessions have been distilled into memory (waive memory distill), so a session
-- is never distilled twice and a resumed one is distilled only for what it added. A
-- row with `error` set still counts as attempted.
CREATE TABLE IF NOT EXISTS session_digests (
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    ts              TEXT NOT NULL,
    model           TEXT,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    facts_added     INTEGER NOT NULL DEFAULT 0,
    proposals       INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    PRIMARY KEY (session_id)
);

CREATE TABLE IF NOT EXISTS message_flags (
    message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    flag            TEXT NOT NULL,
    PRIMARY KEY (message_id, flag)
);

-- What a native provider wire needs back to continue an assistant turn: Anthropic's
-- signed thinking blocks, Gemini's thought signatures, Bedrock's reasoning signature.
-- Opaque to ramp, keyed by wire, replayed by `Message.to_openai`. A table for the
-- same reason as the flags above.
CREATE TABLE IF NOT EXISTS message_provider_state (
    message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    key             TEXT NOT NULL,
    value           TEXT NOT NULL,
    PRIMARY KEY (message_id, key)
);

-- What an old message is sent as instead of its content, once it is worth less than
-- the tokens it costs. A separate table rather than a rewrite of `messages.content`:
-- `messages_fts` is maintained by triggers on that column, so rewriting it in place
-- would re-index the stub and make the original unfindable -- breaking the very
-- `session_search` recovery the stub points at. It would also destroy the original
-- before `waive archive` had synced it, and `to_archive()` is meant to be lossless.
-- Keeping both means a stub is reversible: delete the row and the message is whole.
CREATE TABLE IF NOT EXISTS message_stubs (
    message_id      INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('result', 'args', 'duplicate')),
    stub            TEXT NOT NULL,
    original_chars  INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_message_stubs_session ON message_stubs(session_id);

-- One row per compaction attempt, opened before the work and closed after it.
--
-- The order is the point: the row is written first and `finished_at` set last, so a
-- crash or a kill mid-compaction leaves a row with no finish -- a detectable orphan --
-- rather than a completion record that falsely claims the work landed. It also makes
-- the one request compaction makes reconstructable: a summariser that silently returned
-- nothing did so for a whole session, and the only trace was a warning in a log file.
--
-- A new table, not new columns on an existing one: `CREATE TABLE IF NOT EXISTS` re-runs
-- on every `open()` and so lands on databases that already exist, while a new column
-- would work on a fresh database and silently do nothing on a real one.
CREATE TABLE IF NOT EXISTS compaction_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    trigger         TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    model           TEXT,
    max_tokens      INTEGER,
    thinking        INTEGER,
    messages_before INTEGER,
    messages_after  INTEGER,
    summary_chars   INTEGER,
    error           TEXT
);

-- Facts about the request that produced an assistant message, which the message itself
-- cannot carry.
--
-- "Model-visible means logged": anything reaching a model request should be
-- reconstructable afterwards. Three things were not. Whether thinking was disabled is a
-- per-request decision with a large effect on the reply and was unrecoverable. The tool
-- schemas ride on every request and measure ~3,400 tokens against the tool set, and the
-- offered set is *not* stable within a session -- `registry.available()` filters on
-- service-probe TTLs and live permission policy -- so a digest says when it changed.
--
-- A digest rather than the payload: the schemas are large, repeat every turn, and would
-- be indexed by `messages_fts` if they lived in a message.
CREATE TABLE IF NOT EXISTS request_facts (
    message_id      INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    key             TEXT NOT NULL,
    value           TEXT NOT NULL,
    PRIMARY KEY (message_id, key)
);

-- How far each session has been exported to the git archive. A table rather than a
-- state file: it shares a connection with the messages it describes, so "read up to N,
-- record N" cannot interleave with a concurrent write; it gets ON DELETE CASCADE
-- cleanup for free; and it is per-profile automatically, because the database is.
--
-- Note this is a NEW table, deliberately. CREATE TABLE IF NOT EXISTS re-runs on every
-- open(), so it appears on databases that already exist. A new *column* would not --
-- there is no ALTER TABLE path anywhere and SCHEMA_VERSION is written but never read,
-- so a column addition works on a fresh database and silently does nothing on a real
-- one. See tests/test_archive.py::test_a_new_table_appears_in_an_existing_database.
-- One session's task list, replaced whole on every change. The in-memory TodoList
-- stayed authoritative for a turn; this exists because a resumed session used to come
-- back with an empty list -- for a build spanning days, the task list restarted from
-- nothing each morning. Replaced-whole, not row-diffed: the list is small (a handful
-- of lines), ordering is the content, and partial updates would be a sync protocol
-- for a grocery list.
CREATE TABLE IF NOT EXISTS todos (
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    text            TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('pending','in_progress','completed')),
    PRIMARY KEY (session_id, position)
);

-- The plan → action handoff's durable record. One row per exit_plan proposal;
-- `approved` rows carry the preset execution landed on, and the newest approved row
-- is restored onto the live loop at session start so the per-turn plan note survives
-- a resume. Status `done` when the seeded task list completed or /plan done cleared it.
CREATE TABLE IF NOT EXISTS plans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('proposed','approved','done')),
    landed_preset TEXT,
    created_at    TEXT NOT NULL,
    decided_at    TEXT
);

CREATE TABLE IF NOT EXISTS archive_state (
    session_id      TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    path            TEXT NOT NULL DEFAULT '',
    exported_at     TEXT NOT NULL
);
"""


#: SQL that takes a database from version N-1 to N, keyed by N. Statements are
#: separated by `;` at the end of a line. A table whose CHECK changes is rebuilt:
#: SQLite cannot alter a constraint in place.
SCHEMA_MIGRATIONS: dict[int, str] = {
    # permission_events.reason gains `reviewer_veto` (a reviewer model refused a call).
    2: """
CREATE TABLE permission_events_v2 (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    subagent_session_id TEXT,
    ts                  TEXT NOT NULL,
    tool                TEXT,
    action              TEXT NOT NULL,
    resource            TEXT,
    mode                TEXT NOT NULL,
    allowed             INTEGER NOT NULL,
    reason              TEXT NOT NULL CHECK (reason IN (
                            'preset_allow','preset_deny','rule_match','session_grant',
                            'user_allowed','user_denied','no_handler','non_interactive',
                            'risk_finding','hook_blocked','reviewer_veto')),
    prompted            INTEGER NOT NULL DEFAULT 0,
    findings            TEXT NOT NULL DEFAULT '',
    detail              TEXT
);
INSERT INTO permission_events_v2 SELECT * FROM permission_events;
DROP TABLE permission_events;
ALTER TABLE permission_events_v2 RENAME TO permission_events;
CREATE INDEX IF NOT EXISTS idx_permission_events_session ON permission_events(session_id, id);
""",
}


def _statements(script: str) -> list[str]:
    return [part.strip() for part in script.split(";\n") if part.strip()]


class InboxStatus(StrEnum):
    PENDING = "pending"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    ABANDONED = "abandoned"


# The opening words of `terminal.CommandResult.render` for a killed command. Matched as
# text because the inbox stores the rendered result, not the metadata -- and pinned by a
# test so the two cannot drift apart silently.
TIMEOUT_MARKER = "Command timed out after"


class InboxKind(StrEnum):
    PROMPT = "prompt"
    TOOL_CALL = "tool_call"


@dataclass(slots=True)
class Session:
    id: str
    title: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    model: str | None = None
    workdir: str | None = None
    profile: str = "default"
    archived: bool = False


def session_to_archive(session: Session, kind: str) -> dict[str, Any]:
    """The header line of a session's archive file.

    ``kind`` distinguishes a conversation someone had from a subagent transcript ramp
    generated for itself, so a later pass can filter without re-deriving it from the
    title.
    """
    return {
        "type": "session",
        "v": ARCHIVE_VERSION,
        "id": session.id,
        "kind": kind,
        "title": session.title,
        "model": session.model,
        "workdir": session.workdir,
        "profile": session.profile,
        "archived": session.archived,
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
    }


@dataclass(slots=True)
class InboxEntry:
    id: int
    session_id: str
    kind: InboxKind
    payload: dict[str, Any]
    status: InboxStatus
    result: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # Written since the table existed, read by nobody until command timings needed it.
    completed_at: datetime | None = None

    @property
    def duration_ms(self) -> float | None:
        """How long the call took, or None if it never settled."""
        if self.completed_at is None:
            return None
        return (self.completed_at - self.created_at).total_seconds() * 1000


@dataclass(slots=True)
class SessionDigest:
    session_id: str
    ts: str
    model: str | None
    last_message_id: int
    facts_added: int
    proposals: int
    error: str | None


@dataclass(slots=True)
class UsageRecord:
    session_id: str
    ts: str
    provider: str
    model: str
    role: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    duration_ms: float = 0.0
    outcome: str = "ok"


@dataclass(slots=True)
class DelegationRow:
    """One day's `delegate` calls by the main agents."""

    day: str
    calls: int = 0
    subagents: int = 0
    background: int = 0
    writing: int = 0


@dataclass(slots=True)
class UsageRow:
    key: str
    requests: int
    failures: int
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    duration_ms: float
    last: str


@dataclass(slots=True)
class PermissionRecord:
    """One row of the permission audit."""

    id: int
    session_id: str
    subagent_session_id: str | None
    ts: datetime
    tool: str | None
    action: str
    resource: str | None
    mode: str
    allowed: bool
    reason: str
    prompted: bool
    findings: tuple[str, ...]
    detail: str | None


@dataclass(slots=True)
class CheckpointRecord:
    """A persisted working-tree snapshot."""

    id: int
    session_id: str
    tree: str
    label: str = ""
    files_tracked: int = 0
    workdir: str | None = None
    prompt: str = ""
    restored: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def short(self) -> str:
        return self.tree[:12]


@dataclass(slots=True)
class SearchHit:
    session_id: str
    message_id: int
    role: Role
    snippet: str
    created_at: datetime
    session_title: str | None = None


def _count(row: Any) -> int:
    """A COUNT(*) result. `fetchone()` is typed Optional and a count always has a row,
    but "always" is what every crash on a renamed table said first."""
    return int(row["n"]) if row is not None else 0


_W = TypeVar("_W")
_P = ParamSpec("_P")


def _writes(
    method: Callable[Concatenate[SessionStore, _P], Coroutine[Any, Any, _W]],
) -> Callable[Concatenate[SessionStore, _P], Coroutine[Any, Any, _W]]:
    """Mark a store method as a write: it runs holding the store's write lock.

    One aiosqlite connection is shared by the main loop, every subagent, the archiver
    and the permission sink, and sqlite3's implicit transaction is per *connection*.
    A multi-statement write yields at each `await`, so another coroutine's `commit()`
    could land half of it -- or its failure could leave a pending DELETE for the next
    writer to commit. Holding one lock from the first statement to the commit makes
    each write method a transaction, and anything a method leaves uncommitted (a
    swallowed IntegrityError) is rolled back when the outermost writer exits.
    """

    @functools.wraps(method)
    async def wrapper(self: SessionStore, *args: _P.args, **kwargs: _P.kwargs) -> _W:
        async with self._writing():
            return await method(self, *args, **kwargs)

    return wrapper


class SessionStore:
    """Async SQLite persistence for sessions, messages and the durable inbox."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._was_closed = False
        self._write_lock: asyncio.Lock | None = None
        self._writer: asyncio.Task[Any] | None = None
        self._depth = 0

    @contextlib.asynccontextmanager
    async def _writing(self) -> AsyncIterator[None]:
        """The write lock, re-entrant for the task holding it."""
        task = asyncio.current_task()
        if self._writer is not None and self._writer is task:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        async with self._write_lock:
            self._writer, self._depth = task, 1
            try:
                yield
            finally:
                self._depth = 0
                self._writer = None
                if self._db is not None and self._db.in_transaction:
                    with contextlib.suppress(Exception):
                        await self._db.rollback()

    async def _commit(self) -> None:
        """Commit -- unless an enclosing `transaction()` will."""
        if self._depth <= 1:
            await self.db.commit()

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Several writes as one: committed together, or rolled back together."""
        async with self._writing():
            outermost = self._depth == 1
            try:
                yield self.db
            except BaseException:
                if outermost:
                    with contextlib.suppress(Exception):
                        await self.db.rollback()
                raise
            if outermost:
                await self.db.commit()

    async def open(self) -> SessionStore:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row

        # WAL lets a reader (the TUI's session list) run while a turn writes.
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        # WAL allows concurrent readers, not writers. Without a busy_timeout the
        # archive loop's write races a live turn's and gets SQLITE_BUSY instantly
        # ("database is locked", observed live); with one, it waits its turn.
        await self._db.execute("PRAGMA busy_timeout=5000")
        existing = await self._stored_version()
        await self._db.executescript(SCHEMA)
        if existing is None:
            # A fresh database: SCHEMA is already the latest shape.
            await self._db.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            await self._db.commit()
        elif existing < SCHEMA_VERSION:
            await self._migrate(existing)
        return self

    async def _stored_version(self) -> int | None:
        """The schema version recorded in this file, or None for a new database."""
        assert self._db is not None
        try:
            async with self._db.execute("SELECT value FROM meta WHERE key = 'schema_version'") as cursor:
                row = await cursor.fetchone()
        except sqlite3.OperationalError:
            return None  # no meta table: nothing was ever created here
        if row is None:
            # Tables but no version row predates the row's introduction: version 1.
            async with self._db.execute(
                "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name='sessions'"
            ) as cursor:
                return 1 if _count(await cursor.fetchone()) else None
        return int(row["value"])

    async def _migrate(self, version: int) -> None:
        """Bring an older database up to `SCHEMA_VERSION`, one step at a time.

        `CREATE TABLE IF NOT EXISTS` could add tables and nothing else: a new column or
        a widened CHECK silently did nothing on every existing database, which is why
        `permission_events.reason` was frozen. Each step runs in its own transaction
        after a `VACUUM INTO` copy of the file, so a failed step leaves the database
        as it was and a backup beside it.
        """
        assert self._db is not None
        backup = self.path.with_name(f"{self.path.name}.bak-v{version}")
        if not backup.exists():
            with contextlib.suppress(sqlite3.Error):
                await self._db.execute("VACUUM INTO ?", (str(backup),))
        while version < SCHEMA_VERSION:
            step = SCHEMA_MIGRATIONS[version + 1]
            await self._db.execute("BEGIN IMMEDIATE")
            try:
                for statement in _statements(step):
                    await self._db.execute(statement)
                await self._db.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (str(version + 1),),
                )
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise
            log.info("session database migrated to schema %d", version + 1)
            version += 1

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None
            self._was_closed = True

    async def __aenter__(self) -> SessionStore:
        return await self.open()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            # Two very different bugs share this symptom; the message must not lie
            # about which. A double `aclose()` reported "was never awaited" for a
            # store that had simply been closed -- twice, the day it was diagnosed.
            if self._was_closed:
                raise RuntimeError("SessionStore is closed")
            raise RuntimeError("SessionStore.open() was never awaited")
        return self._db

    # --- sessions ------------------------------------------------------------------

    @_writes
    async def create_session(
        self,
        workdir: str | None = None,
        profile: str = "default",
        model: str | None = None,
        title: str | None = None,
        session_id: str | None = None,
    ) -> Session:
        session = Session(
            id=session_id or uuid.uuid4().hex[:16],
            title=title,
            model=model,
            workdir=workdir,
            profile=profile,
        )
        await self.db.execute(
            "INSERT INTO sessions(id, title, created_at, updated_at, model, workdir, profile)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                session.id,
                session.title,
                session.created_at.isoformat(),
                session.updated_at.isoformat(),
                session.model,
                session.workdir,
                session.profile,
            ),
        )
        await self._commit()
        return session

    async def get_session(self, session_id: str) -> Session | None:
        async with self.db.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_session(row) if row else None

    async def list_sessions(
        self, limit: int = 20, profile: str | None = None, include_archived: bool = False
    ) -> list[Session]:
        query = "SELECT * FROM sessions WHERE 1=1"
        params: list[Any] = []
        if profile is not None:
            query += " AND profile = ?"
            params.append(profile)
        if not include_archived:
            query += " AND archived = 0"
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)

        async with self.db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_session(row) for row in rows]

    @_writes
    async def touch_session(
        self, session_id: str, *, title: str | None = None, model: str | None = None
    ) -> None:
        sets = ["updated_at = ?"]
        params: list[Any] = [datetime.now(UTC).isoformat()]
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        if model is not None:
            sets.append("model = ?")
            params.append(model)
        params.append(session_id)

        await self.db.execute(
            f"UPDATE sessions SET {', '.join(sets)} WHERE id = ?", params
        )
        await self._commit()

    @_writes
    async def delete_session(self, session_id: str) -> None:
        await self.db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        await self._commit()

    @_writes
    async def archive_session(self, session_id: str) -> None:
        await self.db.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (session_id,))
        await self._commit()

    # --- messages ------------------------------------------------------------------

    @_writes
    async def add_message(self, session_id: str, message: Message) -> Message:
        message.session_id = session_id
        cursor = await self.db.execute(
            "INSERT INTO messages(session_id, role, content, reasoning, tool_calls,"
            " tool_call_id, is_error, model, tokens, hidden, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                message.role.value,
                message.content,
                message.reasoning,
                message.encode_tool_calls(),
                message.tool_call_id,
                int(message.is_error),
                message.model,
                message.tokens,
                int(message.hidden),
                message.created_at.isoformat(),
            ),
        )
        message.id = cursor.lastrowid
        if message.synthetic:
            await self.db.execute(
                "INSERT OR IGNORE INTO message_flags(message_id, flag) VALUES (?, 'synthetic')",
                (message.id,),
            )
        if message.provider_state:
            await self.db.executemany(
                "INSERT OR REPLACE INTO message_provider_state(message_id, key, value)"
                " VALUES (?,?,?)",
                [(message.id, key, value) for key, value in message.provider_state.items()],
            )
        await self.db.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (datetime.now(UTC).isoformat(), session_id),
        )
        await self._commit()
        return message

    async def get_messages(
        self, session_id: str, offset: int = 0, limit: int = 1000
    ) -> list[Message]:
        """The most recent ``limit`` messages, oldest first.

        **The newest, not the oldest.** This selected `ORDER BY m.id LIMIT 1000 OFFSET 0`,
        so once a session passed a thousand rows the agent loop was handed the *first*
        thousand on every iteration, for the rest of the session: never the current
        prompt, never the latest tool results, never the compaction summary. Compaction
        hides rows rather than deleting them, so hidden messages consumed the budget too
        and brought the cliff closer. One real session reached 5,323 messages, which
        means 4,323 of them were invisible to the model that was supposedly reading them.

        At roughly two messages an iteration the wall arrived around iteration 500 --
        precisely the length of run this harness exists to do.

        ``offset`` skips that many of the newest, so paging walks backwards through the
        transcript. No caller passes it; the parameter is kept because the signature is
        public.
        """
        async with self.db.execute(
            "SELECT * FROM ("
            "  SELECT m.*, f.flag IS NOT NULL AS synthetic FROM messages m"
            "  LEFT JOIN message_flags f"
            "  ON f.message_id = m.id AND f.flag = 'synthetic'"
            "  WHERE m.session_id = ? ORDER BY m.id DESC LIMIT ? OFFSET ?"
            ") ORDER BY id",
            (session_id, limit, offset),
        ) as cursor:
            rows = await cursor.fetchall()
        return await self._with_state([_row_to_message(row) for row in rows])

    async def _with_state(self, messages: list[Message]) -> list[Message]:
        """Attach `message_provider_state` and `message_stubs` rows. Two queries for
        the batch: this runs on every iteration's history load."""
        ids = [m.id for m in messages if m.id is not None]
        if not ids:
            return messages
        marks = ",".join("?" * len(ids))
        by_id = {m.id: m for m in messages}
        async with self.db.execute(
            f"SELECT message_id, key, value FROM message_provider_state"
            f" WHERE message_id IN ({marks})",
            ids,
        ) as cursor:
            for row in await cursor.fetchall():
                by_id[row["message_id"]].provider_state[row["key"]] = row["value"]
        async with self.db.execute(
            f"SELECT message_id, stub FROM message_stubs WHERE message_id IN ({marks})",
            ids,
        ) as cursor:
            for row in await cursor.fetchall():
                by_id[row["message_id"]].stub = row["stub"]
        return messages

    @_writes
    async def record_stubs(self, session_id: str, stubs: list[tuple[int, str, str, int]]) -> None:
        """Send these messages as a stub from now on. `(message_id, kind, stub, chars)`.

        The content is left alone, so the archive, the transcript and the full-text
        index keep the original and `clear_stubs` puts it back.
        """
        if not stubs:
            return
        now = datetime.now(UTC).isoformat()
        await self.db.executemany(
            "INSERT OR REPLACE INTO message_stubs"
            "(message_id, session_id, kind, stub, original_chars, created_at)"
            " VALUES (?,?,?,?,?,?)",
            [(mid, session_id, kind, stub, chars, now) for mid, kind, stub, chars in stubs],
        )
        await self._commit()

    @_writes
    async def clear_stubs(self, session_id: str) -> int:
        """Restore every stubbed message in a session. Returns how many."""
        cursor = await self.db.execute(
            "DELETE FROM message_stubs WHERE session_id = ?", (session_id,)
        )
        await self._commit()
        return int(cursor.rowcount or 0)

    async def stubbed_ids(self, session_id: str) -> set[int]:
        """Which messages are already stubbed, so a pass does not re-cost them."""
        async with self.db.execute(
            "SELECT message_id FROM message_stubs WHERE session_id = ?", (session_id,)
        ) as cursor:
            return {int(row["message_id"]) for row in await cursor.fetchall()}

    # --- archive bookkeeping ---------------------------------------------------------

    async def archive_cursor(self, session_id: str) -> int:
        """The id of the last message exported for this session, or 0."""
        async with self.db.execute(
            "SELECT last_message_id FROM archive_state WHERE session_id = ?",
            (session_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["last_message_id"]) if row else 0

    @_writes
    async def set_archive_cursor(
        self, session_id: str, last_message_id: int, path: str = ""
    ) -> None:
        """Record how far a session has been exported.

        Always called *after* the write it describes has landed. The other order loses
        messages permanently and invisibly: the cursor says done, the file disagrees,
        and nothing ever reads it again.
        """
        await self.db.execute(
            "INSERT INTO archive_state(session_id, last_message_id, path, exported_at)"
            " VALUES (?,?,?,?)"
            " ON CONFLICT(session_id) DO UPDATE SET"
            " last_message_id = excluded.last_message_id,"
            " path = excluded.path, exported_at = excluded.exported_at",
            (session_id, last_message_id, path, datetime.now(UTC).isoformat()),
        )
        await self._commit()

    async def messages_after(
        self, session_id: str, after_id: int, limit: int = 5000
    ) -> list[Message]:
        """Messages newer than ``after_id``, oldest first.

        By id rather than by offset, which is what ``get_messages`` uses: offset
        arithmetic goes wrong the moment anything filters rows out of the middle.
        """
        async with self.db.execute(
            "SELECT m.*, f.flag IS NOT NULL AS synthetic FROM messages m"
            " LEFT JOIN message_flags f"
            " ON f.message_id = m.id AND f.flag = 'synthetic'"
            " WHERE m.session_id = ? AND m.id > ? ORDER BY m.id LIMIT ?",
            (session_id, after_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return await self._with_state([_row_to_message(row) for row in rows])

    async def sessions_pending_archive(
        self, profile: str | None = None, limit: int = 500
    ) -> list[Session]:
        """Sessions with messages newer than their archive cursor, oldest first."""
        sql = (
            "SELECT s.* FROM sessions s"
            " JOIN messages m ON m.session_id = s.id"
            " LEFT JOIN archive_state a ON a.session_id = s.id"
        )
        params: list[Any] = []
        if profile is not None:
            sql += " WHERE s.profile = ?"
            params.append(profile)
        sql += (
            " GROUP BY s.id HAVING MAX(m.id) > COALESCE(a.last_message_id, 0)"
            " ORDER BY s.updated_at LIMIT ?"
        )
        params.append(limit)

        async with self.db.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_session(row) for row in rows]

    async def pending_archive_count(
        self, profile: str | None = None, cap: int = PENDING_ARCHIVE_CAP
    ) -> int:
        """How many messages are waiting to be archived, counted up to ``cap``.

        The number exists to fill a line on the session card, and this ran at every
        session open: a count across every message of every session in the profile,
        which is O(everything ever said) and grows forever because nothing prunes
        `messages`. Stopping at a cap bounds it, and a reader deciding whether to sync
        does not need the difference between five thousand and twelve.
        """
        inner = (
            "SELECT 1 FROM messages m"
            " JOIN sessions s ON s.id = m.session_id"
            " LEFT JOIN archive_state a ON a.session_id = s.id"
            " WHERE m.id > COALESCE(a.last_message_id, 0)"
        )
        params: list[Any] = []
        if profile is not None:
            inner += " AND s.profile = ?"
            params.append(profile)
        inner += " LIMIT ?"
        params.append(cap)

        async with self.db.execute(f"SELECT COUNT(*) AS n FROM ({inner})", params) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def count_messages(self, session_id: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE session_id = ?", (session_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    @_writes
    async def record_request_facts(self, message_id: int, facts: dict[str, str]) -> None:
        """Attach what produced this assistant message: thinking flag, tool digest."""
        if not message_id or not facts:
            return
        await self.db.executemany(
            "INSERT OR REPLACE INTO request_facts (message_id, key, value) VALUES (?, ?, ?)",
            [(message_id, key, value) for key, value in facts.items()],
        )
        await self._commit()

    @_writes
    async def save_todos(self, session_id: str, items: list[tuple[str, str]]) -> None:
        """Replace the session's task list. Called on every todo mutation.

        Best-effort by design: a context whose session has no row (ad-hoc tool runs,
        some tests) hits the FOREIGN KEY and there is simply nothing to persist
        against -- the in-memory list keeps working exactly as it did before
        persistence existed. Failing the *tool* over bookkeeping would invert the
        priorities.
        """
        try:
            await self.db.execute("DELETE FROM todos WHERE session_id = ?", (session_id,))
            await self.db.executemany(
                "INSERT INTO todos (session_id, position, text, state) VALUES (?, ?, ?, ?)",
                [(session_id, i, text, state) for i, (text, state) in enumerate(items)],
            )
            await self._commit()
        except sqlite3.IntegrityError:
            log.debug("todos not persisted: no session row for %s", session_id)

    async def load_todos(self, session_id: str) -> list[tuple[str, str]]:
        """The session's task list, in order. Empty for a fresh session."""
        cursor = await self.db.execute(
            "SELECT text, state FROM todos WHERE session_id = ? ORDER BY position",
            (session_id,),
        )
        rows = await cursor.fetchall()
        return [(row[0], row[1]) for row in rows]

    @_writes
    async def add_plan(
        self,
        session_id: str,
        *,
        title: str,
        body: str,
        status: str = "proposed",
        landed_preset: str | None = None,
    ) -> int:
        """Record a plan proposal or approval. Returns the row id.

        Best-effort like `save_todos`: a session with no row (ad-hoc contexts, some
        tests) has nothing to record against, and the handoff must not fail over
        bookkeeping.
        """
        now = datetime.now(UTC).isoformat()
        try:
            cursor = await self.db.execute(
                "INSERT INTO plans (session_id, title, body, status, landed_preset, "
                "created_at, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id, title, body, status, landed_preset, now,
                    now if status != "proposed" else None,
                ),
            )
            await self._commit()
            return int(cursor.lastrowid or 0)
        except sqlite3.IntegrityError:
            log.debug("plan not recorded: no session row for %s", session_id)
            return 0

    @_writes
    async def set_plan_status(self, plan_id: int, status: str) -> None:
        if not plan_id:
            return
        await self.db.execute(
            "UPDATE plans SET status = ?, decided_at = ? WHERE id = ?",
            (status, datetime.now(UTC).isoformat(), plan_id),
        )
        await self._commit()

    async def active_plan(self, session_id: str) -> tuple[int, str, str] | None:
        """The newest approved plan as ``(id, title, body)``, or None."""
        cursor = await self.db.execute(
            "SELECT id, title, body FROM plans WHERE session_id = ? AND "
            "status = 'approved' ORDER BY id DESC LIMIT 1",
            (session_id,),
        )
        row = await cursor.fetchone()
        return (row[0], row[1], row[2]) if row else None

    @_writes
    async def begin_compaction(self, session_id: str, trigger: str) -> int:
        """Open a compaction record and return its id. Committed before the work starts."""
        cursor = await self.db.execute(
            "INSERT INTO compaction_runs (session_id, trigger, started_at) "
            "VALUES (?, ?, ?)",
            (session_id, trigger, datetime.now(UTC).isoformat()),
        )
        await self._commit()
        return int(cursor.lastrowid or 0)

    @_writes
    async def finish_compaction(
        self,
        run_id: int,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
        messages_before: int | None = None,
        messages_after: int | None = None,
        summary_chars: int | None = None,
        error: str | None = None,
    ) -> None:
        """Close a compaction record. Last, so an interrupted run stays visibly open."""
        await self.db.execute(
            "UPDATE compaction_runs SET finished_at = ?, model = ?, max_tokens = ?, "
            "thinking = ?, messages_before = ?, messages_after = ?, summary_chars = ?, "
            "error = ? WHERE id = ?",
            (
                datetime.now(UTC).isoformat(), model, max_tokens,
                None if thinking is None else int(thinking),
                messages_before, messages_after, summary_chars, error, run_id,
            ),
        )
        await self._commit()

    async def interrupted_compactions(self, session_id: str) -> list[int]:
        """Compaction records opened and never closed -- a crash mid-operation."""
        cursor = await self.db.execute(
            "SELECT id FROM compaction_runs WHERE session_id = ? AND finished_at IS NULL",
            (session_id,),
        )
        return [int(row[0]) for row in await cursor.fetchall()]

    @_writes
    async def flag_messages(self, message_ids: list[int], flag: str) -> None:
        """Record why rows were hidden (e.g. TRIMMED_FLAG) -- new rows in the
        existing message_flags table, zero schema change."""
        if not message_ids:
            return
        await self.db.executemany(
            "INSERT OR IGNORE INTO message_flags (message_id, flag) VALUES (?, ?)",
            [(mid, flag) for mid in message_ids],
        )
        await self._commit()

    @_writes
    async def hide_messages(self, message_ids: list[int]) -> None:
        """Mark messages invisible to the model, keeping them in the transcript.

        Compaction uses this instead of DELETE so the user can still scroll back
        through what actually happened.
        """
        if not message_ids:
            return
        placeholders = ",".join("?" * len(message_ids))
        await self.db.execute(
            f"UPDATE messages SET hidden = 1 WHERE id IN ({placeholders})", message_ids
        )
        await self._commit()

    async def search(
        self, query: str, limit: int = 20, session_id: str | None = None
    ) -> list[SearchHit]:
        """Full-text search across messages."""
        sql = (
            "SELECT m.id, m.session_id, m.role, m.created_at, s.title AS session_title,"
            " snippet(messages_fts, 0, '[', ']', '…', 16) AS snippet"
            " FROM messages_fts f"
            " JOIN messages m ON m.id = f.rowid"
            " JOIN sessions s ON s.id = m.session_id"
            " LEFT JOIN message_flags mf"
            " ON mf.message_id = m.id AND mf.flag = 'synthetic'"
            # A compaction summary would otherwise surface as a second hit for content
            # the original messages already match -- they are hidden from the model, not
            # deleted, so they are still indexed.
            " WHERE messages_fts MATCH ? AND mf.message_id IS NULL"
        )
        params: list[Any] = [_escape_fts(query)]
        if session_id is not None:
            sql += " AND m.session_id = ?"
            params.append(session_id)
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)

        try:
            async with self.db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
        except aiosqlite.OperationalError as exc:
            # A malformed FTS expression is user input, not a bug.
            log.debug("fts query %r rejected: %s", query, exc)
            return []

        return [
            SearchHit(
                session_id=row["session_id"],
                message_id=row["id"],
                role=Role(row["role"]),
                snippet=row["snippet"],
                created_at=_parse_dt(row["created_at"]),
                session_title=row["session_title"],
            )
            for row in rows
        ]

    # --- checkpoints ----------------------------------------------------------------

    @_writes
    async def add_checkpoint(
        self,
        session_id: str,
        tree: str,
        *,
        label: str = "",
        files_tracked: int = 0,
        workdir: str | None = None,
        prompt: str = "",
    ) -> int:
        cursor = await self.db.execute(
            "INSERT INTO checkpoints(session_id, tree, label, files_tracked, workdir,"
            " prompt, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                session_id,
                tree,
                label,
                files_tracked,
                workdir,
                prompt,
                datetime.now(UTC).isoformat(),
            ),
        )
        await self._commit()
        return int(cursor.lastrowid or 0)

    async def list_checkpoints(
        self, session_id: str | None = None, limit: int = 20
    ) -> list[CheckpointRecord]:
        """Most recent first."""
        query = "SELECT * FROM checkpoints"
        params: list[Any] = []
        if session_id is not None:
            query += " WHERE session_id = ?"
            params.append(session_id)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        async with self.db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_checkpoint(row) for row in rows]

    async def latest_checkpoint(self, session_id: str | None = None) -> CheckpointRecord | None:
        found = await self.list_checkpoints(session_id, limit=1)
        return found[0] if found else None

    async def get_checkpoint(self, checkpoint_id: int) -> CheckpointRecord | None:
        async with self.db.execute(
            "SELECT * FROM checkpoints WHERE id = ?", (checkpoint_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_checkpoint(row) if row else None

    @_writes
    async def mark_checkpoint_restored(self, checkpoint_id: int) -> None:
        await self.db.execute(
            "UPDATE checkpoints SET restored = 1 WHERE id = ?", (checkpoint_id,)
        )
        await self._commit()

    # --- durable inbox -------------------------------------------------------------

    async def admit_prompt(self, session_id: str, text: str) -> int:
        return await self._admit(session_id, InboxKind.PROMPT, {"text": text})

    async def record_tool_call(
        self, session_id: str, call_id: str, name: str, arguments: dict[str, Any]
    ) -> int:
        """Write a tool call before it executes.

        The row is created as ``executing`` in one step: a separate pending->executing
        transition would leave a window where a crash is indistinguishable from a call
        that never started.
        """
        return await self._admit(
            session_id,
            InboxKind.TOOL_CALL,
            {"call_id": call_id, "name": name, "arguments": arguments},
            status=InboxStatus.EXECUTING,
        )

    @_writes
    async def _admit(
        self,
        session_id: str,
        kind: InboxKind,
        payload: dict[str, Any],
        status: InboxStatus = InboxStatus.PENDING,
    ) -> int:
        cursor = await self.db.execute(
            "INSERT INTO durable_inbox(session_id, kind, payload, status, created_at)"
            " VALUES (?,?,?,?,?)",
            (
                session_id,
                kind.value,
                json.dumps(payload),
                status.value,
                datetime.now(UTC).isoformat(),
            ),
        )
        await self._commit()
        return int(cursor.lastrowid or 0)

    @_writes
    async def complete_entry(
        self, entry_id: int, result: str | None = None, failed: bool = False
    ) -> None:
        await self.db.execute(
            "UPDATE durable_inbox SET status = ?, result = ?, completed_at = ? WHERE id = ?",
            (
                (InboxStatus.FAILED if failed else InboxStatus.COMPLETED).value,
                result,
                datetime.now(UTC).isoformat(),
                entry_id,
            ),
        )
        await self._commit()

    # --- permission audit ------------------------------------------------------------

    @_writes
    async def record_digest(
        self,
        session_id: str,
        *,
        model: str | None,
        last_message_id: int,
        facts_added: int,
        proposals: int,
        error: str | None = None,
    ) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO session_digests(session_id, ts, model, last_message_id,"
            " facts_added, proposals, error) VALUES (?,?,?,?,?,?,?)",
            (
                session_id, datetime.now(UTC).isoformat(), model, last_message_id,
                facts_added, proposals, error,
            ),
        )
        await self._commit()

    async def digest_for(self, session_id: str) -> SessionDigest | None:
        async with self.db.execute(
            "SELECT * FROM session_digests WHERE session_id = ?", (session_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return SessionDigest(
            session_id=row["session_id"], ts=row["ts"], model=row["model"],
            last_message_id=int(row["last_message_id"]), facts_added=int(row["facts_added"]),
            proposals=int(row["proposals"]), error=row["error"],
        )

    @_writes
    async def record_usage(self, usage: UsageRecord) -> None:
        """One provider completion. Best-effort, like the permission audit."""
        try:
            await self.db.execute(
                "INSERT INTO usage_events(session_id, ts, provider, model, role, prompt_tokens,"
                " completion_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,"
                " duration_ms, outcome) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    usage.session_id, usage.ts, usage.provider, usage.model, usage.role,
                    usage.prompt_tokens, usage.completion_tokens, usage.cache_read_tokens,
                    usage.cache_write_tokens, usage.reasoning_tokens, usage.duration_ms,
                    usage.outcome,
                ),
            )
            await self._commit()
        except aiosqlite.Error as exc:
            log.debug("usage not recorded for %s: %s", usage.session_id, exc)

    async def usage_rollup(
        self, *, since: datetime | None = None, by: str = "model"
    ) -> list[UsageRow]:
        """Totals grouped by `model`, `day`, `session` or `role`, newest group last.

        `role` is the role and the model that served it -- "subagent · lan/qwen" --
        which is the only way to see from the record whether subagents really ran on a
        different model from the main agent.
        """
        key = {
            "model": "provider || '/' || model",
            "day": "substr(ts, 1, 10)",
            "session": "session_id",
            "role": "COALESCE(role, 'main') || ' · ' || provider || '/' || model",
        }[by]
        where = "WHERE ts >= ?" if since is not None else ""
        params: tuple[Any, ...] = (since.isoformat(),) if since is not None else ()
        async with self.db.execute(
            f"SELECT {key} AS k, COUNT(*) AS requests,"
            " SUM(CASE WHEN outcome = 'ok' THEN 0 ELSE 1 END) AS failures,"
            " SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c,"
            " SUM(cache_read_tokens) AS cr, SUM(cache_write_tokens) AS cw,"
            " SUM(reasoning_tokens) AS r, SUM(duration_ms) AS d, MAX(ts) AS last"
            f" FROM usage_events {where} GROUP BY k ORDER BY last",
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            UsageRow(
                key=str(row["k"]), requests=int(row["requests"]), failures=int(row["failures"] or 0),
                prompt_tokens=int(row["p"] or 0), completion_tokens=int(row["c"] or 0),
                cache_read_tokens=int(row["cr"] or 0), cache_write_tokens=int(row["cw"] or 0),
                reasoning_tokens=int(row["r"] or 0), duration_ms=float(row["d"] or 0.0),
                last=str(row["last"] or ""),
            )
            for row in rows
        ]

    async def delegation_rollup(self, *, since: datetime | None = None) -> list[DelegationRow]:
        """`delegate` calls per day: how many, how many subagents, how many ran in the
        background and how many wrote. Read from the stored assistant messages, which
        are kept, rather than `durable_inbox`, which is pruned."""
        where = "AND created_at >= ?" if since is not None else ""
        params: tuple[Any, ...] = (since.isoformat(),) if since is not None else ()
        async with self.db.execute(
            "SELECT substr(created_at, 1, 10) AS day, tool_calls FROM messages"
            " WHERE role = 'assistant' AND tool_calls LIKE '%\"delegate\"%'"
            f" {where} ORDER BY id",
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        days: dict[str, DelegationRow] = {}
        for row in rows:
            for call in Message.decode_tool_calls(row["tool_calls"]):
                if call.name != "delegate":
                    continue
                try:
                    args = json.loads(call.arguments) if call.arguments else {}
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                entry = days.setdefault(str(row["day"]), DelegationRow(day=str(row["day"])))
                goals = args.get("goals")
                entry.calls += 1
                entry.subagents += len(goals) if isinstance(goals, list) else 1
                entry.background += 1 if args.get("background") is True else 0
                entry.writing += 1 if args.get("write") is True else 0
        return list(days.values())

    async def friction_report(self, *, since: datetime | None = None) -> FrictionReport:
        """What the harness refused, broke or dead-ended on, in one window.

        The complement to `usage_rollup`: that one counts what the provider cost, this
        one counts what ramp cost. Every number is rows that already existed -- the
        plan-mode collapse of 2026-09-11 had been sitting in these tables for a
        fortnight with nothing that would surface it.
        """
        where = "WHERE created_at >= ?" if since is not None else ""
        stamp: tuple[Any, ...] = (since.isoformat(),) if since is not None else ()

        async with self.db.execute(
            f"SELECT COUNT(*) AS n FROM sessions {where}", stamp
        ) as cursor:
            sessions = _count(await cursor.fetchone())

        # One pass over the window's tool results serves the totals, both rankings and
        # the run length: they are the same rows, and asking four times would be four
        # scans of the table that grows fastest.
        async with self.db.execute(
            # The head is read only for failures, and long enough that normalising a
            # leading path still leaves the sentence behind it: at 120 characters a long
            # path ate the phrase and the same refusal ranked as four different rows.
            "SELECT session_id, is_error, created_at, "
            "CASE WHEN is_error THEN substr(content, 1, 400) ELSE '' END AS head "
            "FROM messages "
            f"WHERE role = 'tool' {'AND created_at >= ?' if since is not None else ''} "
            "ORDER BY session_id, id",
            stamp,
        ) as cursor:
            tool_rows = list(await cursor.fetchall())

        kinds: dict[str, tuple[int, str, str]] = {}
        failures: dict[str, tuple[int, str, str]] = {}
        errors = 0
        commands = 0
        for row in tool_rows:
            if not row["is_error"]:
                continue
            head = str(row["head"] or "")
            if is_command_failure(head):
                # The model ran something and it returned non-zero. Real, and not this
                # report's subject: mixing it in overstated the error rate by a quarter.
                commands += 1
                continue
            errors += 1
            when = str(row["created_at"] or "")[:10]
            tally(kinds, error_kind(head), when)
            tally(failures, failure_key(head), when)
        # Harness failures only, for the same reason the rate is: edit, re-run the
        # check, edit, re-run is the commonest CORRECT workflow there is, and a run of
        # failing test commands inside it is progress, not a wall.
        run, run_session = longest_run(
            (
                str(row["session_id"]),
                bool(row["is_error"]) and not is_command_failure(str(row["head"] or "")),
            )
            for row in tool_rows
        )

        async with self.db.execute(
            "SELECT COUNT(*) AS n FROM ("
            "  SELECT m.role, m.is_error FROM messages m JOIN ("
            "    SELECT session_id, MAX(id) AS last_id FROM messages GROUP BY session_id"
            "  ) t ON m.session_id = t.session_id AND m.id = t.last_id"
            f"  WHERE m.role = 'tool' AND m.is_error = 1 {'AND m.created_at >= ?' if since is not None else ''}"
            ")",
            stamp,
        ) as cursor:
            dead_ends = _count(await cursor.fetchone())

        async with self.db.execute(
            "SELECT COUNT(DISTINCT session_id) AS n FROM permission_events WHERE mode = 'plan'"
            + (" AND ts >= ?" if since is not None else ""),
            stamp,
        ) as cursor:
            plan_sessions = _count(await cursor.fetchone())

        async with self.db.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status IN ('approved','done') THEN 1 ELSE 0 END)"
            f" AS approved FROM plans {where}",
            stamp,
        ) as cursor:
            totals = await cursor.fetchone()
            proposed = _count(totals)
            approved = int(totals["approved"] or 0) if totals is not None else 0

        return FrictionReport(
            since=since.isoformat() if since is not None else "all",
            sessions=sessions,
            tool_calls=len(tool_rows),
            tool_errors=errors,
            command_failures=commands,
            dead_end_sessions=dead_ends,
            longest_error_run=run,
            longest_error_run_session=run_session,
            plan_sessions=plan_sessions,
            plans_proposed=proposed,
            plans_approved=approved,
            errors_by_kind=rank(kinds),
            top_failures=rank(failures),
        )

    @_writes
    async def record_permission_event(
        self, event: Any, *, parent_session_id: str | None = None
    ) -> None:
        """Write one decision. Best-effort: an ad-hoc context has no session row, and
        bookkeeping must never fail the call it describes."""
        session_id = parent_session_id or event.session_id
        if not session_id:
            return
        try:
            await self.db.execute(
                "INSERT INTO permission_events(session_id, subagent_session_id, ts, tool, "
                "action, resource, mode, allowed, reason, prompted, findings, detail) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    event.session_id if parent_session_id else None,
                    event.ts,
                    event.tool_name,
                    event.action,
                    event.resource,
                    event.mode,
                    1 if event.allowed else 0,
                    event.reason,
                    1 if event.prompted else 0,
                    ",".join(event.findings),
                    event.detail,
                ),
            )
            await self._commit()
        except aiosqlite.IntegrityError as exc:
            log.debug("permission event not recorded for %s: %s", session_id, exc)

    async def permission_events(
        self, session_id: str, *, denied_only: bool = False, limit: int = 500
    ) -> list[PermissionRecord]:
        """The audit for one user-visible session, oldest first, subagents included."""
        where = "session_id = ?" + (" AND allowed = 0" if denied_only else "")
        async with self.db.execute(
            f"SELECT * FROM permission_events WHERE {where} ORDER BY id LIMIT ?",
            (session_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_permission(row) for row in rows]

    async def pending_entries(self, session_id: str) -> list[InboxEntry]:
        """Entries left unfinished, oldest first.

        Anything still ``pending`` or ``executing`` when a session is loaded was
        interrupted -- the process died between writing the row and completing it.
        """
        async with self.db.execute(
            "SELECT * FROM durable_inbox WHERE session_id = ? AND status IN (?, ?)"
            " ORDER BY id",
            (session_id, InboxStatus.PENDING.value, InboxStatus.EXECUTING.value),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_entry(row) for row in rows]

    @_writes
    async def abandon_entries(self, entry_ids: list[int]) -> None:
        """Mark interrupted entries as abandoned so recovery is not offered twice."""
        if not entry_ids:
            return
        placeholders = ",".join("?" * len(entry_ids))
        await self.db.execute(
            f"UPDATE durable_inbox SET status = ?, completed_at = ? WHERE id IN ({placeholders})",
            [InboxStatus.ABANDONED.value, datetime.now(UTC).isoformat(), *entry_ids],
        )
        await self._commit()

    async def command_timings(
        self, workdir: str, limit: int = 500
    ) -> list[tuple[str, float, bool]]:
        """How long each past `terminal` call in ``workdir`` took, newest first.

        This data was already here. `record_tool_call` stamps `created_at` before the
        call runs and `complete_entry` stamps `completed_at` after, for every tool call
        ramp has ever made -- so a second history file recording the same thing would be
        a second thing to keep correct. `prune_inbox` trims settled rows past seven days,
        which is exactly the rolling window this wants anyway.

        Only settled rows count: a `pending` or `executing` row is a call that was
        interrupted, and the wall time to a crash is not how long the command takes.

        A run killed by its own timeout comes back flagged rather than dropped. Its
        elapsed time is the timeout, not the work, so it can never be averaged in -- but
        discarding it outright meant a command that *only* ever timed out never
        accumulated a sample, so its ceiling could never rise. It is a lower bound, and
        the caller treats it as one.
        """
        rows: list[tuple[str, float, bool]] = []
        async with self.db.execute(
            "SELECT i.payload, i.created_at, i.completed_at, i.result"
            " FROM durable_inbox i"
            " JOIN sessions s ON s.id = i.session_id"
            " WHERE i.kind = ? AND s.workdir = ? AND i.completed_at IS NOT NULL"
            " AND i.status = ?"
            # The tool name lives in the payload, and filtering it in Python happened
            # *after* LIMIT -- so a busy session returned 500 rows containing almost no
            # terminal calls, and the timing cache never reached MIN_SAMPLES on the one
            # tool it exists for.
            " AND json_extract(i.payload, '$.name') = 'terminal'"
            " ORDER BY i.id DESC LIMIT ?",
            (InboxKind.TOOL_CALL.value, workdir, InboxStatus.COMPLETED.value, limit),
        ) as cursor:
            for row in await cursor.fetchall():
                try:
                    payload = json.loads(row["payload"])
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                command = (payload.get("arguments") or {}).get("command")
                if not isinstance(command, str):
                    continue
                elapsed = (
                    _parse_dt(row["completed_at"]) - _parse_dt(row["created_at"])
                ).total_seconds() * 1000
                if elapsed >= 0:
                    killed = TIMEOUT_MARKER in (row["result"] or "")
                    rows.append((command, elapsed, not killed))
        return rows

    @_writes
    async def prune_inbox(self, session_id: str | None = None, keep_days: int = 7) -> int:
        """Delete settled entries older than ``keep_days``; every session by default.

        Without this the inbox grows forever; the prior implementation leaked every
        prompt row it ever admitted because nothing ever transitioned them.

        **The default is every session because the table is read across sessions.**
        This took a `session_id` and only ever pruned the one being opened, which
        cannot work: a session's rows are all written within its own lifetime, so
        nothing it owns is ever seven days old by the time it next opens -- and
        sessions are opened once. Measured on a real store, 13,309 of 13,795 rows were
        settled and past the policy, and not one session spanned long enough to prune
        anything of its own. `command_timings` joins this table by *workdir*, across
        every session that ever ran there, and documents itself as relying on this
        window; a per-session pruner left it reading five-week-old timings.

        `pending` and `executing` are never touched at any age: those are the rows
        `pending_entries` hands to recovery, and a crashed session may be resumed long
        after the window closes.
        """
        cutoff = datetime.fromtimestamp(time.time() - keep_days * 86400, UTC).isoformat()
        where = "created_at < ? AND status NOT IN (?, ?)"
        params: list[object] = [cutoff, InboxStatus.PENDING.value, InboxStatus.EXECUTING.value]
        if session_id is not None:
            where = "session_id = ? AND " + where
            params.insert(0, session_id)
        cursor = await self.db.execute(f"DELETE FROM durable_inbox WHERE {where}", params)
        await self._commit()
        return cursor.rowcount or 0

    async def inbox_stats(self, session_id: str) -> dict[str, int]:
        async with self.db.execute(
            "SELECT status, COUNT(*) AS n FROM durable_inbox WHERE session_id = ?"
            " GROUP BY status",
            (session_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["status"]: int(row["n"]) for row in rows}


@asynccontextmanager
async def open_store(path: Path) -> AsyncIterator[SessionStore]:
    store = SessionStore(path)
    await store.open()
    try:
        yield store
    finally:
        await store.close()


def _row_to_session(row: aiosqlite.Row) -> Session:
    return Session(
        id=row["id"],
        title=row["title"],
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        model=row["model"],
        workdir=row["workdir"],
        profile=row["profile"],
        archived=bool(row["archived"]),
    )


def _row_to_message(row: aiosqlite.Row) -> Message:
    return Message(
        id=row["id"],
        session_id=row["session_id"],
        role=Role(row["role"]),
        content=row["content"],
        reasoning=row["reasoning"],
        tool_calls=Message.decode_tool_calls(row["tool_calls"]),
        tool_call_id=row["tool_call_id"],
        is_error=bool(row["is_error"]),
        model=row["model"],
        tokens=row["tokens"],
        hidden=bool(row["hidden"]),
        synthetic=_flag(row, "synthetic"),
        created_at=_parse_dt(row["created_at"]),
    )


def _flag(row: aiosqlite.Row, name: str) -> bool:
    """Read an optional column. Not every query joins the flags table."""
    try:
        return bool(row[name])
    except (IndexError, KeyError):
        return False


def _row_to_permission(row: aiosqlite.Row) -> PermissionRecord:
    return PermissionRecord(
        id=int(row["id"]),
        session_id=row["session_id"],
        subagent_session_id=row["subagent_session_id"],
        ts=_parse_dt(row["ts"]),
        tool=row["tool"],
        action=row["action"],
        resource=row["resource"],
        mode=row["mode"],
        allowed=bool(row["allowed"]),
        reason=row["reason"],
        prompted=bool(row["prompted"]),
        findings=tuple(f for f in (row["findings"] or "").split(",") if f),
        detail=row["detail"],
    )


def _row_to_checkpoint(row: aiosqlite.Row) -> CheckpointRecord:
    return CheckpointRecord(
        id=row["id"],
        session_id=row["session_id"],
        tree=row["tree"],
        label=row["label"],
        files_tracked=row["files_tracked"],
        workdir=row["workdir"],
        prompt=row["prompt"],
        restored=bool(row["restored"]),
        created_at=_parse_dt(row["created_at"]),
    )


def _row_to_entry(row: aiosqlite.Row) -> InboxEntry:
    try:
        payload = json.loads(row["payload"])
    except json.JSONDecodeError:
        payload = {}
    return InboxEntry(
        id=row["id"],
        session_id=row["session_id"],
        kind=InboxKind(row["kind"]),
        payload=payload if isinstance(payload, dict) else {},
        status=InboxStatus(row["status"]),
        result=row["result"],
        created_at=_parse_dt(row["created_at"]),
        completed_at=_parse_dt(row["completed_at"]) if row["completed_at"] else None,
    )


def _parse_dt(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return datetime.now(UTC)


def _escape_fts(query: str) -> str:
    """Quote bare terms so user text cannot be read as FTS5 syntax.

    Someone searching for ``foo(bar)`` or ``a-b`` should get results, not a syntax
    error, so each whitespace-separated term is quoted unless it is an operator.
    """
    operators = {"AND", "OR", "NOT", "NEAR"}
    terms = []
    for term in query.split():
        if term.upper() in operators:
            terms.append(term.upper())
        elif term.startswith('"') and term.endswith('"'):
            terms.append(term)
        else:
            escaped = term.replace('"', '""')
            terms.append(f'"{escaped}"')
    return " ".join(terms)
