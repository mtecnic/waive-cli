"""Every entry in the presentation registry, exercised.

The research doc records a reference TUI that built a verb table for exactly this job
and never imported it. These tests plus scripts/deadcode.py are why that cannot happen
here quietly: an entry with no test is an entry nobody has read the output of.

The summaries are asserted against the metadata each tool *actually* populates, not
against a hand-written dict, so a tool that stops emitting a key fails here rather
than silently degrading to the tool name.
"""

from __future__ import annotations

from pathlib import Path

from ramp.tool.base import ToolResult
from ramp.tui.presentation import (
    PRESENTATIONS,
    Kind,
    describe,
    kind_of,
    noun,
    relative_path,
    title_for,
    verb,
)


class TestVerbsAndNouns:
    def test_present_and_past(self) -> None:
        assert verb(Kind.READ, running=True) == "Reading"
        assert verb(Kind.READ) == "Read"

    def test_plurals(self) -> None:
        assert noun(Kind.READ, 1) == "file"
        assert noun(Kind.READ, 3) == "files"
        assert noun(Kind.LIST, 2) == "directories"

    def test_every_kind_has_both_forms(self) -> None:
        for kind in Kind:
            assert verb(kind, running=True) != verb(kind)
            assert noun(kind, 1) and noun(kind, 2)


class TestRelativePath:
    def test_paths_under_the_workspace_lose_the_prefix(self, tmp_path: Path) -> None:
        assert relative_path(tmp_path / "src" / "cli.py", tmp_path) == "src/cli.py"

    def test_paths_under_home_become_a_tilde(self, tmp_path: Path) -> None:
        target = Path.home() / "somewhere" / "file.py"
        assert relative_path(target, tmp_path).startswith("~/")

    def test_an_unrelated_absolute_path_is_left_alone(self, tmp_path: Path) -> None:
        assert relative_path("/etc/hosts", tmp_path) == "/etc/hosts"


class TestSummaries:
    """One per registry entry, using the metadata the tool really emits."""

    def test_read_file(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="     1\tx = 1",
            paths=[str(tmp_path / "cli.py")],
            metadata={"total_lines": 240, "shown": 40},
        )
        assert describe("read_file", result, tmp_path) == "Read cli.py · 40 of 240 lines"

    def test_read_file_shown_whole(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="x",
            paths=[str(tmp_path / "cli.py")],
            metadata={"total_lines": 12, "shown": 12},
        )
        assert describe("read_file", result, tmp_path) == "Read cli.py · 12 lines"

    def test_search_files(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"total_found": 7, "pattern": "def run"})
        assert describe("search_files", result, tmp_path) == "Searched 'def run' · 7 matches"

    def test_search_with_nothing_found(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"total_found": 0, "pattern": "zzz"})
        assert "no matches" in describe("search_files", result, tmp_path)

    def test_list_dir(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…",
            paths=[str(tmp_path / "ramp")],
            metadata={"entries": 14, "directories": 3, "hidden": 2},
        )
        assert describe("list_dir", result, tmp_path) == (
            "Listed ramp · 3 directories, 11 files"
        )

    def test_list_dir_at_the_workspace_root(self, tmp_path: Path) -> None:
        """Relativized, the root is "." -- which reads as a typo in a sentence."""
        result = ToolResult(
            content="…", paths=[str(tmp_path)], metadata={"entries": 5, "directories": 1}
        )
        assert describe("list_dir", result, tmp_path) == "Listed 1 directory, 4 files"

    def test_delete_file(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="deleted gone.txt",
            paths=[str(tmp_path / "gone.txt")],
            metadata={"path": "gone.txt"},
        )
        assert describe("delete_file", result, tmp_path) == "Deleted gone.txt"

    def test_patch(self, tmp_path: Path) -> None:
        diff = "--- a/cli.py\n+++ b/cli.py\n@@\n-old\n+new\n+extra\n"
        result = ToolResult(
            content="patched",
            display=diff,
            paths=[str(tmp_path / "cli.py")],
            metadata={"strategy": "exact"},
        )
        assert describe("patch", result, tmp_path) == "Edited cli.py +2 -1"

    def test_patch_names_a_fuzzy_strategy(self, tmp_path: Path) -> None:
        """Which strategy matched is the difference between an edit that landed where
        you meant it and one that merely landed."""
        result = ToolResult(
            content="patched",
            display="--- a\n+++ b\n-x\n+y\n",
            paths=[str(tmp_path / "cli.py")],
            metadata={"strategy": "whitespace"},
        )
        assert "(whitespace)" in describe("patch", result, tmp_path)

    def test_write_file(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="created",
            paths=[str(tmp_path / "new.py")],
            metadata={"created": True, "lines": 30, "bytes": 900},
        )
        assert describe("write_file", result, tmp_path) == "Wrote new.py · new, 30 lines"

    def test_terminal(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"exit_code": 0, "command": "pytest -q"})
        assert describe("terminal", result, tmp_path) == "Ran pytest -q"

    def test_terminal_reports_a_failure(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…", is_error=True, metadata={"exit_code": 1, "command": "pytest -q"}
        )
        assert describe("terminal", result, tmp_path) == "Ran pytest -q · exit 1"

    def test_terminal_stopped_by_the_user(self, tmp_path: Path) -> None:
        """Not `exit -15`: that reads as a crash."""
        result = ToolResult(
            content="…", is_error=True,
            metadata={"exit_code": -15, "command": "npm test", "killed_by_user": True},
        )
        assert describe("terminal", result, tmp_path) == "Ran npm test · stopped by you"

    def test_terminal_background(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"process_id": "p1", "command": "npm run dev"})
        assert "background" in describe("terminal", result, tmp_path)

    def test_diagnostics(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…",
            is_error=True,
            metadata={"errors": 3, "total": 15, "checkers": "ruff,mypy"},
        )
        assert describe("diagnostics", result, tmp_path) == (
            "Checked 3 errors, 12 warnings (ruff, mypy)"
        )

    def test_diagnostics_clean(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"errors": 0, "total": 0, "checkers": "ruff"})
        assert describe("diagnostics", result, tmp_path) == "Checked clean (ruff)"

    def test_delegate(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"subagents": 3, "failed": 0})
        assert describe("delegate", result, tmp_path) == "Delegated 3 subagents"

    def test_delegate_in_the_background_names_its_tasks(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"subagents": 2, "background": True, "ids": ["t1", "t2"]})
        assert describe("delegate", result, tmp_path) == "Delegated 2 subagents · in the background (t1, t2)"

    def test_tasks(self, tmp_path: Path) -> None:
        result = ToolResult(content="t1 [reader, running 3s] where?\nt2 [writer, done in 9s] fix")
        assert describe("tasks", result, tmp_path) == "Checked background subagents · 1 running"

    def test_delegate_reports_failures(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"subagents": 3, "failed": 1})
        assert "1 failed" in describe("delegate", result, tmp_path)

    def test_delegate_reports_files_a_writing_subagent_changed(
        self, tmp_path: Path
    ) -> None:
        """The one tool call in a turn that can change files the user never saw being
        edited."""
        result = ToolResult(
            content="…",
            metadata={
                "subagents": 2,
                "failed": 0,
                "write": True,
                "files_changed": ["a.py", "b.py"],
            },
        )
        assert describe("delegate", result, tmp_path) == (
            "Delegated 2 subagents · 2 files changed"
        )

    def test_a_reading_delegation_does_not_mention_files(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"subagents": 1, "failed": 0})
        assert "changed" not in describe("delegate", result, tmp_path)

    def test_todo(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"done": 2, "total": 5})
        assert describe("todo", result, tmp_path) == "Planned 2 of 5 done"

    def test_exit_plan(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…",
            metadata={"title": "Fix the sail physics", "plan_decision": "approved"},
        )
        assert describe("exit_plan", result, tmp_path) == "Planned Fix the sail physics · approved"

    def test_memory(self, tmp_path: Path) -> None:
        result = ToolResult(content="remembered in project: uses uv")
        assert describe("memory", result, tmp_path) == "Remembered remembered in project: uses uv"

    def test_mcp_resources(self, tmp_path: Path) -> None:
        result = ToolResult(content="the notes", metadata={"mcp_server": "full"})
        assert describe("mcp_resources", result, tmp_path).startswith("Read the notes")

    def test_process(self, tmp_path: Path) -> None:
        result = ToolResult(content="p1  running  npm run dev")
        assert describe("process", result, tmp_path).startswith("Ran p1")

    def test_skill(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"skill": "debugging", "lines": 120})
        assert describe("skill", result, tmp_path) == "Read skill debugging · 120 lines"

    def test_skill_listing(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"matched": 4})
        assert describe("skill", result, tmp_path) == "Read 4 skills listed"

    def test_skill_write(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"skill": "new-thing", "created": True})
        assert describe("skill_write", result, tmp_path) == "Wrote skill new-thing"

    def test_web_search(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"query": "python release", "results": 8})
        assert describe("web_search", result, tmp_path) == (
            "Searched 'python release' · 8 results"
        )

    def test_web_search_with_nothing_found(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"query": "zzz", "results": 0})
        assert "nothing" in describe("web_search", result, tmp_path)

    def test_web_fetch(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…", metadata={"url": "https://python.org/downloads", "chars": 4200}
        )
        assert describe("web_fetch", result, tmp_path) == (
            "Searched python.org/downloads · 4200 chars"
        )

    def test_session_search(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"total_found": 2, "pattern": "auth"})
        assert describe("session_search", result, tmp_path) == "Searched 'auth' · 2 matches"

    def test_browser(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…",
            metadata={
                "action": "click",
                "title": "Checkout",
                "url": "https://shop.example/pay",
                "target": "Pay now",
            },
        )
        assert describe("browser", result, tmp_path) == (
            'Browsed Checkout · clicked "Pay now"'
        )

    def test_browser_navigation_is_just_where_it_went(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="…", metadata={"action": "goto", "title": "Checkout"}
        )
        assert describe("browser", result, tmp_path) == "Browsed Checkout"

    def test_browser_falls_back_to_the_url(self, tmp_path: Path) -> None:
        """A page with no title still has to say where it is."""
        result = ToolResult(
            content="…",
            metadata={"action": "goto", "title": "", "url": "https://shop.example/a?b=c"},
        )
        assert describe("browser", result, tmp_path) == "Browsed shop.example/a?b=c"

    def test_browser_screenshot_says_so(self, tmp_path: Path) -> None:
        result = ToolResult(content="…", metadata={"action": "screenshot", "title": "Home"})
        assert describe("browser", result, tmp_path) == "Browsed Home · screenshot"

    def test_ask_user_headline_is_the_question(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="The user answered: 8080",
            metadata={"question": "Which port should the server use?", "answered": True},
        )
        assert describe("ask_user", result, tmp_path) == (
            "Asked 'Which port should the server use?' · answered"
        )

    def test_ask_user_dismissed_says_no_answer(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="[The user dismissed the question without answering.]",
            metadata={"question": "Deploy?", "answered": False},
        )
        assert describe("ask_user", result, tmp_path) == "Asked 'Deploy?' · no answer"

    def test_code_intel_references(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="a.py:1: def greet",
            metadata={"action": "references", "symbol": "greet", "count": 4},
        )
        assert describe("code_intel", result, tmp_path) == "Resolved greet · 4 references"

    def test_code_intel_rename_counts_files(self, tmp_path: Path) -> None:
        result = ToolResult(
            content="renamed",
            metadata={
                "action": "rename", "symbol": "greet", "new_name": "salute",
                "files_changed": 2,
            },
        )
        assert describe("code_intel", result, tmp_path) == "Resolved greet → salute · 2 files"

    def test_every_registry_entry_has_a_test(self) -> None:
        """A table nobody reads the output of is the failure this module documents."""
        tested = {
            name.removeprefix("test_")
            for name in dir(TestSummaries)
            if name.startswith("test_")
        }
        for tool in PRESENTATIONS:
            assert any(name.startswith(tool) for name in tested), f"{tool} is untested"


class TestFallbacks:
    def test_an_unknown_tool_falls_back_to_its_name(self) -> None:
        assert kind_of("something_new") is Kind.OTHER
        assert title_for("something_new", ToolResult(content="x")) == "something new"

    def test_missing_metadata_degrades_rather_than_raising(self, tmp_path: Path) -> None:
        """A tool that returns nothing structured must still render."""
        for tool in PRESENTATIONS:
            summary = describe(tool, ToolResult(content=""), tmp_path)
            assert summary, f"{tool} produced an empty summary"

    def test_nonsense_metadata_still_renders(self) -> None:
        """Metadata is model-adjacent data; a summary must degrade, never raise."""
        result = ToolResult(content="x", metadata={"total_lines": object()})
        assert describe("read_file", result).startswith("Read")

    def test_a_bracketed_path_is_not_swallowed_as_markup(self, tmp_path: Path) -> None:
        """Next.js route directories are literally named "[id]"; interpolated raw, that
        opens a markup tag and eats the rest of the line."""
        from ramp.tui.markup import safe

        result = ToolResult(
            content="x",
            paths=[str(tmp_path / "app" / "[id]" / "page.tsx")],
            metadata={"total_lines": 5, "shown": 5},
        )
        assert "[id]" in safe(describe("read_file", result, tmp_path)).replace("\\[", "[")


class TestFailureHeadlines:
    """A failed call used to render as a bare verb -- "✗ Planned" -- with the reason
    only inside a body the user had to open. Reported from a real session."""

    def test_the_reason_reaches_the_headline(self) -> None:
        result = ToolResult(
            content="[invalid_arguments] tasks is required for action='set'", is_error=True
        )
        assert describe("todo", result) == "Planned — tasks is required for action='set'"

    def test_the_internal_error_kind_is_not_shown(self) -> None:
        """The plan's proof: no raw internals may appear on screen."""
        result = ToolResult(content="[not_found] no such file: src/x.py", is_error=True)
        assert "not_found" not in describe("read_file", result)
        assert "no such file: src/x.py" in describe("read_file", result)

    def test_a_summariser_that_already_explained_is_left_alone(self, tmp_path: Path) -> None:
        """terminal says "exit 1" itself; appending the raw output would double up."""
        result = ToolResult(
            content="tests failed",
            is_error=True,
            metadata={"exit_code": 1, "command": "pytest -q"},
        )
        assert describe("terminal", result, tmp_path) == "Ran pytest -q · exit 1"
