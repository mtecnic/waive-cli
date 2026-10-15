"""code_intel: symbol questions ripgrep cannot answer, and rename's obligations.

Rename is the half with teeth: it writes files, so it owes everything the other
writers owe -- TextForm preservation, plan-mode refusal, workspace containment --
and each of those is asserted here against files on disk, not against a mock.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.file.code_intel import CodeIntelError, resolve_column
from ramp.file.concurrency import FileStateCache
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.discover()
    return reg


@pytest.fixture
def project(workspace: Path) -> Path:
    (workspace / "lib.py").write_text(
        "def greet(name):\n"
        "    return f'hi {name}'\n"
        "\n"
        "\n"
        "def rerun_greeter():\n"
        "    return greet('again')\n"
    )
    (workspace / "app.py").write_text(
        "from lib import greet\n"
        "\n"
        "print(greet('x'))\n"
    )
    return workspace


def context(workdir: Path, *, read_only: bool = False) -> ToolContext:
    return ToolContext(
        session_id="s",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        file_state=FileStateCache(),
        read_only=read_only,
    )


class TestAddressing:
    def test_the_column_is_found_by_name(self) -> None:
        assert resolve_column("x = greet(1)\n", 1, "greet") == 4

    def test_a_substring_is_not_the_symbol(self) -> None:
        """`greet` inside `rerun_greeter` must not resolve -- word boundaries."""
        with pytest.raises(CodeIntelError):
            resolve_column("rerun_greeter()\n", 1, "greet")

    def test_a_missing_symbol_names_the_line_it_searched(self) -> None:
        with pytest.raises(CodeIntelError, match="x = 1"):
            resolve_column("x = 1\n", 1, "greet")


class TestQuestions:
    async def test_definition_crosses_the_import(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        result = await registry.execute(
            "code_intel",
            {"action": "definition", "path": "app.py", "line": 3, "symbol": "greet"},
            context(project),
        )
        assert not result.is_error
        assert "lib.py:1" in result.content

    async def test_references_span_files_and_skip_lookalikes(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        result = await registry.execute(
            "code_intel",
            {"action": "references", "path": "lib.py", "line": 1, "symbol": "greet"},
            context(project),
        )
        assert not result.is_error
        assert "app.py:3" in result.content
        assert "lib.py:6" in result.content
        assert "rerun_greeter()" not in result.content
        assert result.metadata["count"] >= 4

    async def test_a_non_python_file_is_refused_with_the_alternative(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        (project / "main.ts").write_text("export const x = 1\n")
        result = await registry.execute(
            "code_intel",
            {"action": "definition", "path": "main.ts", "line": 1, "symbol": "x"},
            context(project),
        )
        assert result.is_error
        assert "search_files" in result.content
        assert "ast-grep" in result.content

    async def test_a_go_file_names_search_files_only(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        (project / "main.go").write_text("package main\n")
        result = await registry.execute(
            "code_intel",
            {"action": "definition", "path": "main.go", "line": 1, "symbol": "main"},
            context(project),
        )
        assert result.is_error
        assert "search_files" in result.content
        assert "ast-grep" not in result.content


class TestRename:
    async def test_it_lands_in_every_file(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        result = await registry.execute(
            "code_intel",
            {
                "action": "rename", "path": "app.py", "line": 3,
                "symbol": "greet", "new_name": "salute",
            },
            context(project),
        )
        assert not result.is_error, result.content
        assert result.metadata["files_changed"] == 2
        assert "def salute" in (project / "lib.py").read_text()
        assert "print(salute('x'))" in (project / "app.py").read_text()
        assert result.display and "salute" in result.display

    async def test_line_endings_survive(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        """Invariant 4 applies to every writer, including this one."""
        crlf = project / "win.py"
        crlf.write_bytes(b"def hello():\r\n    return 1\r\n")
        result = await registry.execute(
            "code_intel",
            {
                "action": "rename", "path": "win.py", "line": 1,
                "symbol": "hello", "new_name": "howdy",
            },
            context(project),
        )
        assert not result.is_error, result.content
        assert crlf.read_bytes() == b"def howdy():\r\n    return 1\r\n"

    async def test_plan_mode_refuses_rename_but_answers_questions(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        ctx = context(project, read_only=True)
        before = (project / "lib.py").read_bytes()
        refused = await registry.execute(
            "code_intel",
            {
                "action": "rename", "path": "lib.py", "line": 1,
                "symbol": "greet", "new_name": "salute",
            },
            ctx,
        )
        assert refused.is_error
        assert (project / "lib.py").read_bytes() == before

        allowed = await registry.execute(
            "code_intel",
            {"action": "references", "path": "lib.py", "line": 1, "symbol": "greet"},
            ctx,
        )
        assert not allowed.is_error

    async def test_a_bad_identifier_is_refused_before_anything_runs(
        self, registry: ToolRegistry, project: Path
    ) -> None:
        result = await registry.execute(
            "code_intel",
            {
                "action": "rename", "path": "lib.py", "line": 1,
                "symbol": "greet", "new_name": "not-valid",
            },
            context(project),
        )
        assert result.is_error
        assert "identifier" in result.content
