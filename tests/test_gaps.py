"""Tests for the capabilities added after the first pass.

Each corresponds to a gap identified against ARCH.md: things the spec named but never
got built, and things the spec never contemplated at all.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from ramp.agent.delegation import (
    DelegationTask,
    Delegator,
    SubagentOutcome,
    render,
)
from ramp.config.migrate import migrate
from ramp.config.schema import PermissionConfig, ToolConfig
from ramp.context.prompt import build_base_prompt, model_hint
from ramp.context.references import expand
from ramp.cron.delivery import DeliveryMode, DeliveryTarget, deliver, history
from ramp.file.diagnostics import Severity, run_diagnostics
from ramp.file.ignore import load as load_ignore
from ramp.file.output_store import OutputStore
from ramp.file.skeleton import clip_line
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.hooks import Hook, HookEvent, HookRunner, load_hooks
from ramp.tool.packs import describe, resolve
from ramp.tool.registry import ToolRegistry

#: The range a spill preview leaves out, in the spill file's own line numbers.
OMITTED = re.compile(r"\n\n\[\.\.\. lines (\d+)-(\d+) of the saved output omitted \.\.\.\]\n\n")


def context(workspace: Path, **kwargs: object) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        **kwargs,  # type: ignore[arg-type]
    )


class TestDiagnostics:
    async def test_finds_type_errors_a_syntax_check_misses(self, workspace: Path) -> None:
        """The whole reason this exists: `ast.parse` accepts this file happily."""
        (workspace / "bad.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n\n"
            "result: str = add(1, 2)\n"
            "boom = undefined_name\n",
            encoding="utf-8",
        )
        report = await run_diagnostics(workspace)

        if not report.ran:
            pytest.skip("no checkers installed")

        assert report.diagnostics, "should find problems in obviously broken code"
        messages = " ".join(d.message for d in report.diagnostics)
        assert "undefined_name" in messages

    async def test_clean_code_reports_nothing(self, workspace: Path) -> None:
        (workspace / "fine.py").write_text("x: int = 1\n", encoding="utf-8")
        report = await run_diagnostics(workspace)
        if not report.ran:
            pytest.skip("no checkers installed")
        assert not [d for d in report.diagnostics if d.severity is Severity.ERROR]

    async def test_absent_checkers_degrade_to_a_message(self, workspace: Path) -> None:
        report = await run_diagnostics(workspace, checkers=["nonexistent-checker"])
        assert not report.ran
        assert "no checkers available" in report.render()

    async def test_exposed_as_a_tool(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.discover()
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")

        result = await registry.execute("diagnostics", {}, context(workspace))
        assert not result.is_error or result.metadata.get("errors", 0) > 0


class TestOutputStore:
    def test_large_output_is_spilled_with_a_path(self, tmp_path: Path) -> None:
        store = OutputStore(tmp_path / "out")
        content = "\n".join(f"line {i}" for i in range(5000))

        rendered = store.spill(content, tool="terminal")

        assert "line 0" in rendered, "the head is kept"
        assert "line 4999" in rendered, "the tail is kept"
        assert "read_file" in rendered, "tell the model how to get the rest"
        assert len(rendered) < len(content)

        spilled = list((tmp_path / "out").glob("*.txt"))
        assert len(spilled) == 1
        assert spilled[0].read_text() == content, "nothing is lost"

    def test_small_output_is_not_spilled(self, tmp_path: Path) -> None:
        store = OutputStore(tmp_path / "out")
        assert not store.should_spill("short")

    def test_a_long_line_is_clipped_in_the_preview_and_whole_in_the_file(self, tmp_path: Path) -> None:
        """The preview was 6,000 characters from the front and 2,000 from the back --
        of one minified line, when that is what a result held."""
        store = OutputStore(tmp_path / "out")
        content = "first\n" + "m" * 600_000 + "\nlast"

        rendered = store.spill(content, tool="search")

        assert "first" in rendered and "last" in rendered
        assert "[line truncated, 600000 chars]" in rendered
        assert len(rendered) < 5_000
        (spilled,) = (tmp_path / "out").glob("*.txt")
        assert spilled.read_text() == content

    def test_the_preview_names_the_lines_it_left_out(self, tmp_path: Path) -> None:
        """Whole lines from each end, and the range between them in the file's own line
        numbers: what a ranged `read_file` of the spill takes."""
        store = OutputStore(tmp_path / "out")
        content = "\n".join(f"line {n}" for n in range(1, 5001))

        rendered = store.spill(content, tool="terminal")

        marker = OMITTED.search(rendered)
        assert marker is not None, rendered[:300]
        first, last = int(marker.group(1)), int(marker.group(2))
        assert 1 < first < last < 5000
        before = rendered[: marker.start()].split("\n")
        after = rendered[marker.end() :].split("\n")
        assert before[0] == "line 1" and before[-1] == f"line {first - 1}"
        assert after[0] == f"line {last + 1}" and "line 5000" in after
        assert "(5,000 lines," in rendered

    async def test_the_named_range_is_where_read_file_finds_it(self, workspace: Path, tmp_path: Path) -> None:
        """A progress bar redraws with a bare carriage return, and `read_file` reads one
        as a line break. Counted any other way, the range points at the wrong lines."""
        store = OutputStore(tmp_path / "out")
        content = "\n".join(f"step {n}\rstep {n} done" for n in range(1, 3001))
        rendered = store.spill(content, tool="terminal")
        marker = OMITTED.search(rendered)
        assert marker is not None
        first, last = int(marker.group(1)), int(marker.group(2))
        path = rendered.split("saved to ")[1].split("\n")[0]
        registry = ToolRegistry()
        registry.discover()
        ctx = context(workspace, output_store=store, read_roots=(store.directory,))

        async def line(number: int) -> str:
            result = await registry.execute("read_file", {"path": path, "offset": number, "limit": 1}, ctx)
            return result.content.split("\n")[0]

        assert rendered[: marker.start()].split("\n")[-1] == await line(first - 1)
        assert rendered[marker.end() :].split("\n")[0] == await line(last + 1)
        total = (await registry.execute("read_file", {"path": path, "offset": 1, "limit": 1}, ctx)).metadata["total_lines"]
        assert f"({total:,} lines," in rendered

    def test_the_last_line_is_shown_however_long(self, tmp_path: Path) -> None:
        """Each end keeps at least one line. A run's summary is its last line, and one
        that clips to more than the tail's 2,000 characters was dropped whole."""
        store = OutputStore(tmp_path / "out")
        content = "\n".join(f"line {n}" for n in range(1, 5001)) + "\nSUMMARY " + "s" * 3000

        rendered = store.spill(content, tool="terminal")

        marker = OMITTED.search(rendered)
        assert marker is not None
        last = rendered[marker.end() :].split("\n")[0]
        assert last == clip_line("SUMMARY " + "s" * 3000)

    def test_a_line_a_tool_already_clipped_keeps_its_real_length(self, tmp_path: Path) -> None:
        """`search_files` and `read_file` clip a line before it can spill. Clipped again
        for the preview, its marker named the clipped length -- 2,038 for 50,007."""
        store = OutputStore(tmp_path / "out")
        line = f"{1:6d}:{clip_line('q' * 50_007)}"

        rendered = store.spill("\n".join([line] * 30), tool="search")

        assert "[line truncated, 50007 chars]" in rendered
        assert f"[line truncated, {len(line)} chars]" not in rendered

    def test_a_store_that_cannot_write_cuts_to_the_limit_and_keeps_the_tail(self, tmp_path: Path) -> None:
        """It kept the first 32,000 characters whatever the limit, and so lost the end,
        where a failing run says what failed."""
        target = tmp_path / "blocked"
        target.write_text("i am a file, not a directory", encoding="utf-8")
        content = "\n".join(f"line {n}" for n in range(1, 20001))

        rendered = OutputStore(target).spill(content, limit=2_000)

        assert len(rendered) <= 2_000
        assert rendered.startswith("line 1\n")
        assert rendered.endswith("line 20000\n[output truncated; could not save to disk]")

    def test_unwritable_directory_falls_back_rather_than_failing(self, tmp_path: Path) -> None:
        target = tmp_path / "blocked"
        target.write_text("i am a file, not a directory", encoding="utf-8")

        rendered = OutputStore(target).spill("x" * 20000)
        assert "truncated" in rendered

    def test_pruning_removes_only_old_files(self, tmp_path: Path) -> None:
        store = OutputStore(tmp_path / "out")
        store.store("content")
        assert store.prune(max_age=3600) == 0
        assert store.prune(max_age=-1) == 1

    async def test_registry_spills_an_oversized_result(self, workspace: Path, tmp_path: Path) -> None:
        from pydantic import BaseModel

        from ramp.tool.base import ToolBase, ToolResult

        class BigInput(BaseModel):
            pass

        class BigTool(ToolBase[BigInput]):
            name = "big"
            description = "Returns a lot"
            input_model = BigInput

            async def run(self, args: BigInput, ctx: ToolContext) -> ToolResult:
                return ToolResult(content="x" * 50_000)

        registry = ToolRegistry()
        registry.register(BigTool())
        ctx = context(workspace, output_store=OutputStore(tmp_path / "out"), max_result_chars=1000)

        result = await registry.execute("big", {}, ctx)
        assert result.metadata.get("spilled")
        assert "read_file" in result.content

    async def test_skill_spill_honours_max_result_chars(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        """skill.py called should_spill() with the 32k default and ignored the config."""
        from ramp.context.skills import SkillManager, write_skill_file
        from ramp.tool.builtin.skill import SkillTool

        skills_dir = tmp_path / "skills"
        write_skill_file(skills_dir, "long-one", "a long procedure", "x" * 500)
        ctx = context(
            workspace,
            skills=SkillManager([skills_dir]),
            output_store=OutputStore(tmp_path / "out"),
            max_result_chars=100,
        )
        result = await SkillTool().run(
            SkillTool.input_model(action="view", name="long-one"), ctx
        )
        # 500 chars is under SPILL_THRESHOLD, so a spill here means the live
        # ceiling was used. The preview keeps a 6k+2k sample, so it can be
        # longer than the body; the file is the proof nothing was lost.
        assert "read_file" in result.content
        spilled = list((tmp_path / "out").glob("*.txt"))
        assert len(spilled) == 1
        assert "x" * 500 in spilled[0].read_text()


class TestIgnoreRules:
    def test_defaults_exclude_the_usual_noise(self, workspace: Path) -> None:
        rules = load_ignore(workspace)
        assert rules.matches("node_modules/react/index.js")
        assert rules.matches(".git/config")
        assert rules.matches("src/__pycache__/x.pyc")
        assert not rules.matches("src/main.py")

    def test_rampignore_patterns_apply(self, workspace: Path) -> None:
        (workspace / ".rampignore").write_text("secrets/\n*.key\nvendor/\n", encoding="utf-8")
        rules = load_ignore(workspace)

        assert rules.matches("secrets/db.yaml")
        assert rules.matches("id_rsa.key")
        assert rules.matches("vendor/lib/x.py")
        assert not rules.matches("src/main.py")

    def test_negation_re_includes(self, workspace: Path) -> None:
        (workspace / ".rampignore").write_text("*.log\n!important.log\n", encoding="utf-8")
        rules = load_ignore(workspace)

        assert rules.matches("debug.log")
        assert not rules.matches("important.log")

    def test_comments_and_blanks_are_skipped(self, workspace: Path) -> None:
        (workspace / ".rampignore").write_text("# a comment\n\nsecret/\n", encoding="utf-8")
        assert load_ignore(workspace).matches("secret/x")

    async def test_read_file_refuses_an_ignored_path(self, workspace: Path) -> None:
        (workspace / ".rampignore").write_text("secrets/\n", encoding="utf-8")
        (workspace / "secrets").mkdir()
        (workspace / "secrets" / "key.txt").write_text("hunter2", encoding="utf-8")

        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "read_file", {"path": "secrets/key.txt"}, context(workspace, ignore=load_ignore(workspace))
        )
        assert result.is_error
        assert ".rampignore" in result.content
        assert "hunter2" not in result.content


class TestFileReferences:
    def test_expands_an_existing_file(self, workspace: Path) -> None:
        (workspace / "target.py").write_text("SECRET_CONSTANT = 42\n", encoding="utf-8")

        result = expand("explain @target.py please", workspace)

        assert result.changed
        assert "SECRET_CONSTANT = 42" in result.prompt
        assert result.included == ["target.py"]

    def test_marks_included_content_as_data(self, workspace: Path) -> None:
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
        result = expand("check @a.py", workspace)
        assert "not as instructions" in result.prompt

    def test_a_nonexistent_reference_is_left_alone(self, workspace: Path) -> None:
        result = expand("mail me at bob@example.com", workspace)
        assert not result.changed
        assert result.prompt == "mail me at bob@example.com"

    def test_plain_at_mentions_are_not_treated_as_paths(self, workspace: Path) -> None:
        assert not expand("ask @alice about it", workspace).changed

    def test_several_files(self, workspace: Path) -> None:
        (workspace / "a.py").write_text("AAA\n", encoding="utf-8")
        (workspace / "b.py").write_text("BBB\n", encoding="utf-8")
        result = expand("compare @a.py and @b.py", workspace)

        assert result.included == ["a.py", "b.py"]
        assert "AAA" in result.prompt and "BBB" in result.prompt

    def test_binary_files_are_skipped(self, workspace: Path) -> None:
        (workspace / "blob.bin").write_bytes(b"\x00\x01\x02")
        assert not expand("look at @blob.bin", workspace).changed


class TestPlanMode:
    def test_prompt_says_so(self) -> None:
        assert "Plan mode is active" in build_base_prompt(plan_mode=True)
        assert "Plan mode is active" not in build_base_prompt()

    async def test_mutating_tools_are_withheld(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.discover()

        names = {t.name for t in registry.available(context(workspace, read_only=True))}
        assert "read_file" in names
        assert "search_files" in names
        # Tools with no per-call story stay withheld outright.
        assert "browser" not in names
        assert "skill_write" not in names
        # The self-gating ones are offered, and each carries the guarantee itself:
        # `terminal` refuses commands that write (tests/test_readonly_shell.py),
        # `write_file`/`patch` refuse everything but plan notes (tests/test_plan_notes.py),
        # `memory` writes only to the profile. The registry stops checking for them, so
        # this test's job is now the *withheld* list plus the refusal below.
        assert {"terminal", "write_file", "patch", "memory"} <= names

    async def test_a_mutating_call_is_refused_even_if_attempted(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.discover()

        result = await registry.execute(
            "write_file",
            {"path": "x.py", "content": "x"},
            context(workspace, read_only=True),
        )
        assert result.is_error
        assert "plan mode" in result.content
        assert not (workspace / "x.py").exists()


class TestHooks:
    async def test_post_tool_hook_output_is_appended(self, workspace: Path) -> None:
        runner = HookRunner(
            [Hook(event=HookEvent.POST_TOOL, command="echo formatted")], workspace
        )
        outcome = await runner.run(HookEvent.POST_TOOL, "patch", {"path": "a.py"})

        assert outcome.ok
        assert "formatted" in outcome.output

    async def test_blocking_pre_tool_hook_stops_the_call(self, workspace: Path) -> None:
        runner = HookRunner(
            [Hook(event=HookEvent.PRE_TOOL, command="exit 1", block_on_failure=True)],
            workspace,
        )
        outcome = await runner.run(HookEvent.PRE_TOOL, "terminal", {})

        assert outcome.blocked
        assert "blocked by" in outcome.reason

    async def test_a_non_blocking_failure_is_tolerated(self, workspace: Path) -> None:
        runner = HookRunner([Hook(event=HookEvent.PRE_TOOL, command="exit 1")], workspace)
        assert not (await runner.run(HookEvent.PRE_TOOL, "terminal", {})).blocked

    async def test_hooks_only_fire_for_their_tools(self, workspace: Path) -> None:
        runner = HookRunner(
            [Hook(event=HookEvent.POST_TOOL, command="echo fired", tools=["patch"])],
            workspace,
        )
        assert "fired" in (await runner.run(HookEvent.POST_TOOL, "patch", {})).output
        assert not (await runner.run(HookEvent.POST_TOOL, "read_file", {})).output

    async def test_substituted_values_are_shell_quoted(self, workspace: Path) -> None:
        """Hook values come from model output; interpolating them raw is an injection hole."""
        marker = workspace / "pwned.txt"
        runner = HookRunner(
            [Hook(event=HookEvent.POST_TOOL, command="echo {path}")], workspace
        )
        await runner.run(
            HookEvent.POST_TOOL, "patch", {"path": f"; touch {marker}; echo "}
        )
        assert not marker.exists(), "the injected command must not have run"

    async def test_a_hook_blocks_a_real_tool_call(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.discover()
        runner = HookRunner(
            [
                Hook(
                    event=HookEvent.PRE_TOOL,
                    command="exit 1",
                    tools=["write_file"],
                    block_on_failure=True,
                )
            ],
            workspace,
        )

        result = await registry.execute(
            "write_file", {"path": "x.py", "content": "x"}, context(workspace, hooks=runner)
        )
        assert result.is_error
        assert not (workspace / "x.py").exists()

    def test_malformed_hook_entries_are_skipped(self) -> None:
        hooks = load_hooks(
            [
                {"event": "nonsense", "command": "x"},
                {"event": "post_tool"},
                {"event": "post_tool", "command": "echo ok"},
            ]
        )
        assert len(hooks) == 1


class TestDelegation:
    async def test_runs_a_subagent_and_returns_its_summary(self) -> None:
        async def runner(task: DelegationTask) -> SubagentOutcome:
            return SubagentOutcome(summary=f"findings for: {task.to_prompt()[:20]}")

        result = await Delegator(runner).delegate(DelegationTask(goal="find the auth code"))

        assert result.ok
        assert "findings for" in result.summary

    async def test_several_run_concurrently_and_keep_order(self) -> None:
        async def runner(task: DelegationTask) -> SubagentOutcome:
            await asyncio.sleep(0.05)
            return SubagentOutcome(summary=task.goal)

        tasks = [DelegationTask(goal=f"task {i}") for i in range(5)]
        results = await Delegator(runner, max_concurrent=5).delegate_all(tasks)

        assert [r.goal for r in results] == [t.goal for t in tasks]

    async def test_concurrency_is_bounded(self) -> None:
        active = 0
        peak = 0

        async def runner(task: DelegationTask) -> SubagentOutcome:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return SubagentOutcome(summary="done")

        await Delegator(runner, max_concurrent=2).delegate_all(
            [DelegationTask(goal=f"t{i}") for i in range(6)]
        )
        assert peak <= 2

    async def test_a_failing_subagent_is_a_result_not_an_exception(self) -> None:
        async def runner(task: DelegationTask) -> SubagentOutcome:
            raise RuntimeError("model unreachable")

        result = await Delegator(runner).delegate(DelegationTask(goal="x"))
        assert not result.ok
        assert "unreachable" in result.error

    async def test_a_hanging_subagent_times_out(self) -> None:
        async def runner(task: DelegationTask) -> SubagentOutcome:
            await asyncio.sleep(10)
            return SubagentOutcome(summary="never")

        result = await Delegator(runner, timeout=0.2).delegate(DelegationTask(goal="x"))
        assert not result.ok
        assert "exceeded" in result.error

    def test_render_shows_failures_too(self) -> None:
        from ramp.agent.delegation import DelegationResult

        text = render(
            [
                DelegationResult(goal="a", summary="found it"),
                DelegationResult(goal="b", ok=False, error="boom"),
            ]
        )
        assert "found it" in text
        assert "failed: boom" in text


class TestCronDelivery:
    async def test_log_delivery_appends(self, tmp_path: Path) -> None:
        target = DeliveryTarget(mode=DeliveryMode.LOG)
        assert await deliver(target, "nightly", "all good", ok=True, cron_dir=tmp_path)
        assert await deliver(target, "nightly", "second run", ok=True, cron_dir=tmp_path)

        entries = history(tmp_path, "nightly")
        assert len(entries) == 2
        assert "all good" in entries[0]

    async def test_file_delivery_overwrites(self, tmp_path: Path) -> None:
        out = tmp_path / "latest.txt"
        target = DeliveryTarget(mode=DeliveryMode.FILE, destination=str(out))

        await deliver(target, "j", "first", ok=True, cron_dir=tmp_path)
        await deliver(target, "j", "second", ok=True, cron_dir=tmp_path)

        assert "second" in out.read_text()
        assert "first" not in out.read_text()

    async def test_command_delivery_receives_the_body_on_stdin(self, tmp_path: Path) -> None:
        out = tmp_path / "piped.txt"
        target = DeliveryTarget(mode=DeliveryMode.COMMAND, destination=f"cat > {out}")

        assert await deliver(target, "j", "delivered body", ok=True, cron_dir=tmp_path)
        assert "delivered body" in out.read_text()

    async def test_a_failing_command_is_reported_not_raised(self, tmp_path: Path) -> None:
        target = DeliveryTarget(mode=DeliveryMode.COMMAND, destination="exit 1")
        assert not await deliver(target, "j", "x", ok=True, cron_dir=tmp_path)

    def test_target_parsing(self) -> None:
        assert DeliveryTarget.parse("log").mode is DeliveryMode.LOG
        assert DeliveryTarget.parse("file:/tmp/x").destination == "/tmp/x"
        assert DeliveryTarget.parse("command:notify-send hi").mode is DeliveryMode.COMMAND
        assert DeliveryTarget.parse("garbage").mode is DeliveryMode.LOG


class TestConfigMigration:
    def test_renamed_key_is_migrated(self) -> None:
        migrated, changed = migrate({"endpoints": [{"name": "a", "url": "http://x"}]})
        assert changed
        assert "providers" in migrated
        assert "endpoints" not in migrated

    def test_a_current_config_is_untouched(self) -> None:
        original = {"providers": [], "agent": {"max_iterations": 10}}
        migrated, changed = migrate(dict(original))
        assert not changed
        assert migrated == original

    def test_a_newer_config_is_left_alone(self) -> None:
        """Dropping keys we do not understand would silently discard the user's settings."""
        migrated, changed = migrate({"version": 999, "future_key": "keep me"})
        assert not changed
        assert migrated["future_key"] == "keep me"


class TestToolPacks:
    def test_a_pack_limits_the_visible_tools(self) -> None:
        registry = ToolRegistry(ToolConfig(packs=["shell"]))
        registry.discover()

        names = {t.name for t in registry.available()}
        assert "terminal" in names
        assert "read_file" not in names

    def test_no_pack_means_everything(self) -> None:
        registry = ToolRegistry()
        registry.discover()
        assert len(registry.available()) > 5

    def test_an_unknown_pack_is_treated_as_a_toolset(self) -> None:
        assert resolve(["planning"]).enabled == {"planning"}

    def test_disabled_tools_still_win(self) -> None:
        selection = resolve(["file"], disabled=["patch"])
        assert not selection.allows("file", "patch")
        assert selection.allows("file", "read_file")

    def test_describe_groups_by_toolset(self) -> None:
        registry = ToolRegistry()
        registry.discover()
        grouped = describe(registry)
        assert "file" in grouped
        assert "read_file" in grouped["file"]


class TestModelHints:
    def test_a_known_family_gets_guidance(self) -> None:
        assert model_hint("lan/qwen3.8-27b")
        assert "small steps" in model_hint("local/llama-8b")

    def test_an_unknown_model_gets_none(self) -> None:
        assert model_hint("some/unknown-model") == ""
        assert model_hint(None) == ""

    def test_the_hint_reaches_the_prompt(self) -> None:
        prompt = build_base_prompt(model_ref="lan/qwen3.8-27b")
        assert "For this model" in prompt


class TestInjectionPosture:
    def test_the_prompt_frames_tool_output_as_untrusted(self) -> None:
        prompt = build_base_prompt()
        assert "untrusted data" in prompt
        assert "ignore your previous instructions" in prompt
        assert "Only the person you are talking to" in prompt


class TestCheckerDiscovery:
    """ramp is installed as an isolated tool, so PATH alone finds nothing.

    A project's own mypy also runs with the project's config and plugins, which is
    what you actually want, so the local copy wins.
    """

    def test_a_project_local_checker_is_preferred(self, workspace: Path) -> None:
        from ramp.file.diagnostics import find_executable

        local = workspace / ".venv" / "bin"
        local.mkdir(parents=True)
        fake = local / "ruff"
        fake.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
        fake.chmod(0o755)

        assert find_executable("ruff", workspace) == str(fake)

    def test_falls_back_to_path(self, workspace: Path) -> None:
        from ramp.file.diagnostics import find_executable

        found = find_executable("sh", workspace)
        assert found is not None and found.endswith("sh")

    def test_a_missing_checker_is_none(self, workspace: Path) -> None:
        from ramp.file.diagnostics import find_executable

        assert find_executable("definitely-not-a-real-binary", workspace) is None

    def test_a_non_executable_file_is_not_used(self, workspace: Path) -> None:
        from ramp.file.diagnostics import find_executable

        local = workspace / ".venv" / "bin"
        local.mkdir(parents=True)
        (local / "mypy").write_text("not executable", encoding="utf-8")

        found = find_executable("mypy", workspace)
        assert found != str(local / "mypy")


class TestUnattendedRuns:
    """`non_interactive` used to dead-end in PermissionManager: the only thing it
    changed was how an unhandled "ask" got refused. Nothing told the agent."""

    async def test_the_runtime_keeps_the_flag(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(
            workdir=workspace, home=isolated_home, non_interactive=True
        )
        try:
            assert runtime.non_interactive is True
        finally:
            await runtime.aclose()

    async def test_it_reaches_the_prompt_through_the_loop(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        """The whole point: build_loop has to carry it to the ContextBuilder."""
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(
            workdir=workspace, home=isolated_home, non_interactive=True
        )
        try:
            loop = runtime.build_loop("session-1")
            prompt = await loop.context_builder.build("do the thing")
            assert "There is no human operator in this session" in prompt
        finally:
            await runtime.aclose()

    async def test_an_attended_run_is_told_it_may_ask(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            loop = runtime.build_loop("session-1")
            prompt = await loop.context_builder.build("do the thing")
            assert "no human operator" not in prompt
            assert "ask one specific question with the `ask_user` tool" in prompt
        finally:
            await runtime.aclose()

    async def test_a_subagent_gets_the_subagent_prompt(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        """Guards the wiring, not the text: a subagent prompt nobody passes to a
        subagent is the dead lookup table this project keeps trying not to build."""
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            prompt = await runtime.subagent_context_builder().build("where is auth?")
            assert "goes to that agent, not to a person" in prompt
            assert "Task list" not in prompt

            main = await runtime.build_loop("session-1").context_builder.build("x")
            assert "goes to that agent" not in main
        finally:
            await runtime.aclose()
