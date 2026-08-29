"""The approval act: parse, land, remember, retire.

`land()` is the one place the plan→action flip happens, shared by both front ends —
so these tests are the handoff's contract, not one surface's behaviour.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.agent.plan import PlanDecision, parse_steps, write_plan_file


class TestParseSteps:
    def test_checkboxes_parse_with_done_state(self) -> None:
        body = "intro\n- [ ] first\n- [x] already done\n* [ ] third\ntail"
        assert parse_steps(body) == [
            ("first", False), ("already done", True), ("third", False),
        ]

    def test_numbered_lines_when_no_checkboxes(self) -> None:
        body = "steps:\n1. build it\n2) test it\n10. ship it"
        assert parse_steps(body) == [
            ("build it", False), ("test it", False), ("ship it", False),
        ]

    def test_checkboxes_win_over_numbers(self) -> None:
        body = "1. numbered noise\n- [ ] the real step"
        assert parse_steps(body) == [("the real step", False)]

    def test_nested_bullets_are_ignored(self) -> None:
        body = "- [ ] top step\n      - [ ] nested detail\n        1. deep number"
        assert parse_steps(body) == [("top step", False)]

    def test_prose_only_yields_nothing(self) -> None:
        assert parse_steps("just do the thing carefully") == []


class TestWritePlanFile:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = write_plan_file(tmp_path, "Fix the sails", "- [ ] mend\n- [ ] hoist")
        assert path == tmp_path / "PLAN.md"
        assert path.read_text() == "# Fix the sails\n\n- [ ] mend\n- [ ] hoist\n"


class TestLand:
    """The whole flip, against a real store and a real (minimal) loop shape."""

    @pytest.fixture
    async def rig(self, tmp_path: Path):
        from ramp.session.store import SessionStore
        from ramp.tool.builtin.todo import TodoList

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        await store.create_session(workdir=str(tmp_path), session_id="s1")

        class FakeContext:
            todos = TodoList()

        class FakeLoop:
            tool_context = FakeContext()
            active_plan: str | None = None
            active_plan_id = 0

        class FakePermission:
            mode = "plan"

        class FakeRuntime:
            workdir = tmp_path
            permission = FakePermission()
            pre_plan_preset: str | None = "safe"
            plan_mode = True

            def set_plan_mode(self, value, loop):
                self.plan_mode = value
                self.flipped_loop = loop

        yield FakeRuntime(), FakeLoop(), store
        await store.close()

    async def test_land_flips_everything_in_one_act(self, rig, tmp_path: Path) -> None:
        from ramp.agent.plan import land

        runtime, loop, store = rig
        seeded = await land(
            runtime, loop, store, "s1",
            title="Fix the sails",
            body="- [ ] mend the canvas\n- [ ] hoist",
            preset="dev",
        )
        assert seeded == 2
        assert runtime.permission.mode == "dev"
        assert runtime.plan_mode is False
        assert runtime.pre_plan_preset is None
        assert (tmp_path / "PLAN.md").read_text().startswith("# Fix the sails")
        assert [t for t, _ in loop.tool_context.todos.items] == [
            "mend the canvas", "hoist",
        ]
        assert loop.active_plan is not None and "mend the canvas" in loop.active_plan
        # persisted for resume, both halves
        assert await store.load_todos("s1") == [
            ("mend the canvas", "pending"), ("hoist", "pending"),
        ]
        restored = await store.active_plan("s1")
        assert restored is not None and restored[1] == "Fix the sails"

    async def test_a_prose_plan_seeds_the_fallback_item(self, rig) -> None:
        from ramp.agent.plan import land

        runtime, loop, store = rig
        seeded = await land(
            runtime, loop, store, "s1",
            title="Small cleanup", body="Tidy the imports throughout the module.",
            preset="auto",
        )
        assert seeded == 1
        assert loop.tool_context.todos.items[0][0] == "Carry out the plan: Small cleanup"


class TestPlansTable:
    async def test_the_table_lands_on_an_existing_database(self, tmp_path: Path) -> None:
        """The evolution rule: new tables appear on open; no ALTER path exists."""
        import sqlite3

        from ramp.session.store import SessionStore

        # An "old" database: create it with sqlite directly, no plans table.
        db = tmp_path / "old.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, x TEXT)")
        conn.commit()
        conn.close()

        store = SessionStore(db)
        await store.open()
        try:
            names = [
                row[0]
                for row in await (
                    await store.db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                ).fetchall()
            ]
            assert "plans" in names
        finally:
            await store.close()

    async def test_status_round_trip(self, tmp_path: Path) -> None:
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(workdir=str(tmp_path), session_id="s1")
            plan_id = await store.add_plan(
                "s1", title="T", body="B", status="approved", landed_preset="dev"
            )
            assert plan_id
            active = await store.active_plan("s1")
            assert active == (plan_id, "T", "B")
            await store.set_plan_status(plan_id, "done")
            assert await store.active_plan("s1") is None
        finally:
            await store.close()


class TestDecisionShape:
    def test_decision_defaults(self) -> None:
        d = PlanDecision(approved=False)
        assert d.preset is None and d.reason == ""
