"""Every permission decision is recorded, under the session that caused it.

`PermissionDecision` used to be returned and dropped: no table, no event, no field.
Now the manager emits a `PermissionEvent` to a sink set at the composition root, the
store keeps it in `permission_events` (written before the decision is returned, like
the inbox row before a tool runs), the loop publishes a `PermissionDecisionEvent`, and
`ramp audit` reads it all back.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ramp.config.schema import Config, PermissionConfig, PermissionRuleConfig
from ramp.file.concurrency import FileStateCache
from ramp.permission.findings import Finding, FindingKind
from ramp.permission.manager import (
    REASONS,
    PermissionEvent,
    PermissionManager,
    PermissionRequest,
    RecordingHandler,
)
from ramp.session.store import SCHEMA, SessionStore
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


class Sink:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[PermissionEvent] = []
        self.fail = fail

    async def __call__(self, event: PermissionEvent) -> None:
        if self.fail:
            raise RuntimeError("sink is broken")
        self.events.append(event)


def manager(config: PermissionConfig | None = None, **kwargs) -> tuple[PermissionManager, Sink]:  # type: ignore[no-untyped-def]
    sink = Sink()
    m = PermissionManager(config or PermissionConfig(mode="dev"), **kwargs)
    m.set_sink(sink)
    return m, sink


def request(*kinds: str, resource: str = "git push", policy: str = "ask") -> PermissionRequest:
    return PermissionRequest(
        action="bash", resource=resource, tool_name="terminal",
        findings=tuple(Finding(FindingKind(k), policy) for k in kinds),  # type: ignore[arg-type]
    )


class TestReasons:
    """One test per path, asserting the decision and the event agree."""

    async def check(self, m: PermissionManager, sink: Sink, req: PermissionRequest, allowed: bool, reason: str, prompted: bool) -> None:
        decision = await m.check_request(req, session_id="s1")
        assert (decision.allowed, decision.reason_code, decision.prompted) == (allowed, reason, prompted)
        event = sink.events[-1]
        assert (event.allowed, event.reason, event.prompted, event.session_id) == (allowed, reason, prompted, "s1")
        assert event.findings == req.kinds and event.action == req.action

    async def test_preset_auto(self) -> None:
        m, sink = manager(PermissionConfig(mode="auto"))
        await self.check(m, sink, request(resource="ls"), True, "preset_allow", False)

    async def test_preset_deny(self) -> None:
        m, sink = manager(PermissionConfig(mode="plan"), non_interactive=True)
        await self.check(m, sink, PermissionRequest(action="delete", resource="x"), False, "preset_deny", False)

    async def test_rule_match_auto_and_deny(self) -> None:
        rules = [
            PermissionRuleConfig(action="bash", policy="auto", path_pattern="ls*"),
            PermissionRuleConfig(action="bash", policy="deny", path_pattern="rm*"),
        ]
        m, sink = manager(PermissionConfig(mode="dev", rules=rules), non_interactive=True)
        await self.check(m, sink, request(resource="ls -la"), True, "rule_match", False)
        await self.check(m, sink, request(resource="rm x"), False, "rule_match", False)

    async def test_rule_ask_then_user_allows(self) -> None:
        rules = [PermissionRuleConfig(action="bash", policy="ask")]
        m, sink = manager(PermissionConfig(mode="auto", rules=rules), handler=RecordingHandler(answer=True))
        await self.check(m, sink, request(resource="ls"), True, "user_allowed", True)

    async def test_user_denies(self) -> None:
        m, sink = manager(handler=RecordingHandler(answer=False))
        await self.check(m, sink, request(), False, "user_denied", True)

    async def test_remembered_grant(self) -> None:
        m, sink = manager(handler=RecordingHandler(answer=True, remember=True))
        await m.check_request(request(), session_id="s1")
        await self.check(m, sink, request(), True, "session_grant", False)

    async def test_remembered_denial(self) -> None:
        m, sink = manager(non_interactive=True)
        m.scope.remember("bash", "git push", False)
        await self.check(m, sink, request(), False, "user_denied", False)

    async def test_no_handler(self) -> None:
        m, sink = manager()
        await self.check(m, sink, request(), False, "no_handler", False)

    async def test_non_interactive(self) -> None:
        m, sink = manager(non_interactive=True)
        await self.check(m, sink, request(), False, "non_interactive", False)

    async def test_yes_answers_everything_but_records_the_ask(self) -> None:
        m, sink = manager(handler=RecordingHandler(answer=True))
        await self.check(m, sink, request("destructive", resource="rm -rf x"), True, "user_allowed", True)

    async def test_risk_finding_deny_tier(self) -> None:
        m, sink = manager(PermissionConfig(mode="auto", accept_findings=["all"]))
        await self.check(m, sink, request("protected_path", policy="deny", resource="cat .env"), False, "risk_finding", False)

    async def test_a_hook_block_is_recorded(self) -> None:
        m, sink = manager()
        await m.note_block("s1", "write_file", "blocked by pre_tool hook")
        event = sink.events[-1]
        assert (event.reason, event.allowed, event.tool_name, event.action) == ("hook_blocked", False, "write_file", "hook")

    async def test_sink_failure_never_changes_the_decision(self) -> None:
        m = PermissionManager(PermissionConfig(mode="auto"))
        m.set_sink(Sink(fail=True))
        assert (await m.check_request(request(resource="ls"), session_id="s1")).allowed

    def test_reason_enum_matches_the_sql_check(self) -> None:
        block = SCHEMA[SCHEMA.index("permission_events"):]
        check = block[block.index("CHECK (reason IN ("):]
        listed = set(re.findall(r"'([a-z_]+)'", check[: check.index("))")]))
        assert listed == set(REASONS)


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "s.db")
    await s.open()
    try:
        yield s
    finally:
        await s.close()


def event(session_id: str = "s1", **overrides) -> PermissionEvent:  # type: ignore[no-untyped-def]
    base = dict(
        session_id=session_id, ts="2026-09-07T00:00:00+00:00", tool_name="terminal",
        action="bash", resource="git push", mode="dev", allowed=False,
        reason="non_interactive", prompted=False, findings=("publishes",), detail="x",
    )
    base.update(overrides)
    return PermissionEvent(**base)  # type: ignore[arg-type]


class TestStore:
    async def test_new_table_appears_in_an_existing_database(self, tmp_path: Path) -> None:
        """`CREATE TABLE IF NOT EXISTS` re-runs on open; there is no ALTER path."""
        import aiosqlite

        path = tmp_path / "old.db"
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            await db.commit()
        s = SessionStore(path)
        await s.open()
        try:
            async with s.db.execute("SELECT name FROM sqlite_master WHERE name='permission_events'") as c:
                assert await c.fetchone() is not None
        finally:
            await s.close()

    async def test_round_trip(self, store: SessionStore) -> None:
        await store.create_session(session_id="s1", workdir="/tmp")
        await store.record_permission_event(event())
        rows = await store.permission_events("s1")
        assert len(rows) == 1
        row = rows[0]
        assert (row.action, row.resource, row.allowed, row.reason, row.findings) == ("bash", "git push", False, "non_interactive", ("publishes",))

    async def test_subagent_rows_list_under_the_parent(self, store: SessionStore) -> None:
        await store.create_session(session_id="parent", workdir="/tmp")
        await store.record_permission_event(event("sub-1"), parent_session_id="parent")
        rows = await store.permission_events("parent")
        assert rows[0].subagent_session_id == "sub-1"
        assert await store.permission_events("sub-1") == []

    async def test_denied_only_filters(self, store: SessionStore) -> None:
        await store.create_session(session_id="s1", workdir="/tmp")
        await store.record_permission_event(event(allowed=True, reason="preset_allow"))
        await store.record_permission_event(event())
        assert len(await store.permission_events("s1", denied_only=True)) == 1

    async def test_deleting_a_session_cascades(self, store: SessionStore) -> None:
        await store.create_session(session_id="s1", workdir="/tmp")
        await store.record_permission_event(event())
        await store.delete_session("s1")
        async with store.db.execute("SELECT count(*) FROM permission_events") as c:
            assert (await c.fetchone())[0] == 0  # type: ignore[index]

    async def test_no_session_row_is_best_effort(self, store: SessionStore) -> None:
        await store.record_permission_event(event("ghost"))
        assert await store.permission_events("ghost") == []


class TestThroughTheRegistry:
    async def test_the_row_is_written_before_the_tool_runs(self, tmp_path: Path) -> None:
        seen: list[str] = []
        workspace = tmp_path / "ws"
        workspace.mkdir()

        async def sink(e: PermissionEvent) -> None:
            seen.append("recorded:" + str((workspace / "out.txt").exists()))

        m = PermissionManager(PermissionConfig(mode="auto"))
        m.set_sink(sink)
        registry = ToolRegistry()
        registry.discover()
        ctx = ToolContext(session_id="s1", workdir=workspace, permission=m, config=Config(), file_state=FileStateCache())
        result = await registry.execute("write_file", {"path": "out.txt", "content": "x"}, ctx)
        assert not result.is_error
        assert seen == ["recorded:False"], "the event arrived before the file existed"
        assert result.metadata["permission"]["reason"] == "preset_allow"
        assert result.metadata["permission"]["prompted"] is False

    async def test_a_denied_result_carries_the_reason(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m = PermissionManager(PermissionConfig(mode="safe"), non_interactive=True)
        registry = ToolRegistry()
        registry.discover()
        ctx = ToolContext(session_id="s1", workdir=workspace, permission=m, config=Config(), file_state=FileStateCache())
        result = await registry.execute("write_file", {"path": "out.txt", "content": "x"}, ctx)
        assert result.is_error
        assert result.metadata["permission"]["reason"] == "non_interactive"


class TestRenderers:
    """Only the denials nobody saw a dialog for are shown; the prompted ones were."""

    def test_headless_prints_an_unprompted_denial_and_not_a_prompted_one(self) -> None:
        from io import StringIO

        from rich.console import Console

        from ramp.cli.headless import HeadlessRenderer
        from ramp.session import events as ev

        out = StringIO()
        renderer = HeadlessRenderer(console=Console(file=out, force_terminal=False, width=200))
        renderer.handle(ev.PermissionDecisionEvent("bash", "rm -rf build", "terminal", False, False, "non_interactive", ("destructive",)))
        renderer.handle(ev.PermissionDecisionEvent("bash", "git push", "terminal", False, True, "user_denied", ("publishes",)))
        renderer.handle(ev.PermissionDecisionEvent("bash", "ls", "terminal", True, False, "preset_allow"))
        text = out.getvalue()
        assert "denied: bash rm -rf build" in text and "non interactive" in text
        assert "git push" not in text and "ls" not in text

