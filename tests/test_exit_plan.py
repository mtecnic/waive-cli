"""exit_plan: offered only where a plan can be approved, and the turn ends with it."""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.agent.plan import PlanDecision, PlanRequest
from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


async def _approve(request: PlanRequest) -> PlanDecision:
    return PlanDecision(approved=True, preset="dev")


async def _tweak(request: PlanRequest) -> PlanDecision:
    return PlanDecision(approved=False, reason="tighten step 2")


class _Recorder:
    """Approves, and keeps the request it was handed, so a test can read the title."""

    def __init__(self) -> None:
        self.last_request: PlanRequest | None = None

    async def __call__(self, request: PlanRequest) -> PlanDecision:
        self.last_request = request
        return PlanDecision(approved=True, preset="dev")


def context(workspace: Path, *, read_only: bool, handler: object) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="plan"), non_interactive=True),
        read_only=read_only,
        plan_handler=handler,
    )


class TestAvailability:
    def test_offered_in_plan_mode_with_a_handler(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        names = {t.name for t in registry.available(context(workspace, read_only=True, handler=_approve))}
        assert "exit_plan" in names

    def test_hidden_outside_plan_mode(self, registry: ToolRegistry, workspace: Path) -> None:
        names = {t.name for t in registry.available(context(workspace, read_only=False, handler=_approve))}
        assert "exit_plan" not in names

    def test_hidden_without_a_handler(self, registry: ToolRegistry, workspace: Path) -> None:
        """Read-only subagents get plan_handler=None -- they investigate, they do not
        propose mode changes to a user they cannot see."""
        names = {t.name for t in registry.available(context(workspace, read_only=True, handler=None))}
        assert "exit_plan" not in names

    async def test_execute_refuses_after_approval_flipped_the_mode(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "exit_plan",
            {"title": "Second thoughts", "plan": "- [ ] do it all over again"},
            context(workspace, read_only=False, handler=_approve),
        )
        assert result.is_error
        assert "already approved" in result.content


class TestTheHandoff:
    async def test_approval_ends_the_turn_with_the_decision(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "exit_plan",
            {"title": "Fix the sails", "plan": "- [ ] mend the canvas\n- [ ] hoist it"},
            context(workspace, read_only=True, handler=_approve),
        )
        assert not result.is_error, result.content
        assert result.metadata["plan_decision"] == "approved"
        assert "Fix the sails" in result.metadata["turn_final"]
        assert "2 task(s)" in result.metadata["turn_final"]

    async def test_tweak_keeps_plan_mode_and_says_so(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "exit_plan",
            {"title": "Fix the sails", "plan": "- [ ] a step long enough to count"},
            context(workspace, read_only=True, handler=_tweak),
        )
        assert result.metadata["plan_decision"] == "tweak"
        assert "revise" in result.content

    async def test_the_plan_is_prewritten_through_the_note_wall(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        await registry.execute(
            "exit_plan",
            {"title": "Fix the sails", "plan": "- [ ] a step long enough to matter"},
            context(workspace, read_only=True, handler=_tweak),
        )
        assert (workspace / "PLAN.md").exists()

    async def test_narrowed_plan_notes_skip_the_prewrite(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        """If the user excluded PLAN.md from plan_notes, planning may not write it --
        approval (which lands via `land()`, not here) is the consent that does."""

        class Cfg:
            permission = PermissionConfig(mode="plan", plan_notes=["only-this.md"])

        ctx = context(workspace, read_only=True, handler=_tweak)
        ctx.config = Cfg()
        await registry.execute(
            "exit_plan",
            {"title": "Fix the sails", "plan": "- [ ] a step long enough to matter"},
            ctx,
        )
        assert not (workspace / "PLAN.md").exists()

    async def test_a_draft_too_short_is_refused_by_validation(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "exit_plan",
            {"title": "x", "plan": "short"},
            context(workspace, read_only=True, handler=_approve),
        )
        assert result.is_error


class TestTheTitleIsInThePlan:
    """A required field the body already carries is a wall the model cannot see.

    Live, 2026-09-11, the first session ever to reach `exit_plan` on this machine: the
    model wrote a finished 3,900-character plan opening `# MuxTer -- tmux session
    browser TUI`, left `title` out of the call, and was answered `invalid arguments for
    exit_plan: title: Field required`. It re-sent the identical call twelve times until
    the iteration limit ended the run, and the plan was discarded every time. The
    heading IS the title; asking for it twice only created a way to fail.
    """

    async def test_a_plan_with_no_title_uses_its_own_heading(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        handler = _Recorder()
        result = await registry.execute(
            "exit_plan",
            {"plan": "# MuxTer -- tmux session browser\n\n- [ ] read the sessions"},
            context(workspace, read_only=True, handler=handler),
        )
        assert not result.is_error
        assert handler.last_request is not None
        assert handler.last_request.title == "MuxTer -- tmux session browser"

    async def test_an_explicit_title_still_wins(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        handler = _Recorder()
        await registry.execute(
            "exit_plan",
            {"title": "Chosen", "plan": "# Heading\n\n- [ ] a step long enough to matter"},
            context(workspace, read_only=True, handler=handler),
        )
        assert handler.last_request is not None
        assert handler.last_request.title == "Chosen"

    async def test_a_plan_with_no_heading_at_all_still_lands(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        """Never a second way to fail: a plan is a plan whatever it opens with."""
        handler = _Recorder()
        result = await registry.execute(
            "exit_plan",
            {"plan": "- [ ] mend the canvas\n- [ ] hoist it"},
            context(workspace, read_only=True, handler=handler),
        )
        assert not result.is_error
        assert handler.last_request is not None
        assert handler.last_request.title


class TestHeadlessHandler:
    """The flag is the approval — and the ANSWER is not the LANDING.

    The live bug this pins: the headless handler approved, printed "executing", and
    executed nothing — `land()` was never called, so read_only stayed on and the
    execution turn had nothing to do. The handler answers; the caller lands.
    """

    async def test_the_handler_records_what_it_approved(self) -> None:
        from io import StringIO

        from rich.console import Console

        from ramp.cli.headless import make_plan_handler

        out = StringIO()
        handler = make_plan_handler(
            Console(file=out), approve=True, preset="auto", quiet=False
        )
        assert handler.fired is False
        decision = await handler(PlanRequest(title="T", body="- [ ] step"))
        assert decision.approved and decision.preset == "auto"
        assert handler.fired is True
        assert handler.last_request.title == "T"
        assert handler.preset == "auto"
        assert "plan approved" in out.getvalue()

    async def test_without_execute_it_declines_and_says_recorded(self) -> None:
        from io import StringIO

        from rich.console import Console

        from ramp.cli.headless import make_plan_handler

        handler = make_plan_handler(
            Console(file=StringIO()), approve=False, preset="dev", quiet=True
        )
        decision = await handler(PlanRequest(title="T", body="- [ ] step"))
        assert not decision.approved
        assert "recorded" in decision.reason
