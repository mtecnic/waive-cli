"""The notebook view: cells instead of megabytes of base64.

The contract has three parts: an oversized unranged read renders cells with blobs
elided; a small or ranged read stays raw JSON (that is what keeps notebooks editable);
and the view never unlocks `patch`, because its lines are not file lines.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

from ramp.config.schema import PermissionConfig
from ramp.file.concurrency import FileStateCache
from ramp.file.notebook import render_notebook
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.builtin.read_file import ReadFileInput, ReadFileTool


def context(workdir: Path) -> ToolContext:
    return ToolContext(
        session_id="s",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig()),
        file_state=FileStateCache(),
    )


def big_notebook() -> str:
    """One markdown cell, one code cell whose plot output dwarfs everything else."""
    blob = base64.b64encode(b"\x89PNG" * 30_000).decode()
    return json.dumps(
        {
            "cells": [
                {"cell_type": "markdown", "source": ["# Analysis\n"]},
                {
                    "cell_type": "code",
                    "execution_count": 3,
                    "source": ["plot(data)\n"],
                    "outputs": [
                        {
                            "output_type": "stream",
                            "name": "stdout",
                            "text": ["epoch 1\n"] * 40,
                        },
                        {
                            "output_type": "display_data",
                            "data": {"image/png": blob},
                        },
                    ],
                },
            ]
        }
    )


class TestTheRenderer:
    def test_cells_render_with_sources_and_trimmed_outputs(self) -> None:
        view = render_notebook(big_notebook())
        assert view is not None
        assert "── cell 1 [markdown] ──" in view
        assert "# Analysis" in view
        assert "── cell 2 [code] · execution 3 ──" in view
        assert "plot(data)" in view
        assert "more output line(s)" in view

    def test_the_blob_becomes_one_line_naming_its_size(self) -> None:
        view = render_notebook(big_notebook())
        assert view is not None
        assert "image/png" in view
        assert "not shown" in view
        assert "iVBOR" not in view, "base64 leaked into the view"

    def test_not_json_is_not_a_notebook(self) -> None:
        assert render_notebook("just some text") is None
        assert render_notebook('{"no_cells": true}') is None

    def test_a_traceback_is_stripped_of_ansi_and_trimmed(self) -> None:
        nb = json.dumps(
            {
                "cells": [
                    {
                        "cell_type": "code",
                        "source": ["boom()\n"],
                        "outputs": [
                            {
                                "output_type": "error",
                                "ename": "ValueError",
                                "evalue": "bad",
                                "traceback": ["\x1b[31mred frame\x1b[0m"] + ["frame"] * 30,
                            }
                        ],
                    }
                ]
            }
        )
        view = render_notebook(nb)
        assert view is not None
        assert "ValueError: bad" in view
        assert "\x1b[" not in view
        assert "more traceback line(s)" in view


class TestThroughReadFile:
    async def test_an_oversized_notebook_becomes_the_view(self, tmp_path: Path) -> None:
        path = tmp_path / "analysis.ipynb"
        path.write_text(big_notebook())
        ctx = context(tmp_path)
        result = await ReadFileTool().run(ReadFileInput(path="analysis.ipynb"), ctx)
        assert result.metadata.get("notebook") is True
        assert "── cell 2" in result.content
        assert "read the raw JSON" in result.content

    async def test_the_view_does_not_unlock_patch(self, tmp_path: Path) -> None:
        """Its lines are not file lines; an edit anchored on them can never match.
        Forcing a raw ranged read first is the safe path, so file state stays cold."""
        path = tmp_path / "analysis.ipynb"
        path.write_text(big_notebook())
        ctx = context(tmp_path)
        await ReadFileTool().run(ReadFileInput(path="analysis.ipynb"), ctx)
        assert not ctx.file_state.has_seen(path)

    async def test_a_ranged_read_is_honoured_verbatim(self, tmp_path: Path) -> None:
        path = tmp_path / "analysis.ipynb"
        path.write_text(big_notebook())
        ctx = context(tmp_path)
        result = await ReadFileTool().run(
            ReadFileInput(path="analysis.ipynb", offset=1, limit=1), ctx
        )
        assert result.metadata.get("notebook") is None
        assert '"cells"' in result.content

    async def test_a_small_notebook_stays_raw_json(self, tmp_path: Path) -> None:
        path = tmp_path / "tiny.ipynb"
        path.write_text(json.dumps({"cells": [{"cell_type": "code", "source": ["x=1\n"]}]}))
        ctx = context(tmp_path)
        result = await ReadFileTool().run(ReadFileInput(path="tiny.ipynb"), ctx)
        assert result.metadata.get("notebook") is None
        assert '"cells"' in result.content
