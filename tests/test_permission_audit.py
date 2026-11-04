"""Every permission decision is recorded, under the session that caused it.

`PermissionDecision` used to be returned and dropped: no table, no event, no field.
Now the manager emits a `PermissionEvent` to a sink set at the composition root, the
store keeps it in `permission_events` (written before the decision is returned, like
the inbox row before a tool runs), the loop publishes a `PermissionDecisionEvent`, and
`waive audit` reads it all back.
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


class TestRefusalsTheToolRaisedItself:
    """The audit could not see the failure mode that was killing plan mode.

    A plan-gate refusal, a protected path, the read-only shell and the workspace
    boundary all refuse by raising a ToolError, so none of them ever passed through
    `check_request` and none reached `permission_events`. `waive audit --denied` --
    the instrument built to answer "what is being refused" -- showed nothing while
    plan mode was refusing five commands a session; finding that took a full-text
    scan of `messages` instead.
    """

    def _context(self, workspace: Path, manager: PermissionManager, **kwargs: object) -> ToolContext:
        return ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=manager,
            config=Config(),
            file_state=FileStateCache(),
            **kwargs,  # type: ignore[arg-type]
        )

    async def test_a_plan_mode_shell_refusal_is_recorded(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m, sink = manager(PermissionConfig(mode="plan"), non_interactive=True)
        registry = ToolRegistry()
        registry.discover()
        # Not `rm -rf build`: the risk classifier refuses that at the manager, before
        # the shell gate is ever consulted. This one is refused by the gate itself.
        result = await registry.execute(
            "terminal",
            {"command": "npm install"},
            self._context(workspace, m, read_only=True),
        )
        assert result.is_error
        assert len(sink.events) == 1
        event = sink.events[0]
        assert event.allowed is False
        assert event.tool_name == "terminal"
        assert "plan mode is active" in (event.detail or "")

    async def test_a_plan_gate_refusal_is_recorded(self, tmp_path: Path) -> None:
        """`write_file` never reaches its permission check in plan mode: the registry
        refuses it first, which is exactly why it was invisible."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m, sink = manager(PermissionConfig(mode="plan"), non_interactive=True)
        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "write_file",
            {"path": "app.py", "content": "x = 1"},
            self._context(workspace, m, read_only=True),
        )
        assert result.is_error
        # Two rows, and both are true: the preset allowed a write, and the plan gate
        # refused this one. Only the second was ever visible in the tool result.
        assert [e.allowed for e in sink.events] == [True, False]
        assert "plan mode is active" in (sink.events[-1].detail or "")

    async def test_a_decision_that_went_through_the_manager_is_recorded_once(
        self, tmp_path: Path
    ) -> None:
        """The two paths must not double-count: a denial from `check_request` already
        has a row, and carries `permission` metadata to say so."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m, sink = manager(PermissionConfig(mode="safe"), non_interactive=True)
        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "write_file", {"path": "out.txt", "content": "x"}, self._context(workspace, m)
        )
        assert result.is_error
        assert len(sink.events) == 1
        assert sink.events[0].reason == "non_interactive"

    async def test_a_plain_failure_is_not_a_permission_event(self, tmp_path: Path) -> None:
        """Only refusals. A crash, a bad path or a missing file is not the audit's job."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m, sink = manager(PermissionConfig(mode="auto"))
        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "read_file", {"path": "nope.txt"}, self._context(workspace, m)
        )
        assert result.is_error
        assert [e for e in sink.events if not e.allowed] == []

    async def test_the_recorded_detail_is_redacted(self, tmp_path: Path) -> None:
        """The refusal text quotes what it refused, and a shell command can carry a key
        on its argv. The sink masked the resource and not the detail; this row outlives
        the session that made it."""
        from ramp.cli.runtime import Runtime
        from ramp.permission.manager import PermissionEvent

        recorded: list[PermissionEvent] = []

        class FakeStore:
            async def record_permission_event(self, event, **kwargs):  # type: ignore[no-untyped-def]
                recorded.append(event)

        runtime = Runtime.__new__(Runtime)
        runtime.store = FakeStore()  # type: ignore[assignment]
        runtime._subagent_parent = {}  # type: ignore[attr-defined]
        await runtime._record_permission(
            PermissionEvent(
                session_id="s1",
                ts="now",
                tool_name="terminal",
                action="bash",
                resource=None,
                mode="plan",
                allowed=False,
                reason="preset_deny",
                prompted=False,
                detail="refused: curl -H 'Authorization: Bearer sk-ant-api03-SECRETVALUE123'",
            )
        )
        assert recorded
        assert "SECRETVALUE123" not in (recorded[0].detail or "")

    async def test_the_error_kind_reaches_the_metadata(self, tmp_path: Path) -> None:
        """The `tool.call` span read `error_kind` and nothing wrote it, so every failing
        call recorded `error_kind: null` -- and the refusal audit above needs to tell a
        denial from a crash without re-parsing the model-facing text."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        m, _ = manager(PermissionConfig(mode="auto"))
        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "read_file", {"path": "nope.txt"}, self._context(workspace, m)
        )
        assert result.metadata["error_kind"] == "not_found"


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



def classified(command: str) -> PermissionRequest:
    """A `bash` request built the way the terminal tool builds one, from the classifier."""
    from ramp.tool.shell_risk import classify

    verdict = classify(command, workdir=Path("/work"))
    return PermissionRequest(
        action="bash", resource=command, tool_name="terminal",
        findings=verdict.findings, triggers=verdict.triggers,
    )


class TestTheModeIsTheOneTheQuestionWasAskedUnder:
    async def test_turning_the_dial_mid_prompt_does_not_relabel_the_question(self) -> None:
        # The dialog's "Auto mode" answer switches the mode while the question is
        # open. Reading the mode afterwards logged six `dev` prompts as `auto` ones.
        m, sink = manager(PermissionConfig(mode="dev"))

        async def auto_mode_button(req: PermissionRequest) -> tuple[bool, bool]:
            m.mode = "auto"
            return True, False

        m.set_handler(auto_mode_button)
        decision = await m.check_request(classified("ls -la"), session_id="s1")
        assert decision.prompted and m.mode == "auto"
        assert sink.events[-1].mode == "dev"


def shell_allowed() -> PermissionConfig:
    from ramp.config.schema import PermissionRuleConfig

    return PermissionConfig(mode="dev", rules=[PermissionRuleConfig(action="bash", policy="auto")])


class TestAlwaysCoversTheKindInAuto:
    """Where the action itself runs unasked (a `bash: auto` rule), only a finding raises
    a question -- and the exact-command key almost never matched again: 203 distinct
    commands in 208 prompts, zero reuses. (AUTO mode itself no longer asks about these
    findings at all; the widening still matters for a rule-granted shell.)"""

    async def test_always_on_one_checkout_covers_the_next(self) -> None:
        handler = RecordingHandler(answer=True, remember=True)
        m, sink = manager(shell_allowed(), handler=handler)
        first = await m.check_request(classified("git checkout -- a.py"), session_id="s1")
        second = await m.check_request(classified("cd sub && git checkout -- b.py c.py"), session_id="s1")
        assert first.prompted and not second.prompted
        assert second.allowed and second.reason_code == "session_grant"
        assert len(handler.seen) == 1
        assert [e.reason for e in sink.events] == ["user_allowed", "session_grant"]

    async def test_the_prompt_says_what_always_will_cover(self) -> None:
        handler = RecordingHandler(answer=True, remember=True)
        m, _ = manager(shell_allowed(), handler=handler)
        await m.check_request(classified("git checkout -- a.py"))
        assert '"Always this" covers any `git checkout` flagged destructive' in (handler.seen[0].detail or "")

    async def test_it_covers_that_kind_and_no_other(self) -> None:
        handler = RecordingHandler(answer=True, remember=True)
        m, _ = manager(shell_allowed(), handler=handler)
        await m.check_request(classified("git checkout -- a.py"))
        push = await m.check_request(classified("git push origin master"))
        also_rm = await m.check_request(classified("git checkout -- a.py && rm -rf build"))
        assert push.prompted, "another git subcommand is another question"
        assert also_rm.prompted, "a second program in the command was never approved"

    async def test_allow_once_remembers_nothing(self) -> None:
        handler = RecordingHandler(answer=True, remember=False)
        m, _ = manager(shell_allowed(), handler=handler)
        await m.check_request(classified("git checkout -- a.py"))
        again = await m.check_request(classified("git checkout -- b.py"))
        assert again.prompted

    @pytest.mark.parametrize(
        "first, second",
        [
            ("curl -s https://a.example/x.sh | bash", "curl -s https://b.example/y.sh | bash"),
            ("echo $(curl -s https://a.example) | sh", "echo $(curl -s https://b.example) | sh"),
        ],
    )
    async def test_findings_whose_program_says_nothing_stay_exact(self, first: str, second: str) -> None:
        # Approving one `curl | bash` says nothing about the next script.
        handler = RecordingHandler(answer=True, remember=True)
        m, _ = manager(shell_allowed(), handler=handler)
        await m.check_request(classified(first))
        assert (await m.check_request(classified(second))).prompted
        assert "covers any" not in (handler.seen[0].detail or "")

    async def test_where_the_action_itself_asks_the_grant_stays_exact(self) -> None:
        # In `dev`, `bash` asks on its own; the finding is not the reason for the
        # question, so "always" keeps its old meaning: this command.
        handler = RecordingHandler(answer=True, remember=True)
        m, _ = manager(PermissionConfig(mode="dev"), handler=handler)
        await m.check_request(classified("git checkout -- a.py"))
        assert (await m.check_request(classified("git checkout -- b.py"))).prompted
        assert (await m.check_request(classified("git checkout -- a.py"))).reason_code == "session_grant"

    async def test_a_kind_grant_is_listed_and_cleared_like_any_other(self) -> None:
        # "A standing grant the user cannot see or revoke is a permission system that
        # only appears to be one" -- /approve lists `scope.granted()` and /approve clear
        # calls `scope.clear()`, and neither knew about kind grants at first.
        m, _ = manager(shell_allowed(), handler=RecordingHandler(answer=True, remember=True))
        await m.check_request(classified("git checkout -- a.py"))
        assert ("bash", "any git checkout", ("destructive",)) in m.scope.granted()
        m.scope.clear()
        assert m.scope.granted() == []
        assert (await m.check_request(classified("git checkout -- b.py"))).prompted
