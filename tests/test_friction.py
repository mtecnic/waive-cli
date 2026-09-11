"""`ramp friction` -- what the harness cost, read back out of the store.

`evals/` measures whether the model can do the task. Nothing measured whether ramp let
it, and the store had been answering that question unasked for a fortnight: 40 sessions
had entered plan mode and the `plans` table held one row, from a synthetic fixture. The
shell allowlist that caused it was found by a human reading a transcript.

Each number here is rows that already existed. The report only groups them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ramp.session.friction import (
    FrictionReport,
    error_kind,
    failure_key,
    longest_run,
    rank,
    tally,
)
from ramp.session.message import Message, Role
from ramp.session.store import SessionStore


class TestTheGroupingKey:
    """A refusal that names a path must not rank as one row per path -- that is how a
    recurring failure hides as forty singletons."""

    def test_a_leading_path_is_normalised(self) -> None:
        """Truncating the tail is not enough: half of these lead with the variable part."""
        a = failure_key("[permission_denied] /usr/bin is outside the workspace root /home/a.")
        b = failure_key("[permission_denied] /etc/hosts is outside the workspace root /home/b.")
        assert a == b
        assert "<path>" in a

    def test_filenames_are_normalised(self) -> None:
        a = failure_key("[permission_denied] greet.py is a project file and plan mode is active")
        b = failure_key("[permission_denied] main.ts is a project file and plan mode is active")
        assert a == b

    def test_different_refusals_stay_different(self) -> None:
        """The one thing normalisation must never do is merge two distinct rules."""
        a = failure_key("[permission_denied] 'uv' is not on the read-only list")
        b = failure_key("[permission_denied] 'tmux' is not on the read-only list")
        assert a != b

    def test_only_a_leading_prefix_is_stripped(self) -> None:
        """`Exit code: 2\\n[no output]` has its bracket at the end. Splitting on the first
        `]` wherever it fell emptied the key and ranked 20 unrelated shell failures as one
        blank row."""
        key = failure_key("Exit code: 2\n[no output]")
        assert key.startswith("Exit code: 2")

    def test_a_key_is_one_line(self) -> None:
        """A key is a table cell; these messages run to paragraphs."""
        assert "\n" not in failure_key("[not_found] a\nb\nc")

    def test_the_kind_prefix_is_read(self) -> None:
        assert error_kind("[permission_denied] nope") == "permission_denied"
        assert error_kind("plain text with no prefix") == "unknown"


class TestTheRunCounter:
    """The shape that predicts a wasted session: failures with nothing succeeding
    between them. One real session reached 26."""

    def test_a_success_breaks_the_run(self) -> None:
        rows = [("s", True), ("s", True), ("s", False), ("s", True)]
        assert longest_run(rows) == (2, "s")

    def test_runs_do_not_cross_sessions(self) -> None:
        rows = [("a", True), ("a", True), ("b", True), ("b", True)]
        assert longest_run(rows) == (2, "a")

    def test_it_names_where(self) -> None:
        rows = [("a", True), ("b", True), ("b", True), ("b", True)]
        assert longest_run(rows) == (3, "b")

    def test_nothing_is_zero(self) -> None:
        assert longest_run([]) == (0, "")


class TestRanking:
    def test_highest_first_then_alphabetical(self) -> None:
        """Equal counts must not shuffle between runs, or a report cannot be compared
        with the one before it."""
        seen = {"b": (2, "2026-09-01", "2026-09-02"),
                "a": (2, "2026-09-01", "2026-09-02"),
                "c": (5, "2026-09-01", "2026-09-02")}
        assert [(r.key, r.count) for r in rank(seen)] == [("c", 5), ("a", 2), ("b", 2)]

    def test_it_is_bounded(self) -> None:
        seen = {str(n): (n, "2026-09-01", "2026-09-02") for n in range(50)}
        assert len(rank(seen)) == 8

    def test_a_row_carries_when_it_last_happened(self) -> None:
        """The field the whole report turned on: this one ranked a failure fixed a
        fortnight earlier at number one, with 114, and the count said nothing about it."""
        row = rank({"x": (3, "2026-08-20", "2026-08-29")})[0]
        assert (row.first, row.last) == ("2026-08-20", "2026-08-29")

    def test_tally_keeps_the_first_and_the_last(self) -> None:
        seen: dict[str, tuple[int, str, str]] = {}
        for when in ("2026-09-05", "2026-09-01", "2026-09-09"):
            tally(seen, "x", when)
        assert seen["x"] == (3, "2026-09-01", "2026-09-09")


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "sessions.db")
    await s.open()
    yield s
    await s.close()


class TestTheReport:
    async def _session(self, store: SessionStore, session_id: str) -> None:
        await store.create_session(session_id=session_id, workdir="/tmp")

    async def _tool(self, store: SessionStore, session_id: str, content: str, *, error: bool) -> None:
        await store.add_message(
            session_id, Message(role=Role.TOOL, content=content, is_error=error)
        )

    async def test_it_counts_what_failed(self, store: SessionStore) -> None:
        await self._session(store, "s1")
        await self._tool(store, "s1", "ok", error=False)
        await self._tool(store, "s1", "[not_found] nope", error=True)
        report = await store.friction_report()
        assert report.tool_calls == 2
        assert report.tool_errors == 1
        assert report.error_rate == 0.5
        assert [(r.key, r.count) for r in report.errors_by_kind] == [("not_found", 1)]

    async def test_a_session_that_ended_on_a_failure_is_a_dead_end(
        self, store: SessionStore
    ) -> None:
        """The strongest "this was wasted" signal in the store: the last thing that
        happened was a tool refusing, so the model never answered."""
        await self._session(store, "s1")
        await self._session(store, "s2")
        await self._tool(store, "s1", "[permission_denied] no", error=True)
        await store.add_message("s2", Message(role=Role.TOOL, content="[not_found] x", is_error=True))
        await store.add_message("s2", Message(role=Role.ASSISTANT, content="here is the answer"))
        report = await store.friction_report()
        assert report.dead_end_sessions == 1

    async def test_refusals_are_ranked_together(self, store: SessionStore) -> None:
        await self._session(store, "s1")
        for path in ("/a/one.txt", "/b/two.txt", "/c/three.txt"):
            await self._tool(
                store, "s1", f"[permission_denied] {path} is outside the workspace root /w.",
                error=True,
            )
        report = await store.friction_report()
        assert report.top_failures[0].count == 3

    async def test_the_window_excludes_older_rows(self, store: SessionStore) -> None:
        await self._session(store, "s1")
        await self._tool(store, "s1", "[not_found] x", error=True)
        future = datetime.now(UTC) + timedelta(days=1)
        report = await store.friction_report(since=future)
        assert report.tool_calls == 0
        assert report.error_rate == 0.0

    async def test_an_empty_store_reports_nothing_rather_than_dividing_by_zero(
        self, store: SessionStore
    ) -> None:
        report = await store.friction_report()
        assert report == FrictionReport(since="all")
        assert report.error_rate == 0.0
        assert report.plan_conversion == 0.0

    async def test_plan_conversion_is_the_number_that_was_one_in_forty(
        self, store: SessionStore
    ) -> None:
        await self._session(store, "s1")
        await store.add_plan("s1", title="A plan", body="- [ ] step")
        report = await store.friction_report()
        assert report.plans_proposed == 1
        assert report.plans_approved == 0
        assert report.plan_conversion == 0.0
