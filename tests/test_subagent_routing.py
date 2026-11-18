"""Subagents on the model you wired -- and saying so when they are not.

Subagents could run on the orchestrator's own model in several ways, none of them
announced: no `roles.subagent` (the role falls back to `model.default`), a single
endpoint, or a rotation pool that included the main box. Their session row then named
the configured model rather than the one that served them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.provider.assign import subagent_routing_note

URLS = {"lan": "http://a:8000", "lan2": "http://b:8000"}


class TestTheNote:
    def test_quiet_when_subagents_have_their_own_box(self) -> None:
        assert subagent_routing_note({"subagent": ["lan2/m"]}, "lan/m", "lan2/m", URLS) is None

    def test_no_subagent_role(self) -> None:
        note = subagent_routing_note({}, "lan/m", "lan/m", URLS)
        assert note is not None and "no model.roles.subagent" in note and "lan/m" in note

    def test_a_role_that_names_the_main_model(self) -> None:
        note = subagent_routing_note({"subagent": ["lan/m"]}, "lan/m", "lan/m", URLS)
        assert note is not None and "names the main model" in note

    def test_one_endpoint(self) -> None:
        note = subagent_routing_note({}, "lan/m", "lan/m", {"lan": "http://a:8000"})
        assert note is not None and "only one endpoint" in note

    def test_another_model_on_the_same_box_queues_behind_it(self) -> None:
        urls = {"lan": "http://a:8000", "same": "http://a:8000", "lan2": "http://b:8000"}
        note = subagent_routing_note({"subagent": ["same/small"]}, "lan/m", "same/small", urls)
        assert note is not None and "same box" in note


class TestTheRuntime:
    @pytest.fixture
    async def runtime(self, workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
        from ramp.cli.runtime import Runtime
        from ramp.config.schema import ProviderConfig

        rt = await Runtime.create(workdir=workspace, home=isolated_home)
        rt.config.providers = [
            ProviderConfig(name="lan", url=URLS["lan"]),
            ProviderConfig(name="lan2", url=URLS["lan2"]),
        ]
        yield rt
        await rt.aclose()

    async def test_rotation_avoids_the_main_box_when_it_can(self, runtime, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import ramp.provider.assign as assign

        runtime.config.model.roles = {"main": ["lan/m"], "subagent": ["lan/m", "lan2/m"]}
        monkeypatch.setattr(assign, "subagent_rotation", lambda chain, lookup: list(chain))
        runtime._subagent_pool = None
        assert runtime._rotation_pool() == ["lan2/m"]

    async def test_rotation_keeps_the_main_box_when_it_is_all_there_is(self, runtime, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import ramp.provider.assign as assign

        runtime.config.model.roles = {"main": ["lan/m"], "subagent": ["lan/m"]}
        monkeypatch.setattr(assign, "subagent_rotation", lambda chain, lookup: list(chain))
        runtime._subagent_pool = None
        assert runtime._rotation_pool() == ["lan/m"]

    async def test_the_session_line_and_doctor_say_so(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.cli.doctor import check_subagents

        runtime.config.model.roles = {"main": ["lan/m"]}
        runtime.config.model.default = "lan/m"
        text, level = runtime._with_sandbox(None)  # type: ignore[misc]
        assert "subagents run on the main model" in text and level == "warning"
        [check] = check_subagents(runtime)
        assert check.status == "warn"

        runtime.config.model.roles = {"main": ["lan/m"], "subagent": ["lan2/m"]}
        [check] = check_subagents(runtime)
        assert check.status == "ok"

    async def test_a_subagent_row_records_the_model_that_served_it(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.session.message import Message, Role

        session = await runtime.store.create_session(title="subagent", model="lan2/m")
        await runtime.store.add_message(session.id, Message(role=Role.USER, content="q"))
        await runtime.store.add_message(
            session.id, Message(role=Role.ASSISTANT, content="a", model="lan/m")
        )
        assert await runtime._served_by(session.id) == "lan/m"


class TestMeasuringDelegation:
    """`waive usage --by role` and `--delegations`: whether, how often and onto which
    model the agent delegated, from the record rather than a guess."""

    async def test_by_role_shows_which_model_served_each(self, tmp_path: Path) -> None:
        from datetime import UTC, datetime

        from ramp.session.store import SessionStore, UsageRecord

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            now = datetime.now(UTC).isoformat()
            for role, provider in (("main", "lan"), ("subagent", "lan"), ("subagent", "lan2")):
                await store.record_usage(UsageRecord(
                    session_id="s", ts=now, provider=provider, model="m", role=role,
                    prompt_tokens=10, completion_tokens=5,
                ))
            rows = {r.key: r.requests for r in await store.usage_rollup(by="role")}
        finally:
            await store.close()
        assert rows == {"main · lan/m": 1, "subagent · lan/m": 1, "subagent · lan2/m": 1}

    async def test_delegations_are_counted_per_day(self, tmp_path: Path) -> None:
        import json

        from ramp.session.message import Message, Role, ToolCallRecord
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session()
            calls = [
                ToolCallRecord(id="1", name="delegate", arguments=json.dumps(
                    {"goals": ["a", "b"], "background": True})),
                ToolCallRecord(id="2", name="read_file", arguments="{}"),
                ToolCallRecord(id="3", name="delegate", arguments=json.dumps(
                    {"goals": ["c"], "write": True})),
            ]
            await store.add_message(session.id, Message(role=Role.ASSISTANT, content="", tool_calls=calls))
            [row] = await store.delegation_rollup()
        finally:
            await store.close()
        assert (row.calls, row.subagents, row.background, row.writing) == (2, 3, 1, 1)
