"""Deriving a shell timeout from what commands have actually cost here.

`terminal`'s timeout field offers the model no prior. In one recorded session it chose
ten different values across 169 calls -- 15, 20, 30, 60, 90, 120, 180, 240, 300, 600 --
and left the field unset on the other 91. It cannot know how long this project's
typecheck takes; ramp has already watched it run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.session.store import TIMEOUT_MARKER, SessionStore
from ramp.terminal.foreground import CommandResult
from ramp.terminal.timing import TimingCache, command_kind, derive_timeout


class TestWhatCountsAsTheSameCommand:
    """cadillac buckets on the first token. On ramp's commands that puts 44% of
    everything in a `cd` bucket, because the model writes `cd <path> && <the real
    command>` -- so `cd X && npm run build` and `cd X && ls` would share a timeout."""

    @pytest.mark.parametrize(
        "command,kind",
        [
            ("cd /x && npm run typecheck 2>&1 | tail -5", "npm-typecheck"),
            ("cd /x && ls", "ls"),
            ("cd /x && npm run build", "npm-build"),
            ("uv run pytest tests/ -q", "pytest"),
            ("python3 -m pytest", "py-pytest"),
            ("npx vitest run", "npx-vitest"),
            ("npm test", "npm-test"),
            ("cargo build --release", "cargo-build"),
            ("make -j4 all", "make-all"),
            ("grep -rn foo .", "grep"),
        ],
    )
    def test_the_real_command_wins_over_how_you_got_there(
        self, command: str, kind: str
    ) -> None:
        assert command_kind(command) == kind

    def test_a_trailing_filter_is_not_the_command(self) -> None:
        """`… | tail -5` is not a `tail` command, and tail is instant while the pipeline
        it is attached to may not be."""
        assert command_kind("npm run build | tail -20") == "npm-build"

    def test_a_heredoc_body_is_not_a_command(self) -> None:
        """`cat > f.py <<'EOF'` followed by a python body used to bucket as `import`."""
        assert command_kind("cat > f.py <<'EOF'\nimport re\nprint(1)\nEOF") == "cat"

    def test_flags_do_not_hide_the_module(self) -> None:
        """Stripping flags before unwrapping turned `python3 -m pytest` into plain
        `python3` -- the same bucket as every throwaway `python3 -c` one-liner."""
        assert command_kind("python3 -m pytest") == "py-pytest"
        assert command_kind('python3 -c "print(1)"') == "python3"

    def test_nothing_recognisable_is_its_own_bucket(self) -> None:
        assert command_kind("") == "unknown"
        assert command_kind("   ") == "unknown"

    def test_unbalanced_quotes_do_not_raise(self) -> None:
        """The model writes heredocs and half-quoted shell constantly."""
        assert command_kind("echo 'unterminated") != ""


class TestDerivingTheTimeout:
    def test_it_never_shortens_what_was_asked_for(self) -> None:
        """A handful of fast runs must not kill a command that is slow this time."""
        assert derive_timeout(300, [1000, 1000, 1000, 1000], ceiling=600) == 300

    def test_a_cold_workspace_behaves_exactly_as_before(self) -> None:
        assert derive_timeout(30, [], ceiling=600) == 30

    def test_too_few_samples_is_no_signal(self) -> None:
        assert derive_timeout(30, [90_000, 95_000], ceiling=600) == 30

    def test_a_slow_command_gets_room(self) -> None:
        got = derive_timeout(30, [80_000, 82_000, 85_000, 90_000, 95_000], ceiling=600)
        assert got == pytest.approx(95 * 2.5)

    def test_it_clamps_at_the_ceiling(self) -> None:
        assert derive_timeout(30, [900_000] * 5, ceiling=600) == 600

    def test_one_outlier_does_not_set_the_budget(self) -> None:
        """p95, not max: a single pathological run should not raise the floor for every
        later one. This is the failure mode in cadillac's own learned budgets."""
        fast = [1000] * 40
        assert derive_timeout(30, [*fast, 500_000], ceiling=600) == 30


class TestTheCache:
    def test_it_buckets_on_load(self) -> None:
        cache = TimingCache()
        cache.load([("npm run build", 40_000, True)] * 3 + [("ls", 100, True)] * 3)

        assert cache.timeout_for("cd /x && npm run build", 30, ceiling=600) == 100.0
        assert cache.timeout_for("ls -la", 30, ceiling=600) == 30

    def test_it_starts_stale_and_stops_being_stale(self) -> None:
        cache = TimingCache()
        assert cache.stale
        cache.load([])
        assert not cache.stale

    def test_it_goes_stale_again(self) -> None:
        """Otherwise a long session never sees a command get slower."""
        cache = TimingCache(refresh_every=2)
        cache.load([])
        cache.observe("ls", 10)
        assert not cache.stale
        cache.observe("ls", 10)
        assert cache.stale

    def test_a_turn_learns_from_itself(self) -> None:
        """Three runs of one slow command inside a single turn should already count."""
        cache = TimingCache()
        cache.load([])
        for _ in range(3):
            cache.observe("npm run build", 60_000)

        assert cache.timeout_for("npm run build", 30, ceiling=600) == 150.0


class TestTheHistoryComesFromWhatRampAlreadyRecorded:
    async def _seed(self, store: SessionStore, workdir: str) -> None:
        session = await store.create_session(session_id="s1", workdir=workdir)
        for index in range(3):
            entry = await store.record_tool_call(
                session.id, f"c{index}", "terminal", {"command": "npm run build"}
            )
            await store.complete_entry(entry, result="ok")

    async def test_durations_come_back_for_the_right_workspace(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await self._seed(store, "/work/project")

            here = await store.command_timings("/work/project")
            elsewhere = await store.command_timings("/work/other")

            assert len(here) == 3
            assert all(command == "npm run build" for command, _, _ in here)
            assert all(completed for _, _, completed in here)
            assert elsewhere == []
        finally:
            await store.close()

    async def test_an_unsettled_call_is_not_a_duration(self, tmp_path: Path) -> None:
        """A row still marked executing is a call that was interrupted; the wall time to
        a crash is not how long the command takes."""
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session(session_id="s1", workdir="/work")
            await store.record_tool_call(
                session.id, "c1", "terminal", {"command": "sleep 5"}
            )

            assert await store.command_timings("/work") == []
        finally:
            await store.close()

    async def test_a_killed_command_comes_back_flagged_not_dropped(
        self, tmp_path: Path
    ) -> None:
        """Its elapsed time is the timeout, not the work, so it can never be averaged in.
        It used to be discarded outright -- which meant a command that *only* ever timed
        out never accumulated a sample and its ceiling could never rise off the default.
        It is a lower bound, and `TimingCache` treats it as one."""
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session(session_id="s1", workdir="/work")
            entry = await store.record_tool_call(
                session.id, "c1", "terminal", {"command": "npx vite"}
            )
            await store.complete_entry(
                entry, result=f"{TIMEOUT_MARKER} 30s and was killed. [no output]"
            )

            rows = await store.command_timings("/work")

            assert len(rows) == 1
            assert rows[0][2] is False, "flagged as killed, not counted as a duration"
        finally:
            await store.close()

    async def test_only_terminal_calls_count(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session(session_id="s1", workdir="/work")
            entry = await store.record_tool_call(
                session.id, "c1", "read_file", {"path": "a.py"}
            )
            await store.complete_entry(entry, result="ok")

            assert await store.command_timings("/work") == []
        finally:
            await store.close()

    def test_the_timeout_marker_still_matches_what_ramp_prints(self) -> None:
        """The store filters on this text because the inbox stores the rendered result,
        not the metadata. If the wording drifts, the filter silently stops working."""
        killed = CommandResult(
            command="sleep 99", exit_code=-1, stdout="", stderr="",
            duration_ms=30_000, timed_out=True,
        )

        assert TIMEOUT_MARKER in killed.render()


class TestItReachesTheModel:
    async def test_a_derived_timeout_says_so_when_it_fires(self) -> None:
        """"timed out after 240s" against a requested 30 reads as ramp ignoring the
        request unless it explains itself."""
        result = CommandResult(
            command="npm run build", exit_code=-1, stdout="", stderr="",
            duration_ms=240_000, timed_out=True, derived_timeout=True,
        )

        assert "taken here before" in result.render()

    async def test_an_ordinary_timeout_stays_quiet(self) -> None:
        result = CommandResult(
            command="sleep 99", exit_code=-1, stdout="", stderr="",
            duration_ms=30_000, timed_out=True,
        )

        assert "taken here before" not in result.render()
