"""Making investigation delegate instead of reading everything into the parent.

Measured before this: `delegate` fired 9 times in 2,039 archived tool calls -- 0.4% --
while `read_file` results were 62% of the wire context the model re-reads on every
iteration. The tool was offered in every configuration including plan mode, so its
absence was a choice, and the prompt is what made that choice: one bullet out of sixteen,
half of it about complying when the user explicitly asks.

It also had to compete with a bullet added the day before, which told the model that
reading things itself was cheap.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from ramp.config.schema import DEFAULT_PLAN_NOTES
from ramp.context.builder import ContextBuilder
from ramp.context.memory import MemoryStore
from ramp.context.prompt import (
    DELEGATION_SECTION,
    SUBAGENT_PROMPT,
    build_base_prompt,
    plan_mode_section,
)
from ramp.tool.builtin.delegate import DelegateTool


def _prompt(**kw: object) -> str:
    return build_base_prompt(
        include_planning=True, non_interactive=False, model_ref="lan/x", **kw  # type: ignore[arg-type]
    )


class TestTheModelIsToldWhyItMatters:
    def test_delegation_has_its_own_section(self) -> None:
        """One bullet among sixteen was not enough to beat 'read the files you edit'."""
        assert DELEGATION_SECTION in _prompt()

    def test_the_section_leads_with_the_cost(self) -> None:
        assert "stays in your context" in DELEGATION_SECTION

    def test_plan_mode_says_it_too(self) -> None:
        """Investigating is the entire job in plan mode, and it never mentioned it."""
        assert "delegate" in plan_mode_section(DEFAULT_PLAN_NOTES).lower()

    def test_batching_and_delegating_no_longer_contradict(self) -> None:
        """The batching bullet made self-investigation look free, in the one place
        `delegate` competes. It now draws the line instead."""
        prompt = _prompt()

        assert "Batch what you must have in front of you" in prompt
        assert "delegate` what you only need the answer to" in prompt


class TestTheToolDescription:
    def test_it_leads_with_the_economics(self) -> None:
        description = DelegateTool.description

        assert "never enter your context" in description
        assert description.index("Answer a question") == 0, "the point comes first"

    def test_write_is_no_longer_most_of_the_text(self) -> None:
        """Two of its three field descriptions used to be about `write` mechanics."""
        description = DelegateTool.description
        head = description[: description.index("write=true")]

        assert len(head) > len(description) / 2


class TestItIsActuallyOffered:
    """Never tested before, and the whole diagnosis turned on it: the tool is available
    in every default configuration, so the 0.4% was a choice and not a filter."""

    @staticmethod
    def _context(read_only: bool = False):  # type: ignore[no-untyped-def]
        from ramp.agent.delegation import Delegator, SubagentOutcome
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext

        async def runner(task):  # type: ignore[no-untyped-def]
            return SubagentOutcome(summary="ok")

        # A wired Delegator, because that is what every main session has: since the
        # `requires_handler` gate, a context without one models a *subagent*, where
        # the tool is hidden by design (tests in test_delegation.py::TestDepthOne).
        return ToolContext(
            session_id="s1",
            workdir=Path("/tmp"),
            permission=PermissionManager(PermissionConfig(mode="auto")),
            delegator=Delegator(runner),
            read_only=read_only,
        )

    def test_delegate_is_in_a_default_session(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = self._context()

        assert "delegate" in {t["function"]["name"] for t in registry.schemas(context)}

    def test_plan_mode_keeps_it(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = self._context(read_only=True)

        assert "delegate" in {t["function"]["name"] for t in registry.schemas(context)}


class TestASubagentIsCheapEnoughToBeWorthIt:
    async def _sizes(self) -> dict[str, int]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mem").mkdir()
            (root / "mem" / "global.md").write_text("prefer uv\n" * 40, encoding="utf-8")
            memory = MemoryStore(directory=root / "mem")
            out = {}
            for label, kw in (
                ("parent", {}),
                ("reader", {"subagent": True}),
                ("writer", {"subagent": True, "subagent_write": True}),
            ):
                builder = ContextBuilder(workdir=root, memory=memory, **kw)  # type: ignore[arg-type]
                out[label] = len(await builder.build())
            return out

    async def test_a_reader_does_not_pay_for_what_it_cannot_use(self) -> None:
        """It re-paid the whole memory store and a 4KB skill index on every errand,
        neither of which it can act on -- it answers one question and stops."""
        sizes = await self._sizes()

        assert sizes["reader"] < sizes["writer"]
        assert sizes["reader"] < sizes["parent"]

    async def test_a_writer_keeps_the_house_rules(self) -> None:
        """It is doing real work in a real tree and needs them as much as the parent."""
        sizes = await self._sizes()

        assert sizes["writer"] > sizes["reader"]


class TestTheSubagentPromptIsHonest:
    def test_it_no_longer_claims_tools_it_actually_has(self) -> None:
        """It said 'you cannot run commands... those tools are not available to you'
        while `terminal` sat in its schema, refusing only at call time. Since the
        `requires_handler` gate, `delegate` really is absent from its schema, and the
        prompt says that rather than 'those are refused'."""
        assert "you have no `delegate` tool" in SUBAGENT_PROMPT
        assert "those are refused" not in SUBAGENT_PROMPT
        assert "run commands, or delegate" not in SUBAGENT_PROMPT

    def test_its_reading_is_free_in_context_but_not_in_time(self) -> None:
        """The economic point is still that its reading never enters the parent's
        context. But "the cost of your reading stops with you" licensed a nine-request
        hexdump of a two-line file while the parent waited: delegate_survey went from 43
        requests to 18 when the prompt said stop once the question is answered."""
        assert "costs it no context" in SUBAGENT_PROMPT
        assert "Stop as soon as you can answer" in SUBAGENT_PROMPT
        assert "stops with you" not in SUBAGENT_PROMPT


class TestTheContractNamesEveryKindOfWork:
    """The user's split: main talks, plans and makes judgment edits; subagents read,
    research, write documents, and grind bulk edits."""

    def test_reading_is_scoped_to_what_will_be_edited(self) -> None:
        assert "read yourself only what you are about to edit" in DELEGATION_SECTION

    def test_documents_are_named_as_delegatable(self) -> None:
        assert "reports, docs" in DELEGATION_SECTION

    def test_bulk_edits_are_named_with_the_partition_rule(self) -> None:
        assert "Bulk mechanical edits" in DELEGATION_SECTION
        assert "no two subagents touch the same file" in DELEGATION_SECTION

    def test_symbol_renames_are_sent_to_code_intel_instead(self) -> None:
        assert "code_intel" in DELEGATION_SECTION


class TestTheSurveyAdvisory:
    """Soft, per-iteration, invariant 16: advises, never vetoes, never stored."""

    def test_silent_below_the_limit(self) -> None:
        from ramp.agent import notes

        assert notes.render(undelegated_reads=notes.SURVEY_LIMIT - 1) == ""

    def test_speaks_at_the_limit_and_repeats_while_high(self) -> None:
        from ramp.agent import notes

        first = notes.render(undelegated_reads=notes.SURVEY_LIMIT)
        again = notes.render(undelegated_reads=notes.SURVEY_LIMIT + 3)
        assert "without delegating" in first
        assert "delegate" in first
        assert "without delegating" in again, "recomputed each request, not one-shot"

    async def test_a_long_survey_earns_the_advisory_in_the_request(
        self, harness  # type: ignore[no-untyped-def]
    ) -> None:
        """Behavioural: twelve real reads through the real loop, and the next request
        the provider sees carries the advisory."""
        import json as jsonlib

        from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.py").write_text(f"x = {index}\n")
        bodies = [
            tool_turn((f"c{index}", "read_file", {"path": f"f{index}.py"})) for index in range(12)
        ]
        bodies.append(text_turn("done"))
        provider = ScriptedProvider(*bodies)
        loop = build(provider)

        await run_turn(store, loop, "survey the repo", session_id="survey-1")

        final = jsonlib.dumps(provider.requests[-1])
        assert "without delegating" in final
        assert "delegate" in final

    async def test_a_landed_edit_keeps_it_quiet(
        self, harness  # type: ignore[no-untyped-def]
    ) -> None:
        """Reads that precede an edit are the legitimate kind: the same reads with a
        write landing among them never draw the advisory."""
        import json as jsonlib

        from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

        store, build, workspace = harness
        for index in range(12):
            (workspace / f"g{index}.py").write_text(f"x = {index}\n")
        bodies = [tool_turn((f"c{index}", "read_file", {"path": f"g{index}.py"})) for index in range(6)]
        bodies.append(tool_turn(("cw", "write_file", {"path": "out.py", "content": "y = 1\n"})))
        bodies.extend(
            tool_turn((f"c{index}", "read_file", {"path": f"g{index}.py"})) for index in range(6, 12)
        )
        bodies.append(text_turn("done"))
        provider = ScriptedProvider(*bodies)
        loop = build(provider)

        await run_turn(store, loop, "edit the repo", session_id="survey-2")

        assert all(
            "without delegating" not in jsonlib.dumps(request)
            for request in provider.requests
        )
