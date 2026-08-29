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

    def test_delegate_is_in_a_default_session(self) -> None:
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s1",
            workdir=Path("/tmp"),
            permission=PermissionManager(PermissionConfig(mode="auto")),
        )

        assert "delegate" in {t["function"]["name"] for t in registry.schemas(context)}

    def test_plan_mode_keeps_it(self) -> None:
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s1",
            workdir=Path("/tmp"),
            permission=PermissionManager(PermissionConfig(mode="auto")),
            read_only=True,
        )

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
        while `terminal` sat in its schema, refusing only at call time."""
        assert "cannot edit files or delegate further" in SUBAGENT_PROMPT
        assert "run commands, or delegate" not in SUBAGENT_PROMPT

    def test_it_encourages_reading_widely(self) -> None:
        """The whole economic point: its reading is free to the parent."""
        assert "stops with you" in SUBAGENT_PROMPT
