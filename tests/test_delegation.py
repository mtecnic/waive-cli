"""Subagents that write.

A read-only subagent is a context-economy trick. One that writes is a second agent
editing the same repository, and everything interesting here is about keeping that from
being the disaster it sounds like: each gets a private worktree seeded from the parent's
*working* tree, its changes are applied back only if they apply cleanly, and the worktree
is removed whatever happens -- including on the paths where nothing returns normally.

The runner is driven through the real `Runtime` where it matters, because the wiring is
the part that breaks. A subagent handed the parent's workdir by accident type-checks
perfectly and destroys the user's tree at run time.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from ramp.agent.delegation import (
    DelegationResult,
    DelegationTask,
    Delegator,
    SubagentOutcome,
    render,
)
from ramp.agent.worktree import WorktreeError, apply_to, create, remove
from ramp.cli.runtime import Runtime
from ramp.config.schema import PermissionConfig
from ramp.context.prompt import build_subagent_prompt
from ramp.permission.manager import PermissionManager, PermissionRequest
from ramp.tui.presentation import kind_of


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(workspace: Path) -> Path:
    git(workspace, "init", "-q", "-b", "main")
    git(workspace, "config", "user.email", "test@example.invalid")
    git(workspace, "config", "user.name", "Test")
    (workspace / "alpha.py").write_text("alpha original\n")
    (workspace / "beta.py").write_text("beta original\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "initial")
    return workspace


@pytest.fixture
async def runtime(repo: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=repo, home=isolated_home)
    yield rt
    await rt.aclose()


class TestTheTaskPrompt:
    def test_a_writing_task_is_told_to_carry_it_out(self) -> None:
        prompt = DelegationTask(goal="add a flag", write=True).to_prompt()

        assert "your own private copy" in prompt
        assert "Investigate and report back" not in prompt

    def test_a_reading_task_is_still_told_to_investigate(self) -> None:
        prompt = DelegationTask(goal="where is auth?").to_prompt()

        assert "Investigate and report back" in prompt
        assert "private copy" not in prompt

    def test_a_reading_task_is_told_where_a_long_answer_goes(self) -> None:
        """The subagent's reply lands whole in the parent's context, uncapped."""
        reading = DelegationTask(goal="list every route").to_prompt()
        writing = DelegationTask(goal="add a route", write=True).to_prompt()

        assert "write it to your scratch directory" in reading
        assert "scratch directory" not in writing


class TestTheWritingPrompt:
    def test_it_does_not_claim_the_subagent_cannot_edit(self) -> None:
        """The read-only prompt says outright "You cannot edit files, run commands".
        Handing those tools to an agent holding it produces one that has them and
        believes it does not."""
        prompt = build_subagent_prompt(write=True)

        assert "cannot edit files" not in prompt
        assert "edit and run commands freely" in prompt

    def test_the_read_only_prompt_is_unchanged(self) -> None:
        assert "cannot edit files" in build_subagent_prompt()

    def test_a_writing_subagent_is_told_to_stay_in_its_own_directory(self) -> None:
        """Absolute paths in the parent's message point at the parent's copy."""
        prompt = build_subagent_prompt(write=True)

        assert "relative paths" in prompt

    def test_both_keep_the_untrusted_content_rules(self) -> None:
        for prompt in (build_subagent_prompt(), build_subagent_prompt(write=True)):
            assert "pass it on" in prompt


class TestReporting:
    def test_a_writing_result_lists_its_files(self) -> None:
        rendered = render(
            [
                DelegationResult(
                    goal="add a flag",
                    summary="Added it.",
                    write=True,
                    files_changed=["cli.py", "test_cli.py"],
                )
            ]
        )

        assert "cli.py" in rendered
        assert "test_cli.py" in rendered

    def test_the_diff_is_not_dumped_into_the_context(self) -> None:
        """A patch is routinely larger than everything else in the turn put together,
        and the parent can read the files -- they are in its own tree now."""
        rendered = render(
            [
                DelegationResult(
                    goal="g",
                    summary="done",
                    write=True,
                    files_changed=["a.py"],
                    diff="--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n",
                )
            ]
        )

        assert "@@" not in rendered

    def test_a_subagent_that_changed_nothing_says_so(self) -> None:
        rendered = render([DelegationResult(goal="g", summary="nothing to do", write=True)])

        assert "changed no files" in rendered

    def test_a_reading_result_is_unchanged(self) -> None:
        rendered = render([DelegationResult(goal="where?", summary="in auth.py:12")])

        assert rendered == "### where?\nin auth.py:12"


class TestApplyingWorkBack:
    async def test_changes_land_in_the_parent(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            (wt.path / "alpha.py").write_text("alpha edited by subagent\n")
            (wt.path / "gamma.py").write_text("brand new\n")

            changed, _skipped = await apply_to(wt, repo)

            assert changed == ["alpha.py", "gamma.py"]
            assert (repo / "alpha.py").read_text() == "alpha edited by subagent\n"
            assert (repo / "gamma.py").read_text() == "brand new\n"
        finally:
            await remove(wt)

    async def test_a_deletion_lands_too(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            (wt.path / "beta.py").unlink()
            await apply_to(wt, repo)

            assert not (repo / "beta.py").exists()
        finally:
            await remove(wt)

    async def test_two_subagents_on_separate_files_both_land(self, repo: Path) -> None:
        """The intended shape: the parent partitions the work."""
        one, two = await create(repo, "s1"), await create(repo, "s2")
        try:
            (one.path / "alpha.py").write_text("from one\n")
            (two.path / "beta.py").write_text("from two\n")

            await apply_to(one, repo)
            await apply_to(two, repo)

            assert (repo / "alpha.py").read_text() == "from one\n"
            assert (repo / "beta.py").read_text() == "from two\n"
        finally:
            await remove(one)
            await remove(two)

    async def test_a_collision_is_refused_and_changes_nothing(self, repo: Path) -> None:
        """When the parent gets partitioning wrong, this is where it finds out. A
        half-applied patch with conflict markers in it would be far worse than a
        refusal -- git validates every hunk before writing the first."""
        one, two = await create(repo, "s1"), await create(repo, "s2")
        try:
            (one.path / "alpha.py").write_text("from one\n")
            (two.path / "alpha.py").write_text("from two\n")

            await apply_to(one, repo)
            with pytest.raises(WorktreeError, match="none of the subagent's changes"):
                await apply_to(two, repo)

            assert (repo / "alpha.py").read_text() == "from one\n"
            assert "<<<<" not in (repo / "alpha.py").read_text()
        finally:
            await remove(one)
            await remove(two)

    async def test_the_parents_staged_changes_survive(self, repo: Path) -> None:
        """No --index, precisely so that a delegation is invisible to the user's own
        staging."""
        (repo / "beta.py").write_text("staged by the user\n")
        git(repo, "add", "beta.py")

        wt = await create(repo, "s1")
        try:
            (wt.path / "alpha.py").write_text("from the subagent\n")
            await apply_to(wt, repo)

            assert git(repo, "diff", "--cached", "--name-only").strip() == "beta.py"
        finally:
            await remove(wt)

    async def test_build_artefacts_do_not_travel_back(self, repo: Path) -> None:
        """Found live, twice. A subagent verifies its work by importing a module, which
        leaves __pycache__ behind. The first run's .pyc landed in the parent; the second
        subagent's patch was then refused for trying to create a file that already
        existed, taking its perfectly good docstring edit down with it."""
        wt = await create(repo, "s1")
        try:
            (wt.path / "alpha.py").write_text("alpha with a docstring\n")
            (wt.path / "__pycache__").mkdir()
            (wt.path / "__pycache__" / "alpha.pyc").write_bytes(bytes(range(256)))

            changed, _skipped = await apply_to(wt, repo)

            assert changed == ["alpha.py"]
            assert (repo / "alpha.py").read_text() == "alpha with a docstring\n"
            assert not (repo / "__pycache__").exists()
        finally:
            await remove(wt)

    async def test_two_subagents_both_generating_junk_still_both_land(
        self, repo: Path
    ) -> None:
        """The exact live failure, end to end."""
        one, two = await create(repo, "s1"), await create(repo, "s2")
        try:
            for tree, name in ((one, "alpha"), (two, "beta")):
                (tree.path / f"{name}.py").write_text(f"{name} documented\n")
                (tree.path / "__pycache__").mkdir()
                (tree.path / "__pycache__" / f"{name}.pyc").write_bytes(b"\x00junk")

            assert (await apply_to(one, repo))[0] == ["alpha.py"]
            assert (await apply_to(two, repo))[0] == ["beta.py"]
            assert (repo / "alpha.py").read_text() == "alpha documented\n"
            assert (repo / "beta.py").read_text() == "beta documented\n"
        finally:
            await remove(one)
            await remove(two)

    async def test_a_real_binary_file_still_comes_across(self, repo: Path) -> None:
        """--binary on the diff. Without it a binary shows as "Binary files a and b
        differ" with no payload, and `git apply` refuses the whole patch."""
        wt = await create(repo, "s1")
        try:
            blob = bytes(range(256)) * 4
            (wt.path / "asset.png").write_bytes(blob)

            assert await apply_to(wt, repo) == (["asset.png"], [])
            assert (repo / "asset.png").read_bytes() == blob
        finally:
            await remove(wt)

    async def test_doing_nothing_applies_nothing(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            assert await apply_to(wt, repo) == ([], [])
        finally:
            await remove(wt)


class TestTheRunner:
    """Driven through the real Runtime, because the failure being guarded against is a
    wiring one: a subagent given the parent's workdir behaves perfectly right up until
    it edits the user's files."""

    async def test_a_writing_subagent_gets_its_own_directory(
        self, runtime: Runtime, repo: Path
    ) -> None:
        seen: dict[str, Path] = {}
        original = runtime._run_subagent

        async def spy(session, task, tree):  # type: ignore[no-untyped-def]
            seen["workdir"] = tree.path if tree is not None else runtime.workdir
            return SubagentOutcome(summary="ok")

        runtime._run_subagent = spy  # type: ignore[method-assign]
        try:
            await runtime.subagent_runner()(DelegationTask(goal="g", write=True))
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert seen["workdir"] != repo, "the subagent was handed the parent's tree"
        assert (repo / "alpha.py").read_text() == "alpha original\n"

    async def test_a_reading_subagent_shares_the_parents_directory(
        self, runtime: Runtime, repo: Path
    ) -> None:
        """It cannot write, so a worktree would be cost with no benefit -- and it would
        be looking at a copy rather than at the files it was asked about."""
        seen: dict[str, object] = {}
        original = runtime._run_subagent

        async def spy(session, task, tree):  # type: ignore[no-untyped-def]
            seen["tree"] = tree
            return SubagentOutcome(summary="ok")

        runtime._run_subagent = spy  # type: ignore[method-assign]
        try:
            await runtime.subagent_runner()(DelegationTask(goal="g"))
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert seen["tree"] is None

    async def test_the_worktree_is_gone_when_it_finishes(
        self, runtime: Runtime, repo: Path
    ) -> None:
        original = runtime._run_subagent
        captured: dict[str, Path] = {}

        async def spy(session, task, tree):  # type: ignore[no-untyped-def]
            captured["path"] = tree.path
            (tree.path / "alpha.py").write_text("edited\n")
            return SubagentOutcome(summary="ok")

        runtime._run_subagent = spy  # type: ignore[method-assign]
        try:
            outcome = await runtime.subagent_runner()(
                DelegationTask(goal="g", write=True)
            )
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert outcome.files_changed == ["alpha.py"]
        assert (repo / "alpha.py").read_text() == "edited\n", "the work did not land"
        assert not captured["path"].exists(), "the worktree outlived the subagent"

    async def test_a_failing_subagent_strands_no_worktree(
        self, runtime: Runtime, repo: Path
    ) -> None:
        original = runtime._run_subagent

        async def boom(session, task, tree):  # type: ignore[no-untyped-def]
            raise RuntimeError("the model fell over")

        runtime._run_subagent = boom  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError):
                await runtime.subagent_runner()(DelegationTask(goal="g", write=True))
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1

    async def test_a_cancelled_subagent_strands_no_worktree(
        self, runtime: Runtime, repo: Path
    ) -> None:
        """A timed-out delegation reaches the runner as a cancellation, and the cleanup
        runs inside an already-cancelled coroutine. This is the path the plan called out
        as the one to write first and test hardest."""
        original = runtime._run_subagent
        running = asyncio.Event()

        async def hang(session, task, tree):  # type: ignore[no-untyped-def]
            running.set()
            await asyncio.sleep(3600)
            return SubagentOutcome(summary="never")

        runtime._run_subagent = hang  # type: ignore[method-assign]
        try:
            task = asyncio.create_task(
                runtime.subagent_runner()(DelegationTask(goal="g", write=True))
            )
            await running.wait()
            assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1

    async def test_a_timed_out_delegation_reports_the_work_was_discarded(
        self, runtime: Runtime
    ) -> None:
        original = runtime._run_subagent

        async def hang(session, task, tree):  # type: ignore[no-untyped-def]
            await asyncio.sleep(3600)
            return SubagentOutcome(summary="never")

        runtime._run_subagent = hang  # type: ignore[method-assign]
        try:
            result = await Delegator(runtime.subagent_runner(), timeout=0.3).delegate(
                DelegationTask(goal="g", write=True)
            )
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert not result.ok
        assert "discarded" in result.error


class TestPlanMode:
    async def test_writing_delegation_is_refused_in_plan_mode(
        self, workspace: Path
    ) -> None:
        """`delegate` keeps mutates=False so investigating stays available in plan mode,
        which means the registry's blanket check never fires and the tool has to make
        this call itself."""
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        async def runner(task: DelegationTask) -> SubagentOutcome:
            raise AssertionError("a subagent must not have been started")

        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "delegate",
            {"goals": ["change the parser"], "write": True},
            ToolContext(
                session_id="s1",
                workdir=workspace,
                permission=PermissionManager(PermissionConfig(mode="auto")),
                delegator=Delegator(runner),
                read_only=True,
            ),
        )

        assert result.is_error
        assert "plan mode" in result.content

    async def test_reading_delegation_still_works_in_plan_mode(
        self, workspace: Path
    ) -> None:
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        async def runner(task: DelegationTask) -> SubagentOutcome:
            return SubagentOutcome(summary="found it in auth.py")

        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "delegate",
            {"goals": ["where is auth?"]},
            ToolContext(
                session_id="s1",
                workdir=workspace,
                permission=PermissionManager(PermissionConfig(mode="auto")),
                delegator=Delegator(runner),
                read_only=True,
            ),
        )

        assert not result.is_error
        assert "auth.py" in result.content


class TestDepthOne:
    """A subagent never sees `delegate` at all.

    Before the `requires_handler` gate, 4 of the first 36 recorded delegate calls
    were subagents burning a whole round on the refusal. Hidden beats refused."""

    def _context(self, workspace: Path, delegator: object = None):  # type: ignore[no-untyped-def]
        from ramp.tool.base import ToolContext

        return ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            delegator=delegator,
        )

    def test_hidden_without_a_delegator(self, workspace: Path) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        offered = {t.name for t in registry.available(self._context(workspace))}
        assert "delegate" not in offered

    def test_offered_with_one(self, workspace: Path) -> None:
        from ramp.tool.registry import ToolRegistry

        async def runner(task: DelegationTask) -> SubagentOutcome:
            return SubagentOutcome(summary="ok")

        registry = ToolRegistry()
        registry.discover()
        offered = {
            t.name
            for t in registry.available(self._context(workspace, Delegator(runner)))
        }
        assert "delegate" in offered

    async def test_calling_it_anyway_gets_the_delegate_refusal(
        self, workspace: Path
    ) -> None:
        """Hidden is not unreachable; the refusal must be delegation's own words,
        not ask_user's."""
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "delegate", {"goals": ["look around"]}, self._context(workspace)
        )
        assert result.is_error
        assert "cannot delegate again" in result.content
        assert "nobody is present" not in result.content


class TestTheSharedPermissionModal:
    async def test_concurrent_asks_are_serialised(self) -> None:
        """One instance, one handler, four subagents. Racing, the user sees four
        overlapping dialogs and answers the last one for all of them."""
        overlapping = False
        active = 0

        async def handler(request: PermissionRequest) -> tuple[bool, bool]:
            nonlocal overlapping, active
            active += 1
            overlapping = overlapping or active > 1
            await asyncio.sleep(0.02)
            active -= 1
            return True, False

        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        await asyncio.gather(
            *(manager.check("bash", f"cmd-{i}") for i in range(4))
        )

        assert not overlapping, "two permission prompts were open at once"

    async def test_the_answer_to_one_covers_the_rest(self) -> None:
        """"Allow for this session" was already meant to work this way; racing callers
        all got past the scope lookup before the first answer was remembered."""
        asked = 0

        async def handler(request: PermissionRequest) -> tuple[bool, bool]:
            nonlocal asked
            asked += 1
            await asyncio.sleep(0.02)
            return True, True

        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        decisions = await asyncio.gather(
            *(manager.check("bash", "same-command") for _ in range(4))
        )

        assert asked == 1, f"the user was asked {asked} times for the same thing"
        assert all(d.allowed for d in decisions)

    async def test_a_distinct_question_is_still_asked(self) -> None:
        asked: list[str | None] = []

        async def handler(request: PermissionRequest) -> tuple[bool, bool]:
            asked.append(request.resource)
            return True, True

        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        await asyncio.gather(
            manager.check("bash", "one"), manager.check("bash", "two")
        )

        assert sorted(a or "" for a in asked) == ["one", "two"]


class TestWatchingSubagentsWork:
    """A writing delegation can run for minutes behind one lane line reading "working
    with 3 subagents…". Their events go to their own actors and are dropped by the drain
    loop that only wants the final text, so without a sink there is no way to tell a
    subagent running tests from one that has hung."""

    async def test_a_subagents_tool_call_reaches_the_lane(
        self, runtime: Runtime
    ) -> None:
        from ramp.session import events as ev
        from ramp.tui.app import RampApp

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.lane.start(kind_of("delegate"))
            runtime._forward(
                "read parser.py",
                ev.ToolCallStartEvent("c1", "read_file", {"path": "parser.py"}),
            )
            await pilot.pause()

            assert "read parser.py" in app.lane.relay_text
            assert "parser.py" in app.lane.relay_text

    async def test_the_relay_clears_when_the_subagent_finishes(
        self, runtime: Runtime
    ) -> None:
        from ramp.session import events as ev
        from ramp.tui.app import RampApp

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.lane.start(kind_of("delegate"))
            runtime._forward("abcd1234", ev.ToolCallStartEvent("c1", "read_file", {"path": "x.py"}))
            runtime._forward("abcd1234", ev.TurnComplete("s", "done", 1, 1, 1, 0.1, 1, 10, True))
            await pilot.pause()

            assert app.lane.relay_text == ""

    async def test_no_sink_installed_is_not_an_error(self, runtime: Runtime) -> None:
        """Headless runs and evals never install one."""
        from ramp.session import events as ev

        runtime._forward("abcd", ev.ToolCallStartEvent("c1", "read_file", {}))

    async def test_a_sink_that_raises_does_not_stop_the_subagent(
        self, runtime: Runtime
    ) -> None:
        """The thing that must never happen is a subagent stalling because nobody is
        watching properly."""
        from ramp.session import events as ev

        def broken(origin: str, event: object) -> None:
            raise RuntimeError("the UI fell over")

        runtime.set_event_sink(broken)
        runtime._forward("abcd", ev.ToolCallStartEvent("c1", "read_file", {}))


class TestUndo:
    """A subagent's worktree is deleted the moment it finishes, so any checkpoint
    rooted there is a row pointing at a directory that no longer exists -- and
    `waive undo` with no arguments takes the newest checkpoint in the store."""

    async def test_a_writing_subagent_leaves_no_checkpoint_of_its_own(
        self, runtime: Runtime, repo: Path
    ) -> None:
        original = runtime._run_subagent

        async def spy(session, task, tree):  # type: ignore[no-untyped-def]
            (tree.path / "alpha.py").write_text("edited\n")
            return SubagentOutcome(summary="ok")

        runtime._run_subagent = spy  # type: ignore[method-assign]
        try:
            await runtime.subagent_runner()(DelegationTask(goal="g", write=True))
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        record = await runtime.store.latest_checkpoint()
        assert record is None or Path(record.workdir or repo).exists(), (
            "undo would try to restore a worktree that no longer exists"
        )

    async def test_the_parents_checkpoint_reverts_a_delegation(
        self, runtime: Runtime, repo: Path
    ) -> None:
        """The granularity a user actually wants: undo the delegation, not one edit
        inside a copy of the repo they never saw."""
        from ramp.agent.checkpoint import GitCheckpointer

        checkpointer = GitCheckpointer(repo)
        before = await checkpointer.take("before delegate")
        assert before is not None

        original = runtime._run_subagent

        async def spy(session, task, tree):  # type: ignore[no-untyped-def]
            (tree.path / "alpha.py").write_text("the subagent's work\n")
            return SubagentOutcome(summary="ok")

        runtime._run_subagent = spy  # type: ignore[method-assign]
        try:
            await runtime.subagent_runner()(DelegationTask(goal="g", write=True))
        finally:
            runtime._run_subagent = original  # type: ignore[method-assign]

        assert (repo / "alpha.py").read_text() == "the subagent's work\n"

        await checkpointer.restore(before)
        assert (repo / "alpha.py").read_text() == "alpha original\n"


class TestCancellingMidDelegation:
    """ctrl-c during a delegation used to do nothing at all.

    The parent actor is parked in `await task` for the whole delegation, so the queued
    `Cancel` is never dequeued and `_cancel_turn` never runs. A user pressing ctrl-c
    waited for every subagent to finish -- or, in the worst case, for the 600-second
    delegate timeout. A second press did not escalate. The token is watched here now.
    """

    async def test_a_cancelled_turn_abandons_its_subagents_promptly(self) -> None:
        started = asyncio.Event()

        async def slow(task: DelegationTask) -> SubagentOutcome:
            started.set()
            await asyncio.sleep(30)
            raise AssertionError("the subagent should have been abandoned")

        cancel = asyncio.Event()
        delegator = Delegator(runner=slow, timeout=30.0)

        async def cancel_once_running() -> None:
            await started.wait()
            cancel.set()

        watcher = asyncio.create_task(cancel_once_running())
        results = await asyncio.wait_for(
            delegator.delegate_all([DelegationTask(goal="find it")], cancel=cancel),
            timeout=5,
        )
        await watcher

        assert len(results) == 1
        assert not results[0].ok
        assert "cancelled" in (results[0].error or "")

    async def test_a_writing_subagent_says_its_work_went(self) -> None:
        """Losing an edit silently would be worse than the wait."""
        started = asyncio.Event()

        async def slow(task: DelegationTask) -> SubagentOutcome:
            started.set()
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

        cancel = asyncio.Event()
        delegator = Delegator(runner=slow, timeout=30.0)
        watcher = asyncio.create_task(_set_when(started, cancel))

        results = await asyncio.wait_for(
            delegator.delegate_all(
                [DelegationTask(goal="fix it", write=True)], cancel=cancel
            ),
            timeout=5,
        )
        await watcher

        assert "discarded" in (results[0].error or "")

    async def test_without_a_token_it_behaves_exactly_as_before(self) -> None:
        """Every other caller passes nothing, and must be unaffected."""

        async def quick(task: DelegationTask) -> SubagentOutcome:
            return SubagentOutcome(summary="done", files_changed=[], diff="", workdir="")

        results = await Delegator(runner=quick).delegate_all([DelegationTask(goal="x")])

        assert results[0].ok
        assert results[0].summary == "done"

    async def test_an_already_cancelled_turn_starts_nothing_long(self) -> None:
        """The token may already be set by the time the tool call runs."""
        cancel = asyncio.Event()
        cancel.set()

        async def slow(task: DelegationTask) -> SubagentOutcome:
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

        results = await asyncio.wait_for(
            Delegator(runner=slow, timeout=30.0).delegate_all(
                [DelegationTask(goal="x")], cancel=cancel
            ),
            timeout=5,
        )

        assert not results[0].ok


async def _set_when(trigger: asyncio.Event, target: asyncio.Event) -> None:
    await trigger.wait()
    target.set()


class TestTheRelayShowsRealWork:
    """The relay line has never worked in production.

    `ToolCallStartEvent` was published from the stream, where only the *name* is known --
    the argument JSON has not finished arriving -- so `_running_detail` returned "" and
    the line read `a3f19c2b · Reading` with no file after it. The test that appeared to
    cover this hand-built an event carrying arguments the real path never set, so it
    passed against broken code for as long as the feature existed.

    These drive the loop instead.
    """

    async def test_the_detail_arrives_through_the_real_path(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.session import events as ev
        from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

        store, build, workspace = harness
        (workspace / "parser.py").write_text("x = 1\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "parser.py"})), text_turn("done")
        )
        events = await run_turn(store, build(provider), "read it")

        starts = [e for e in events if isinstance(e, ev.ToolCallStartEvent)]
        assert len(starts) == 2, "one when the name is known, one when the args are"
        assert starts[0].arguments == {}, "the stream cannot know them yet"
        assert starts[1].arguments["path"] == "parser.py"

    async def test_three_subagents_each_keep_their_own_line(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.session import events as ev
        from ramp.tui.app import RampApp
        from ramp.tui.presentation import Kind
        """One string meant last-writer-wins: the line flickered between three unrelated
        activities and told you nothing about any of them."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.lane.start(Kind.DELEGATE)
            for label, path in (
                ("read goods.ts", "src/data/goods.ts"),
                ("read ocean.ts", "src/render/ocean.ts"),
                ("read mapview.ts", "src/render/mapview.ts"),
            ):
                runtime._forward(
                    label, ev.ToolCallStartEvent("c", "read_file", {"path": path})
                )
            await pilot.pause()

            assert len(app.lane.relay_lines) == 3
            assert "goods.ts" in app.lane.relay_text
            assert "mapview.ts" in app.lane.relay_text

    async def test_a_finished_subagent_retires_its_own_line_only(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.session import events as ev
        from ramp.tui.app import RampApp
        from ramp.tui.presentation import Kind
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.lane.start(Kind.DELEGATE)
            for label in ("read goods.ts", "read ocean.ts"):
                runtime._forward(
                    label, ev.ToolCallStartEvent("c", "read_file", {"path": "x.ts"})
                )
            runtime._forward("read goods.ts", ev.TurnCancelled(session_id="s"))
            await pilot.pause()

            assert set(app.lane.relay_lines) == {"read ocean.ts"}

    async def test_the_argument_less_event_is_not_relayed(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.session import events as ev
        from ramp.tui.app import RampApp
        from ramp.tui.presentation import Kind
        """Relaying it is what produced a line reading "Reading" and nothing else."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.lane.start(Kind.DELEGATE)
            runtime._forward("read goods.ts", ev.ToolCallStartEvent("c", "read_file"))
            await pilot.pause()

            assert app.lane.relay_lines == {}


class TestTheLabel:
    @pytest.mark.parametrize(
        "goal,label",
        [
            # The model orients the subagent first, so every goal in a fan-out starts
            # with the same workspace path. Splitting on the colon without stripping it
            # gives every subagent an identical label.
            (
                "In /home/user/projects/harbor: read src/data/goods.ts and report"
                " the exact exports",
                "read src/data/goods.ts",
            ),
            ("where is auth handled?", "where is auth handled?"),
            ("which callers pass None here?", "which callers pass None here?"),
        ],
    )
    def test_it_names_the_errand(self, goal: str, label: str) -> None:
        from ramp.cli.runtime import _subagent_label

        assert _subagent_label(goal) == label

    def test_a_fan_out_gets_distinct_labels(self) -> None:
        from ramp.cli.runtime import _subagent_label

        goals = [
            f"In /home/user/projects/harbor: read {path} and report its API"
            for path in ("src/data/goods.ts", "src/render/ocean.ts", "src/render/map.ts")
        ]

        assert len({_subagent_label(g) for g in goals}) == 3


class TestPerFileApply:
    """One colliding file no longer vetoes everyone else's work.

    The recorded failure: a stray `.pyc` collided with the parent's tree and the
    ENTIRE diff was rejected, a good one-line edit included. Now the whole patch is
    tried first (clean case unchanged, still atomic), and on failure each file lands
    or is skipped individually, with git's reason attached to every skip.
    """

    async def test_the_clean_files_land_and_the_collision_is_named(
        self, repo: Path
    ) -> None:
        one, two = await create(repo, "s1"), await create(repo, "s2")
        try:
            # s1 creates the collision target; s2 makes one colliding change and one
            # perfectly good, unrelated edit.
            (one.path / "shared.txt").write_text("from one\n")
            (two.path / "shared.txt").write_text("from two\n")
            (two.path / "good.py").write_text("value = 42\n")

            await apply_to(one, repo)
            applied, skipped = await apply_to(two, repo)

            assert applied == ["good.py"]
            assert (repo / "good.py").read_text() == "value = 42\n"
            assert [path for path, _ in skipped] == ["shared.txt"]
            assert skipped[0][1], "the skip must carry git's reason"
            # And the collision target is untouched -- s1's version survives.
            assert (repo / "shared.txt").read_text() == "from one\n"
        finally:
            await remove(one)
            await remove(two)

    async def test_a_fully_clean_patch_never_enters_the_per_file_path(
        self, repo: Path
    ) -> None:
        """The fast path is the atomic whole-patch apply, exactly as before."""
        wt = await create(repo, "s1")
        try:
            (wt.path / "a.py").write_text("a = 1\n")
            (wt.path / "b.py").write_text("b = 2\n")
            applied, skipped = await apply_to(wt, repo)
            assert sorted(applied) == ["a.py", "b.py"]
            assert skipped == []
        finally:
            await remove(wt)

    def test_split_patch_carves_a_multi_file_diff(self) -> None:
        from ramp.agent.worktree import _split_patch

        patch = (
            "diff --git a/x.py b/x.py\nindex 000..111 100644\n--- a/x.py\n+++ b/x.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
            "diff --git a/y.py b/y.py\nnew file mode 100644\nindex 000..222\n"
            "--- /dev/null\n+++ b/y.py\n@@ -0,0 +1 @@\n+created\n"
        )
        pieces = _split_patch(patch)
        assert [path for path, _ in pieces] == ["x.py", "y.py"]
        assert pieces[0][1].startswith("diff --git a/x.py")
        assert "+created" in pieces[1][1]


class TestTeardownSettlesTheInbox:
    """The terminal event now means the bookkeeping is done too.

    The recorded leak: 20 durable_inbox rows stuck `pending` forever and four
    10-second stop timeouts — the drainer saw TurnComplete, tore the actor down,
    and the settle at the end of run_turn never ran. The hermetic pin is the
    ORDERING: run_turn settles before it publishes.
    """

    async def test_the_success_path_settles_before_publishing(self, harness) -> None:  # type: ignore[no-untyped-def]
        """True ordering pin: if the settle raises, the terminal event must never
        have gone out — under the old order TurnComplete was already published."""
        from ramp.session import events as ev_module
        from tests.scripted import ScriptedProvider, text_turn
        from tests.scripted import run_turn as scripted_run_turn

        store, build, _workspace = harness
        loop = build(ScriptedProvider(text_turn("done")))

        original_complete = store.complete_entry

        async def failing_complete(entry_id, **kwargs):
            if kwargs.get("result") == "ok":
                raise RuntimeError("settle exploded")
            return await original_complete(entry_id, **kwargs)

        store.complete_entry = failing_complete  # type: ignore[method-assign]

        events = await scripted_run_turn(store, loop, "hello")

        assert not any(isinstance(e, ev_module.TurnComplete) for e in events), (
            "a failed settle must mean no TurnComplete was published"
        )
        assert any(isinstance(e, ev_module.ErrorEvent) for e in events)

    @pytest.mark.live
    async def test_a_live_delegated_turn_leaves_no_pending_row(self, repo: Path) -> None:
        import asyncio as _asyncio

        from ramp.agent.delegation import DelegationTask
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=repo)
        try:
            runner = runtime.subagent_runner()
            await _asyncio.wait_for(
                runner(DelegationTask(goal="reply with the single word DONE and stop")),
                timeout=240,
            )
            cursor = await runtime.store.db.execute(
                "SELECT COUNT(*) FROM durable_inbox WHERE kind='prompt' "
                "AND status IN ('pending','executing')"
            )
            assert (await cursor.fetchone())[0] == 0, "the prompt row must be settled"
        finally:
            await runtime.aclose()


class TestAGoalWrittenAsAnObject:
    """A model passed `goals` as objects -- `{"goal": ..., "context": ..., "pattern":
    ..., "target": ...}` -- got `invalid_arguments` on all three, and reissued the whole
    delegation. The shape is from that session."""

    def test_it_is_folded_into_the_question_with_nothing_dropped(self) -> None:
        from ramp.tool.builtin.delegate import DelegateInput

        args = {
            "goals": [
                {"context": "a three.js game", "goal": "Recover the deleted ocean shader", "pattern": "vec2", "target": "src/render/ocean.ts"},
                {"goal": "Does a loaded save restore the ship position?"},
                "Which keys does the input handler bind?",
            ]
        }
        goals = DelegateInput.model_validate(args).goals
        assert goals[0].startswith("Recover the deleted ocean shader")
        for kept in ("context: a three.js game", "pattern: vec2", "target: src/render/ocean.ts"):
            assert kept in goals[0]
        assert goals[1] == "Does a loaded save restore the ship position?"
        assert goals[2] == "Which keys does the input handler bind?"

    def test_an_object_with_no_question_still_fails_clearly(self) -> None:
        import pydantic

        from ramp.tool.builtin.delegate import DelegateInput

        with pytest.raises(pydantic.ValidationError):
            DelegateInput.model_validate({"goals": [{"pattern": "vec2"}]})


class TestASubagentThatRunsOutOfTimeStillReports:
    """50 subagents over 18 delegations were killed at the deadline, and the parent got
    `[failed: subagent exceeded 300s]` and its own goal back. One had written a finished
    168-line report into scratch a second before. The runner now keeps the deadline:
    it stops the step in flight, asks once with no tools, and names what was written."""

    async def test_findings_and_the_report_come_back(self, repo: Path, isolated_home: Path, tmp_path: Path) -> None:
        import asyncio
        import json as _json

        import httpx

        from ramp.agent.delegation import Delegator, render
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.request import ModelInfo
        from tests.scripted import text_turn, tool_turn

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\nagent:\n  delegate_timeout: 1.5\n"
        )
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        report = scratch / "report.md"
        asked: list[dict] = []  # type: ignore[type-arg]

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m", "max_model_len": 100000}]})
            if request.url.path == "/tokenize":
                return httpx.Response(200, json={"count": 100})
            body = _json.loads(request.content)
            asked.append(body)
            if len(asked) == 1:
                return httpx.Response(200, content=tool_turn(("c1", "write_file", {"path": str(report), "content": "# findings\nship spawns at 12,34\n"})))
            if len(asked) == 2:
                await asyncio.sleep(30)  # the step that would have run past the deadline
            return httpx.Response(200, content=text_turn("The ship spawns aground at 12,34; details in report.md."))

        rt = await Runtime.create(workdir=repo, home=isolated_home)
        try:
            rt.providers._endpoints["test"]._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            rt.providers._discovered["test"] = DiscoveryResult(
                address="http://test.lan", healthy=True, models=[ModelInfo(id="m", context_window=100000)]
            )
            delegator = Delegator(rt.subagent_runner(scratch), timeout=60)
            result = await delegator.delegate(DelegationTask(goal="why is the ship stuck?"))
        finally:
            await rt.aclose()

        assert report.is_file(), "the subagent's write landed in scratch"
        assert result.ok and result.partial
        assert "aground at 12,34" in result.summary
        assert result.scratch_files == [str(report.resolve())]
        # No tools at all: `tool_choice: none` with the tools kept produced degenerate
        # output on vLLM under concurrent requests.
        assert "tools" not in asked[-1] and "tool_choice" not in asked[-1]
        assert "Time is up" in asked[-1]["messages"][-1]["content"]
        rendered = render([result])
        assert "ran out of time" in rendered and str(report.resolve()) in rendered
        assert "[failed" not in rendered


class TestTheFinalWordIsKeptHonest:
    def test_a_repetition_loop_is_not_a_report(self) -> None:
        """Measured live: a fast model with thinking off answered one subagent's history
        with "ductductduct..." on every attempt, while a 27B answered the same request
        cleanly. A loop compresses to ~0.015 of its size; prose and code sit near 0.5,
        and even a list of sixty file paths at 0.185."""
        from ramp.cli.runtime import degenerate

        assert degenerate("!" + "duct" * 400)
        assert not degenerate("\n".join(f"- src/render/file{i}.ts:{i * 10}" for i in range(60)))
        assert not degenerate(Path(__file__).read_text()[:3000])
        assert not degenerate("ok " * 50), "too short to judge"

    async def test_an_answer_cut_off_by_the_budget_is_kept(
        self, repo: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The final word is streamed: one measured live took 58 s, and a budget that
        threw away an answer half-written returned nothing three times running."""
        import asyncio
        import json as _json

        import httpx

        from ramp.agent.delegation import Delegator
        from ramp.cli import runtime as runtime_module
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.request import ModelInfo
        from tests.scripted import chunk, tool_turn

        monkeypatch.setattr(runtime_module, "final_word_budget", lambda deadline: 1.0)
        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\nagent:\n  delegate_timeout: 1.0\n"
        )
        calls = 0

        async def slow_answer():  # type: ignore[no-untyped-def]
            yield chunk({"role": "assistant", "content": ""}).encode()
            yield chunk({"content": "The save restores lat/lon at state.ts:82"}).encode()
            await asyncio.sleep(30)  # still writing when the budget runs out

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m", "max_model_len": 100000}]})
            if request.url.path == "/tokenize":
                return httpx.Response(200, json={"count": 100})
            calls += 1
            body = _json.loads(request.content)
            if "tools" in body and calls == 1:
                return httpx.Response(200, content=tool_turn(("c1", "terminal", {"command": "sleep 30"})))
            if "tools" in body:
                await asyncio.sleep(30)
            return httpx.Response(200, content=slow_answer())

        rt = await Runtime.create(workdir=repo, home=isolated_home)
        try:
            rt.providers._endpoints["test"]._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            rt.providers._discovered["test"] = DiscoveryResult(
                address="http://test.lan", healthy=True, models=[ModelInfo(id="m", context_window=100000)]
            )
            result = await Delegator(rt.subagent_runner(tmp_path), timeout=60).delegate(DelegationTask(goal="g"))
        finally:
            await rt.aclose()
        assert result.partial
        assert "state.ts:82" in result.summary and "[cut off" in result.summary
