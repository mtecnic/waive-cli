"""Source files too big to show whole are rendered as their shape, not head-and-tail.

The promise under test everywhere here: **a line number the skeleton prints is a real
file line number.** The middle of the file — the part head-and-tail throws away, which
for source is the code — stays locatable and editable through the numbers shown.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.file.skeleton import MAX_LINE_CHARS, clip_line, number_line, render_skeleton
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


def big_module(functions: int = 60, body_lines: int = 40) -> str:
    parts = ["import os", "", ""]
    for i in range(functions):
        name = "target_function" if i == functions // 2 else f"function_{i}"
        parts.append(f"def {name}(a, b):")
        parts.append(f'    """Docstring for {name}."""')
        parts.extend(f"    x{j} = a + {j}" for j in range(body_lines - 3))
        parts.append("    return b")
        parts.append("")
    return "\n".join(parts)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def context(workspace: Path, **kwargs: object) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


class TestClipLine:
    """One rule for a line of a file reaching the model, wherever it reaches it."""

    def test_a_long_line_is_cut_and_says_how_long_it_was(self) -> None:
        clipped = clip_line("z" * 5000)
        assert clipped[:MAX_LINE_CHARS] == "z" * 2000
        assert clipped[MAX_LINE_CHARS:] == "… [line truncated, 5000 chars]"

    def test_a_line_at_the_limit_is_unchanged(self) -> None:
        assert clip_line("z" * 2000) == "z" * 2000

    def test_number_line_goes_through_it(self) -> None:
        assert number_line(7, "z" * 5000) == f"{7:6d}\t{clip_line('z' * 5000)}"


class TestRenderSkeleton:
    def test_none_on_a_syntax_error(self) -> None:
        assert render_skeleton("def broken(:\n") is None

    def test_a_one_line_def_prints_whole(self) -> None:
        text = "def f(): return 1\n"
        rendered = render_skeleton(text)
        assert rendered is not None
        assert "def f(): return 1" in rendered
        assert "..." not in rendered

    def test_a_short_body_gets_no_marker(self) -> None:
        text = "def f(a):\n    x = a\n    return x\n"
        rendered = render_skeleton(text)
        assert rendered is not None
        assert "..." not in rendered
        assert "return x" in rendered

    def test_a_decorated_def_starts_at_the_decorator(self) -> None:
        text = "@property\ndef f(self):\n" + "\n".join(f"    x{i} = {i}" for i in range(10)) + "\n    return 1\n"
        rendered = render_skeleton(text)
        assert rendered is not None
        first = rendered.split("\n")[0]
        assert "@property" in first
        assert first.startswith(f"{1:6d}\t")

    def test_elision_markers_carry_real_ranges(self) -> None:
        rendered = render_skeleton(big_module(functions=3))
        assert rendered is not None
        marker = next(line for line in rendered.split("\n") if "..." in line)
        # "... (N lines: a-b) ..." — the range must be internally consistent.
        inside = marker.split("(")[1].split(")")[0]  # "N lines: a-b"
        count = int(inside.split(" ")[0])
        a, b = (int(x) for x in inside.split(": ")[1].split("-"))
        assert b - a + 1 == count

    def test_a_class_keeps_fields_and_skeletonises_methods(self) -> None:
        text = (
            "class Thing:\n"
            "    field: int = 1\n"
            "    def method(self):\n"
            + "\n".join(f"        y{i} = {i}" for i in range(12))
            + "\n        return 0\n"
        )
        rendered = render_skeleton(text)
        assert rendered is not None
        assert "field: int = 1" in rendered
        assert "def method(self):" in rendered
        assert "..." in rendered

    def test_every_number_matches_the_file(self) -> None:
        """The whole promise: any printed number indexes the original text."""
        text = big_module(functions=10)
        lines = text.split("\n")
        rendered = render_skeleton(text)
        assert rendered is not None
        for row in rendered.split("\n"):
            if "\t" not in row:
                continue
            number, shown = row.split("\t", 1)
            assert lines[int(number) - 1] == shown


class TestReadFileUsesTheSkeleton:
    async def test_the_middle_function_is_locatable_by_its_printed_number(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        text = big_module()
        (workspace / "big.py").write_text(text)
        ctx = context(workspace, max_result_chars=20_000)

        result = await registry.execute("read_file", {"path": "big.py"}, ctx)
        assert not result.is_error
        assert result.metadata["skeleton"] is True

        row = next(
            line for line in result.content.split("\n") if "def target_function" in line
        )
        number = int(row.split("\t")[0])

        reread = await registry.execute(
            "read_file", {"path": "big.py", "offset": number, "limit": 3}, ctx
        )
        first = reread.content.split("\n")[0]
        assert "def target_function" in first
        assert first.startswith(f"{number:6d}\t")

    async def test_the_header_says_numbers_are_authoritative(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "big.py").write_text(big_module())
        result = await registry.execute(
            "read_file", {"path": "big.py"}, context(workspace, max_result_chars=20_000)
        )
        assert "authoritative" in result.content
        assert "read_file(path='big.py'" in result.content

    async def test_an_explicit_range_is_honoured_verbatim(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "big.py").write_text(big_module())
        result = await registry.execute(
            "read_file",
            {"path": "big.py", "offset": 100, "limit": 5},
            context(workspace, max_result_chars=20_000),
        )
        assert "skeleton" not in result.metadata
        assert result.metadata["shown"] == 5

    async def test_a_big_non_python_file_keeps_pagination(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "big.log").write_text("line\n" * 5000)
        result = await registry.execute(
            "read_file", {"path": "big.log"}, context(workspace, max_result_chars=20_000)
        )
        assert "skeleton" not in result.metadata
        assert "Continue with offset=" in result.content

    async def test_a_broken_big_py_falls_back_silently(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "broken.py").write_text("def broken(:\n" + "x = 1\n" * 4000)
        result = await registry.execute(
            "read_file", {"path": "broken.py"}, context(workspace, max_result_chars=20_000)
        )
        assert not result.is_error
        assert "skeleton" not in result.metadata

    async def test_a_small_py_reads_normally(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "small.py").write_text("def f():\n    return 1\n")
        result = await registry.execute(
            "read_file", {"path": "small.py"}, context(workspace)
        )
        assert "skeleton" not in result.metadata

    async def test_the_skeleton_read_still_arms_stale_detection(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        """The shown lines are real file lines, so an edit against them must be able
        to detect a stale base exactly as a plain read would."""

        class Recorder:
            def __init__(self) -> None:
                self.recorded: list[Path] = []

            def record(self, path: Path, raw: bytes) -> None:
                self.recorded.append(path)

        recorder = Recorder()
        (workspace / "big.py").write_text(big_module())
        ctx = context(workspace, max_result_chars=20_000, file_state=recorder)
        await registry.execute("read_file", {"path": "big.py"}, ctx)
        assert recorder.recorded == [workspace / "big.py"]
