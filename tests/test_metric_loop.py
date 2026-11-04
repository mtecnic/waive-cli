"""Goal loops that measure: a turn is kept only when the number improved.

The core runs against a fake keeper so the keep/revert decisions can be read off a
list. The tree-level behaviour -- revert to the best, remove what a worse turn added,
leave the user's index alone -- runs against a real git repository, because that is
the part that has to be right on a real workspace.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ramp import telemetry
from ramp.agent.checkpoint import Checkpoint, GitCheckpointer
from ramp.agent.goal import GoalRunner, StopReason, TurnResult
from ramp.agent.metric import (
    CheckpointKeeper,
    Direction,
    Measurement,
    MetricCommand,
    MetricError,
    MetricLoop,
    guarded_paths,
    parse_metric,
)
from ramp.cli.loop import CommandCheck
from ramp.session.store import SessionStore
from ramp.util.git import run_git

# --- parsing ---------------------------------------------------------------------------

def fixed(passed: bool, output: str) -> Any:
    """A verifier that always gives the same verdict."""

    async def verify() -> tuple[bool, str]:
        return passed, output

    return verify



class TestParseMetric:
    @pytest.mark.parametrize(
        ("stdout", "value", "error"),
        [
            ("metric=12.5\n", 12.5, ""),
            ("metric=1\nmetric=2\n", 2.0, ""),
            ("METRIC = 7", 7.0, ""),
            ("took 3.2s over 4 runs\nmetric=1.5e3", 1500.0, ""),
            ("metric=abc\n5", None, "malformed metric= token"),
            ("metric=\n5", None, "malformed metric= token"),
            ("42 tests in 1.5s", 1.5, ""),
            ("-3", -3.0, ""),
            ("", None, "no number on stdout"),
            ("no digits here", None, "no number on stdout"),
            ("metric=inf", None, "malformed metric= token"),
            ("metric=1e999", None, "not a finite number"),
            ("1e999", None, "not a finite number"),
        ],
    )
    def test_table(self, stdout: str, value: float | None, error: str) -> None:
        assert parse_metric(stdout) == (value, error)

    def test_a_metric_token_beats_a_later_bare_number(self) -> None:
        assert parse_metric("metric=4\nfinished in 9s") == (4.0, "")


class TestMetricCommand:
    async def test_reads_stdout_only(self, tmp_path: Path) -> None:
        cmd = MetricCommand(CommandCheck("echo 7; echo 99 >&2", tmp_path))
        assert (await cmd.measure()).value == 7.0

    async def test_non_zero_exit_is_an_error(self, tmp_path: Path) -> None:
        got = await MetricCommand(CommandCheck("echo 5; exit 3", tmp_path)).measure()
        assert got.value is None
        assert got.error == "exit 3"

    async def test_missing_program_is_an_error(self, tmp_path: Path) -> None:
        got = await MetricCommand(CommandCheck("definitely-not-a-program-xyz", tmp_path)).measure()
        assert got.value is None
        assert got.error.startswith("exit ")

    async def test_timeout_is_an_error(self, tmp_path: Path) -> None:
        got = await MetricCommand(CommandCheck("sleep 5", tmp_path, timeout=0.2)).measure()
        assert got.value is None
        assert "timed out" in got.error

    async def test_the_command_sees_the_environment(self, tmp_path: Path, monkeypatch: Any) -> None:
        """The argv is the user's, so their variables reach it (unlike model spawns)."""
        monkeypatch.setenv("BENCH_SCALE", "3")
        got = await MetricCommand(CommandCheck("echo $BENCH_SCALE", tmp_path)).measure()
        assert got.value == 3.0


class TestGuardedPaths:
    def test_names_files_inside_the_workspace(self, tmp_path: Path) -> None:
        (tmp_path / "bench.py").write_text("print(1)\n")
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "in.txt").write_text("x")
        got = guarded_paths("python bench.py --runs 3 data/in.txt /etc/hostname", tmp_path)
        assert got == frozenset({"bench.py", "data/in.txt"})

    def test_programs_and_flags_are_not_files(self, tmp_path: Path) -> None:
        assert guarded_paths("pytest -q --durations=3", tmp_path) == frozenset()


# --- the loop over a fake keeper -------------------------------------------------------


class FakeKeeper:
    """Snapshots are counters; reverts are recorded."""

    def __init__(self, changed: set[str] | None = None) -> None:
        self.snapshots: list[str] = []
        self.reverts: list[tuple[str, str]] = []
        self.changed_files = changed or set()

    async def available(self) -> bool:
        return True

    async def snapshot(self, label: str, *, persist: bool = False) -> Checkpoint:
        self.snapshots.append(label)
        return Checkpoint(tree=f"t{len(self.snapshots)}", files_tracked=1, label=label)

    async def revert(self, best: Checkpoint, current: Checkpoint) -> tuple[list[str], list[str]]:
        self.reverts.append((best.tree, current.tree))
        return ["data.txt"], []

    async def changed(self, best: Checkpoint, current: Checkpoint) -> list[str]:
        return sorted(self.changed_files)


def scripted_measure(values: list[float | None]) -> Any:
    """A measure that plays the values in order; None is an unmeasurable turn."""
    calls: list[int] = []

    async def measure() -> Measurement:
        index = min(len(calls), len(values) - 1)
        calls.append(index)
        value = values[index]
        if value is None:
            return Measurement(None, "exit 1", "boom")
        return Measurement(value)

    measure.calls = calls  # type: ignore[attr-defined]
    return measure


def turns(*texts: str) -> Any:
    calls: list[str] = []

    async def run(prompt: str) -> TurnResult:
        calls.append(prompt)
        index = min(len(calls) - 1, len(texts) - 1)
        return TurnResult(text=texts[index], files_changed=["data.txt"])

    run.calls = calls  # type: ignore[attr-defined]
    return run


def make_loop(
    values: list[float | None],
    *,
    direction: Direction = Direction.MINIMIZE,
    keeper: FakeKeeper | None = None,
    **kwargs: Any,
) -> tuple[MetricLoop, FakeKeeper]:
    keeper = keeper or FakeKeeper()
    loop = MetricLoop(
        measure=scripted_measure(values),
        keeper=keeper,
        direction=direction,
        command="bench",
        **kwargs,
    )
    return loop, keeper


class TestKeepAndRevert:
    async def test_only_strict_improvements_are_kept(self) -> None:
        # baseline 10, then 8 (kept), 9 (reverted), 8 (equal: reverted), 7 (kept)
        loop, keeper = make_loop([10, 8, 9, 8, 7], plateau=10)
        runner = turns("try A", "try B", "try C", "try D")
        outcome = await GoalRunner(runner=runner, max_turns=4, metric=loop).run("go")

        assert outcome.reason is StopReason.BUDGET_EXHAUSTED
        assert outcome.succeeded, "improved, then ran out of turns: the loop did its job"
        history = outcome.metric
        assert history is not None
        assert [p.kept for p in history.points] == [True, False, False, True]
        assert history.best == 7 and history.best_turn == 4
        assert history.baseline == 10
        assert len(keeper.reverts) == 2
        assert "best 7 at turn 4 (baseline 10, -30.0%)" in outcome.summary()
        assert "2 kept, 2 reverted" in outcome.summary()

    async def test_the_prompt_carries_the_verdict(self) -> None:
        loop, _ = make_loop([10, 8, 9], plateau=10)
        runner = turns("changed the sort", "unrolled the loop", "x")
        await GoalRunner(runner=runner, max_turns=3, metric=loop).run("make it fast")

        first, second, third = runner.calls
        assert "measured by `bench`" in first and "Baseline: 10" in first
        assert first.endswith("make it fast")
        assert "improved the number from 10 to 8" in second
        assert "measured 9, not better than the best 8 (turn 1)" in third
        assert "changes to data.txt were reverted" in third
        assert "unrolled the loop" in third
        assert "back at the best state" in third

    async def test_the_judge_is_never_consulted(self) -> None:
        loop, _ = make_loop([10, 9, 8], plateau=10)
        runner = turns("a")
        await GoalRunner(runner=runner, max_turns=3, metric=loop, judge=True).run("go")
        assert len(runner.calls) == 3
        assert not any("Has the goal" in c for c in runner.calls)

    async def test_maximize_flips_better(self) -> None:
        loop, _ = make_loop([10, 12, 11], direction=Direction.MAXIMIZE, plateau=10)
        outcome = await GoalRunner(runner=turns("a"), max_turns=2, metric=loop).run("go")
        assert outcome.metric is not None
        assert [p.kept for p in outcome.metric.points] == [True, False]
        assert "+20.0%" in outcome.summary()

    async def test_the_intro_names_the_target_and_guard(self) -> None:
        loop, _ = make_loop([10], target=5, guarded_files=frozenset({"bench.py"}))
        await loop.baseline()
        text = " ".join(loop.intro().split())
        assert "Target: ≤ 5" in text
        assert "Never modify bench.py" in text


class TestStops:
    async def test_target_reached_is_goal_met(self) -> None:
        loop, _ = make_loop([10, 6, 4, 2], target=5)
        outcome = await GoalRunner(runner=turns("a"), max_turns=10, metric=loop).run("go")
        assert outcome.reason is StopReason.GOAL_MET
        assert len(outcome.turns) == 2
        assert outcome.succeeded

    async def test_plateau_stops_after_k_non_improvements(self) -> None:
        loop, _ = make_loop([10, 8, 9, 9, 9, 7], plateau=3)
        outcome = await GoalRunner(runner=turns("a"), max_turns=10, metric=loop).run("go")
        assert outcome.reason is StopReason.PLATEAU
        assert len(outcome.turns) == 4
        assert outcome.succeeded, "8 beat 10 before the plateau"
        assert "no improvement for 3 turns" in outcome.summary()

    async def test_a_plateau_without_improvement_is_not_success(self) -> None:
        loop, _ = make_loop([10, 11, 12], plateau=2)
        outcome = await GoalRunner(runner=turns("a"), max_turns=10, metric=loop).run("go")
        assert outcome.reason is StopReason.PLATEAU
        assert not outcome.succeeded

    async def test_an_unmeasurable_turn_is_reverted_and_counts(self) -> None:
        loop, keeper = make_loop([10, None, None], plateau=2)
        runner = turns("broke it")
        outcome = await GoalRunner(runner=runner, max_turns=10, metric=loop).run("go")
        assert outcome.reason is StopReason.PLATEAU
        assert outcome.metric is not None
        assert outcome.metric.points[0].value is None
        assert outcome.metric.points[0].error == "exit 1"
        assert len(keeper.reverts) == 2
        assert "nothing usable (exit 1)" in runner.calls[1]

    async def test_a_failed_until_check_rejects_a_better_number_unmeasured(self) -> None:
        loop, keeper = make_loop([10, 5], plateau=1)
        runner = turns("cheated")
        outcome = await GoalRunner(
            runner=runner, verify=fixed(False, "1 failed"), max_turns=3, metric=loop
        ).run("go")
        assert outcome.reason is StopReason.PLATEAU
        assert loop.measure.calls == [0], "only the baseline was measured"  # type: ignore[attr-defined]
        point = outcome.metric.points[0]  # type: ignore[union-attr]
        assert point.rejected_by == "the verification command failed"
        assert not point.kept and keeper.reverts

    async def test_a_passing_until_check_does_not_stop_the_loop(self) -> None:
        loop, _ = make_loop([10, 9, 8], plateau=5)
        outcome = await GoalRunner(
            runner=turns("a"), verify=fixed(True, ""), max_turns=2, metric=loop
        ).run("go")
        assert outcome.reason is StopReason.BUDGET_EXHAUSTED
        assert len(outcome.turns) == 2

    async def test_editing_a_guarded_file_is_rejected_unmeasured(self) -> None:
        keeper = FakeKeeper(changed={"bench.py", "data.txt"})
        loop, _ = make_loop([10, 1], keeper=keeper, plateau=2, guarded_files=frozenset({"bench.py"}))
        runner = turns("edited the benchmark")
        outcome = await GoalRunner(runner=runner, max_turns=2, metric=loop).run("go")
        point = outcome.metric.points[0]  # type: ignore[union-attr]
        assert point.rejected_by == "it changed bench.py"
        assert loop.measure.calls == [0]  # type: ignore[attr-defined]
        assert "rejected before measuring (it changed bench.py)" in runner.calls[1]

    async def test_a_raising_turn_settles_to_the_best(self) -> None:
        loop, keeper = make_loop([10, 8], plateau=5)

        async def run(prompt: str) -> TurnResult:
            if "improved" in prompt:
                raise RuntimeError("provider went away")
            return TurnResult(text="ok", files_changed=[])

        outcome = await GoalRunner(runner=run, max_turns=5, metric=loop).run("go")
        assert outcome.reason is StopReason.FAILED
        assert keeper.snapshots[-1] == "metric · settle"

    async def test_an_unmeasurable_baseline_is_fatal(self) -> None:
        loop, _ = make_loop([None])
        with pytest.raises(MetricError, match="cannot be measured at the start"):
            await loop.baseline()


class TestTelemetry:
    async def test_one_event_per_measurement(self) -> None:
        records: list[dict[str, Any]] = []

        class Sink:
            def emit(self, record: dict[str, Any]) -> None:
                records.append(record)

            def close(self) -> None:
                pass

        telemetry.configure([Sink()])
        try:
            loop, _ = make_loop([10, 8, 9], plateau=5, session="s1")
            await GoalRunner(runner=turns("a"), max_turns=2, metric=loop).run("go")
        finally:
            telemetry.configure([])
        metric = [r for r in records if r["name"] == "metric"]
        assert [r["attrs"]["turn"] for r in metric] == [0, 1, 2]
        assert [r["attrs"]["kept"] for r in metric] == [True, True, False]
        assert metric[2]["attrs"]["best"] == 8
        assert all(r["session"] == "s1" for r in metric)


# --- real git --------------------------------------------------------------------------


@pytest.fixture
async def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    await run_git(root, "init", "-q", "-b", "main")
    await run_git(root, "config", "user.email", "t@example.com")
    await run_git(root, "config", "user.name", "t")
    (root / "data.txt").write_text("10\n")
    (root / ".gitignore").write_text("build/\n")
    await run_git(root, "add", "-A")
    await run_git(root, "commit", "-q", "-m", "init")
    return root


class TestCheckpointerRevert:
    async def test_changed_between_sees_untracked_files(self, repo: Path) -> None:
        cp = GitCheckpointer(repo)
        base = await cp.take("a")
        (repo / "data.txt").write_text("5\n")
        (repo / "extra.txt").write_text("new\n")
        (repo / ".gitignore").unlink()
        other = await cp.take("b")
        assert base and other
        changed, added = await cp.changed_between(base, other)
        assert changed == [".gitignore", "data.txt"]
        assert added == ["extra.txt"]

    async def test_revert_restores_removes_and_leaves_the_index_alone(self, repo: Path) -> None:
        cp = GitCheckpointer(repo)
        (repo / "staged.txt").write_text("mine\n")
        await run_git(repo, "add", "staged.txt")
        (repo / "build").mkdir()
        (repo / "build" / "out.bin").write_bytes(b"\x00")
        best = await cp.take("best")

        (repo / "data.txt").write_text("9\n")
        (repo / "extra.txt").write_text("junk\n")
        (repo / "build" / "out.bin").write_bytes(b"\x01")
        current = await cp.take("worse")
        assert best and current

        restored, removed = await cp.revert_to(best, current=current)
        assert restored == ["data.txt"] and removed == ["extra.txt"]
        assert (repo / "data.txt").read_text() == "10\n"
        assert not (repo / "extra.txt").exists()
        assert (repo / "build" / "out.bin").read_bytes() == b"\x01", "ignored files are not touched"
        staged = await run_git(repo, "diff", "--cached", "--name-only")
        assert staged.strip() == "staged.txt", "the user's index survives"

    async def test_revert_refuses_a_path_outside_the_workspace(self, repo: Path) -> None:
        cp = GitCheckpointer(repo)
        best = await cp.take("best")
        assert best
        outside = repo.parent / "outside.txt"
        outside.write_text("keep\n")
        fake_current = Checkpoint(tree=best.tree, files_tracked=1)

        async def changed(base: Checkpoint, other: Checkpoint) -> tuple[list[str], list[str]]:
            return [], ["../outside.txt"]

        cp.changed_between = changed  # type: ignore[method-assign]
        _, removed = await cp.revert_to(best, current=fake_current)
        assert removed == [] and outside.exists()


class TestThroughGit:
    async def test_the_tree_ends_at_the_best_state(self, repo: Path, tmp_path: Path) -> None:
        """data.txt: 10 → 5 (kept) → 9 plus a stray file (reverted) → 3 (kept)."""
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        session = await store.create_session(workdir=str(repo))
        (repo / "staged.txt").write_text("mine\n")
        await run_git(repo, "add", "staged.txt")

        script = tmp_path / "measure.sh"  # outside the workspace: never in a snapshot
        script.write_text("#!/bin/sh\ncat data.txt\n")
        keeper = CheckpointKeeper(GitCheckpointer(repo), store=store, session_id=session.id)
        loop = MetricLoop(
            measure=MetricCommand(CommandCheck(f"sh {script}", repo)).measure,
            keeper=keeper,
            direction=Direction.MINIMIZE,
            command=f"sh {script}",
            plateau=5,
        )
        edits = iter([("5\n", None), ("9\n", "junk\n"), ("3\n", None)])

        async def run(prompt: str) -> TurnResult:
            value, extra = next(edits)
            (repo / "data.txt").write_text(value)
            if extra:
                (repo / "extra.txt").write_text(extra)
            return TurnResult(text=f"set {value.strip()}", files_changed=["data.txt"])

        try:
            assert await loop.baseline() == 10
            outcome = await GoalRunner(runner=run, max_turns=3, metric=loop).run("lower it")
            rows = await store.list_checkpoints(session.id)
        finally:
            await store.close()

        assert (repo / "data.txt").read_text() == "3\n"
        assert not (repo / "extra.txt").exists()
        history = outcome.metric
        assert history is not None
        assert [p.kept for p in history.points] == [True, False, True]
        assert history.points[1].restored == ["data.txt"]
        assert history.points[1].removed == ["extra.txt"]
        assert history.best == 3 and history.best_turn == 3
        assert len(rows) == 1 and rows[0].label == "metric · baseline"
        assert keeper.baseline_row_id == rows[0].id
        staged = await run_git(repo, "diff", "--cached", "--name-only")
        assert staged.strip() == "staged.txt"

    async def test_settle_after_a_cancel_returns_to_the_best(self, repo: Path, tmp_path: Path) -> None:
        keeper = CheckpointKeeper(GitCheckpointer(repo))
        loop = MetricLoop(
            measure=MetricCommand(CommandCheck("cat data.txt", repo)).measure,
            keeper=keeper,
            direction=Direction.MINIMIZE,
            command="cat data.txt",
        )
        await loop.baseline()
        (repo / "data.txt").write_text("4\n")
        await loop.after_turn(1, "set 4", verified=None)

        async def run(prompt: str) -> TurnResult:
            (repo / "data.txt").write_text("99\n")
            (repo / "half.txt").write_text("partial\n")
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await GoalRunner(runner=run, max_turns=3, metric=loop).run("go")
        await loop.settle()
        await loop.settle()  # idempotent
        assert (repo / "data.txt").read_text() == "4\n"
        assert not (repo / "half.txt").exists()

    async def test_a_non_repo_is_not_available(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert not await CheckpointKeeper(GitCheckpointer(plain)).available()


# --- the command line ------------------------------------------------------------------


class TestCli:
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--metric", "bench"], "exactly one of --minimize or --maximize"),
            (["--metric", "bench", "--minimize", "--maximize"], "exactly one"),
            (["--minimize"], "need --metric"),
            (["--target", "3"], "need --metric"),
            (["--metric", "bench", "--minimize", "--plateau", "0"], "--plateau must be at least 1"),
        ],
    )
    def test_refusals(self, args: list[str], message: str, isolated_home: Path) -> None:
        from ramp.cli.main import app

        result = CliRunner().invoke(app, ["goal", "do it", *args])
        assert result.exit_code == 2, result.output
        assert message in result.output

    def test_metric_needs_a_git_repository(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: Any
    ) -> None:
        from ramp.cli import main as cli
        from ramp.cli.runtime import Runtime

        plain = tmp_path / "plain"
        plain.mkdir()
        original = Runtime.create

        async def create(**kwargs: Any) -> Runtime:
            return await original(home=isolated_home, **kwargs)

        monkeypatch.setattr(Runtime, "create", create)
        result = CliRunner().invoke(
            cli.app, ["goal", "do it", "-C", str(plain), "--metric", "true", "--minimize"]
        )
        assert result.exit_code == 2, result.output
        assert "needs a git repository" in result.output


class TestTui:
    async def test_goal_metric_is_reported_as_cli_only(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        from ramp.cli.runtime import Runtime
        from ramp.tui.app import RampApp
        from ramp.tui.commands import dispatch
        from ramp.tui.widgets import Notice

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test() as pilot:
                await pilot.pause()
                await dispatch(app, "goal", "make it fast --metric bench --minimize")
                await pilot.pause()
                text = "\n".join(
                    w.notice_text for w in app.transcript.children if isinstance(w, Notice)
                )
            assert "waive goal" in text
            assert "--metric" in text
        finally:
            await runtime.aclose()
