"""Generating a project instruction file.

ramp has read `AGENTS.md` and its four siblings since the beginning and never written
one. `/init` closes that, and the shape is borrowed rather than invented: the prompt goes
in as an ordinary user turn, so the agent investigates with the tools it already has and
the system prompt is never touched.

The part ramp keeps for itself is the *writing*. The model drafts and prints; `/init
write` pulls the fenced block out and saves it. That makes "review it first" a real gate
rather than a sentence in a prompt, and it means a malformed reply produces nothing
rather than a half-written file in someone's repository.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.context import init_prompt
from ramp.context.project import PROJECT_FILES
from ramp.session.message import Message, Role
from ramp.tui.app import RampApp
from ramp.tui.commands import COMMANDS, dispatch
from ramp.tui.widgets import Notice


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def notices(app: RampApp) -> str:
    return "\n".join(n.notice_text for n in app.query(Notice))


class TestWhereItWrites:
    def test_an_empty_repository_gets_agents_md(self, workspace: Path) -> None:
        """AGENTS.md rather than RAMP.md: a repo should not need one instruction file
        per tool, which is the same argument project.py makes for reading all five."""
        path, existing = init_prompt.target(workspace)

        assert path.name == "AGENTS.md"
        assert existing is None

    @pytest.mark.parametrize("name", PROJECT_FILES)
    def test_an_existing_file_is_the_one_updated(self, workspace: Path, name: str) -> None:
        """Writing a second file that disagrees with the first is worse than writing
        none, because ramp then feeds the model both."""
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# existing\n")

        chosen, existing = init_prompt.target(workspace)

        assert chosen == path
        assert existing == name

    def test_the_first_of_the_five_wins(self, workspace: Path) -> None:
        (workspace / "CLAUDE.md").write_text("# claude\n")
        (workspace / "AGENTS.md").write_text("# agents\n")

        _, existing = init_prompt.target(workspace)

        assert existing == "AGENTS.md", "PROJECT_FILES order decides"

    def test_it_tracks_project_py_rather_than_restating_it(self) -> None:
        """If someone adds a sixth conventions file, /init must follow."""
        assert init_prompt.DEFAULT_FILE in PROJECT_FILES


class TestThePrompt:
    def test_it_asks_for_exact_commands(self, workspace: Path) -> None:
        prompt = init_prompt.build(workspace)

        assert "never" in prompt.lower()
        assert "under 100 lines" in prompt.lower()

    def test_it_bans_the_usual_filler(self, workspace: Path) -> None:
        """The quality bar names banned phrases by example, which is the difference
        between a useful file and one full of "follow best practices"."""
        prompt = init_prompt.build(workspace)

        assert "follow best practices" in prompt
        assert "true of any repository" in prompt

    def test_it_says_not_to_write_the_file(self, workspace: Path) -> None:
        """ramp does the writing, so the draft must come back as text."""
        prompt = init_prompt.build(workspace)

        assert "Do not write it to disk" in prompt
        assert "```markdown" in prompt

    def test_an_existing_file_is_inlined(self, workspace: Path) -> None:
        """The thing opencode gets wrong: its prompt says "improve it in place" and
        never reads the file, so the model has to notice and go looking -- and when it
        does not, it regenerates from scratch and discards what was there."""
        (workspace / "AGENTS.md").write_text("# House rules\nUse tabs, we are monsters.\n")

        prompt = init_prompt.build(workspace)

        assert "Use tabs, we are monsters." in prompt
        assert "surgical" in prompt
        assert "EXISTING_AGENTS_MD" in prompt

    def test_nothing_is_inlined_when_creating(self, workspace: Path) -> None:
        prompt = init_prompt.build(workspace)

        assert "EXISTING" not in prompt
        assert "already exists" not in prompt

    def test_a_huge_existing_file_is_truncated(self, workspace: Path) -> None:
        (workspace / "AGENTS.md").write_text("x" * 40_000)

        prompt = init_prompt.build(workspace)

        assert len(prompt) < 20_000
        assert "truncated" in prompt

    def test_user_notes_override(self, workspace: Path) -> None:
        prompt = init_prompt.build(workspace, "focus on the deployment story")

        assert "focus on the deployment story" in prompt
        assert "override" in prompt


class TestPullingTheDraftBack:
    def test_a_fenced_block_comes_out(self) -> None:
        reply = "Here it is:\n\n```markdown\n# AGENTS.md\n\nRun `pytest`.\n```\n"

        assert init_prompt.extract(reply) == "# AGENTS.md\n\nRun `pytest`.\n"

    def test_the_last_block_wins(self) -> None:
        """A reply that shows a command before the file would otherwise hand back the
        command."""
        reply = "First:\n```bash\nuv run pytest\n```\nAnd the file:\n```markdown\n# Title\n```\n"

        assert init_prompt.extract(reply) == "# Title\n"

    def test_prose_with_no_block_yields_nothing(self) -> None:
        """Better to write nothing than to write someone's chatter into their repo."""
        assert init_prompt.extract("I could not work out how to build this.") == ""

    def test_an_unclosed_fence_yields_nothing(self) -> None:
        assert init_prompt.extract("```markdown\n# Half a file") == ""

    def test_the_result_ends_with_a_newline(self) -> None:
        assert init_prompt.extract("```\n# Title\n```").endswith("\n")


class TestTheCommand:
    def test_it_is_registered(self) -> None:
        command = COMMANDS.find("init")

        assert command is not None
        assert "write" in command.usage

    async def test_write_with_no_draft_writes_nothing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            await dispatch(app, "init", "write")
            await pilot.pause()

            assert "nothing drafted" in notices(app)
            assert not (runtime.workdir / "AGENTS.md").exists()

    async def test_write_saves_the_drafted_block(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await runtime.store.add_message(
                app.session_id,
                Message(
                    role=Role.ASSISTANT,
                    content="Drafted:\n\n```markdown\n# AGENTS.md\n\nRun `pytest -q`.\n```\n",
                ),
            )

            await dispatch(app, "init", "write")
            await pilot.pause()

            written = (runtime.workdir / "AGENTS.md").read_text()
            assert written == "# AGENTS.md\n\nRun `pytest -q`.\n"
            assert "wrote" in notices(app)

    async def test_writing_makes_the_file_count_from_the_next_turn(
        self, runtime: Runtime
    ) -> None:
        """The prompt is frozen for cache stability, so a file that appears mid-session
        is invisible until something rebuilds it. This is the boundary invalidate() was
        written for, and it had no call site until now."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await app.loop.context_builder.build()
            assert app.loop.context_builder._frozen is not None

            await runtime.store.add_message(
                app.session_id,
                Message(role=Role.ASSISTANT, content="```markdown\n# A\n```"),
            )
            await dispatch(app, "init", "write")
            await pilot.pause()

            assert app.loop.context_builder._frozen is None

    async def test_it_refuses_mid_turn(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._busy = True

            await dispatch(app, "init", "")
            await pilot.pause()

            assert "still working" in notices(app)

    async def test_it_says_whether_it_is_creating_or_updating(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "init", "")
            await pilot.pause()
            assert "creating AGENTS.md" in notices(app)

            (runtime.workdir / "CLAUDE.md").write_text("# existing\n")
            await dispatch(app, "init", "")
            await pilot.pause()
            assert "updating CLAUDE.md" in notices(app)
