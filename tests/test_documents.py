"""Reading documents that read_file could not open before.

The behaviour under test is narrow on purpose: office formats become readable text, and
nothing else changes. In particular a converted file must not become *editable* --
`patch` gates on having seen a file and has no binary check of its own, so recording a
converted .docx as read would let an edit write plain text over the archive.
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

from ramp.error.types import ToolError
from ramp.file import documents
from ramp.tool.base import ToolContext
from ramp.tool.builtin.read_file import ReadFileInput, ReadFileTool


def context(workdir: Path) -> ToolContext:
    from ramp.config.schema import PermissionConfig
    from ramp.file.concurrency import FileStateCache
    from ramp.permission.manager import PermissionManager

    return ToolContext(
        session_id="s",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig()),
        file_state=FileStateCache(),
    )


async def read(path: Path, workdir: Path) -> str:
    result = await ReadFileTool().run(ReadFileInput(path=str(path)), context(workdir))
    return result.content


class TestWhatCountsAsADocument:
    @pytest.mark.parametrize("name", ["a.docx", "b.xlsx", "c.pptx", "d.rtf", "E.DOCX"])
    def test_office_formats_are_recognised(self, name: str) -> None:
        assert documents.is_document(Path(name))

    @pytest.mark.parametrize("name", ["a.py", "b.md", "c.json", "d.ipynb", "e.png"])
    def test_everything_else_is_left_alone(self, name: str) -> None:
        assert not documents.is_document(Path(name))

    def test_notebooks_are_deliberately_excluded(self) -> None:
        """.ipynb is JSON: read_file already reads it and patch can already edit it.
        Converting it to prose would trade editable for readable, which is worse."""
        assert not documents.is_document(Path("analysis.ipynb"))


class TestMissingParsers:
    def test_the_error_names_the_install_command(self) -> None:
        exc = documents.MissingDependency("python-docx", "docx")
        assert "python-docx" in str(exc)
        assert "install" in str(exc)

    async def test_read_file_surfaces_it_instead_of_binary_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole point of the change: an actionable message, not a dead end."""

        def unavailable(raw: bytes) -> str:
            raise documents.MissingDependency("python-docx", "docx")

        monkeypatch.setitem(documents.EXTRACTORS, "docx", unavailable)
        path = tmp_path / "report.docx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        with pytest.raises(ToolError) as caught:
            await read(path, tmp_path)
        assert "python-docx" in str(caught.value)
        assert "binary file" not in str(caught.value)


class TestReadingAConvertedDocument:
    def _install(self, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
        monkeypatch.setitem(documents.EXTRACTORS, "docx", lambda raw: text)

    async def test_the_text_comes_back_with_line_numbers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install(monkeypatch, "First paragraph\nSecond paragraph")
        path = tmp_path / "report.docx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        content = await read(path, tmp_path)
        assert "First paragraph" in content
        assert "Second paragraph" in content
        assert "     1\t" in content

    async def test_it_says_the_file_cannot_be_edited(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install(monkeypatch, "body")
        path = tmp_path / "report.docx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        content = await read(path, tmp_path)
        assert "cannot be edited" in content

    async def test_a_broken_document_reports_why(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(raw: bytes) -> str:
            raise ValueError("not a zip archive")

        monkeypatch.setitem(documents.EXTRACTORS, "docx", boom)
        path = tmp_path / "truncated.docx"
        path.write_bytes(b"PK\x03\x04\x00nope")

        with pytest.raises(ToolError) as caught:
            await read(path, tmp_path)
        assert "not a zip archive" in str(caught.value)

    async def test_pagination_still_works_over_extracted_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._install(monkeypatch, "\n".join(f"line {i}" for i in range(1, 101)))
        path = tmp_path / "long.docx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        result = await ReadFileTool().run(
            ReadFileInput(path=str(path), offset=50, limit=5), context(tmp_path)
        )
        assert "line 50" in result.content
        assert "line 55" not in result.content
        assert result.metadata["total_lines"] == 100


class TestConvertedFilesCannotBeEdited:
    async def test_reading_one_does_not_unlock_patch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """patch checks `has_seen` and nothing else. If a converted document counted as
        seen, an edit would write text straight over the archive."""
        monkeypatch.setitem(documents.EXTRACTORS, "docx", lambda raw: "extracted text")
        path = tmp_path / "report.docx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        ctx = context(tmp_path)
        await ReadFileTool().run(ReadFileInput(path=str(path)), ctx)

        assert not ctx.file_state.has_seen(path), "a converted document is not editable"

    async def test_reading_an_ordinary_file_still_unlocks_patch(
        self, tmp_path: Path
    ) -> None:
        """The guard above must not have switched editing off for everything else."""
        path = tmp_path / "module.py"
        path.write_text("x = 1\n", encoding="utf-8")

        ctx = context(tmp_path)
        await ReadFileTool().run(ReadFileInput(path=str(path)), ctx)

        assert ctx.file_state.has_seen(path)


class TestUnchangedBehaviour:
    async def test_a_real_binary_still_refuses(self, tmp_path: Path) -> None:
        """Opaque binary refuses. An IMAGE no longer does -- it returns a viewable
        result with the path vouched in `ToolResult.images` (tests/test_images.py) --
        so the pin here uses bytes that are binary without being a picture."""
        path = tmp_path / "blob.bin"
        path.write_bytes(b"\x7fELF\x00\x00\x00\x00garbage")

        with pytest.raises(ToolError) as caught:
            await read(path, tmp_path)
        assert "binary file" in str(caught.value)

    async def test_a_text_file_is_untouched(self, tmp_path: Path) -> None:
        path = tmp_path / "notes.md"
        path.write_text("# Title\nbody\n", encoding="utf-8")

        content = await read(path, tmp_path)
        assert "# Title" in content
        assert "extracted from" not in content

    async def test_a_notebook_still_reads_as_json(self, tmp_path: Path) -> None:
        path = tmp_path / "analysis.ipynb"
        path.write_text('{"cells": [], "metadata": {}}\n', encoding="utf-8")

        content = await read(path, tmp_path)
        assert '"cells"' in content, "notebooks stay raw so they stay editable"


class TestRealParsers:
    """Exercise the actual libraries when they happen to be installed."""

    def test_xlsx_extraction(self, tmp_path: Path) -> None:
        openpyxl = pytest.importorskip("openpyxl")

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Numbers"
        sheet.append(["name", "count"])
        sheet.append(["widgets", 7])
        path = tmp_path / "book.xlsx"
        workbook.save(path)

        text = documents.extract(path, path.read_bytes())
        assert "### Sheet: Numbers" in text
        assert "widgets, 7" in text

    def test_docx_extraction(self, tmp_path: Path) -> None:
        docx = pytest.importorskip("docx")

        document = docx.Document()
        document.add_paragraph("Hello from a Word file")
        path = tmp_path / "letter.docx"
        document.save(path)

        text = documents.extract(path, path.read_bytes())
        assert "Hello from a Word file" in text

    def test_a_zip_that_is_not_a_document_fails_cleanly(self, tmp_path: Path) -> None:
        pytest.importorskip("docx")
        path = tmp_path / "fake.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("not/a/document.txt", "nope")

        with pytest.raises(Exception):  # noqa: B017 - the library's own error type
            documents.extract(path, path.read_bytes())


#: A complete one-page PDF saying "Hello Ramp PDF". Handwritten, because the point is
#: to exercise pdftotext, not a PDF-producing library the project does not have.
MINIMAL_PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj
4 0 obj<</Length 60>>stream
BT /F1 18 Tf 72 720 Td (Hello Ramp PDF) Tj ET
endstream
endobj
5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj
trailer<</Root 1 0 R>>
"""


class TestPdf:
    def test_pdf_is_a_document(self) -> None:
        assert documents.is_document(Path("paper.pdf"))

    @pytest.mark.skipif(
        shutil.which("pdftotext") is None, reason="pdftotext not installed"
    )
    async def test_text_comes_back_readable(self, tmp_path: Path) -> None:
        path = tmp_path / "doc.pdf"
        path.write_bytes(MINIMAL_PDF)
        content = await read(path, tmp_path)
        assert "Hello Ramp PDF" in content
        assert "cannot be edited" in content

    def test_pages_become_headers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pdftotext separates pages with form feeds; readers get headers instead."""

        class Done:
            returncode = 0
            stdout = b"first page\x0csecond page\x0c"
            stderr = b""

        monkeypatch.setattr(documents.subprocess, "run", lambda *a, **k: Done())
        text = documents._pdf_to_text(b"%PDF-fake")
        assert "### Page 1" in text
        assert "### Page 2" in text
        assert "second page" in text

    def test_a_missing_converter_names_the_package(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def gone(*args: object, **kwargs: object) -> None:
            raise FileNotFoundError("pdftotext")

        monkeypatch.setattr(documents.subprocess, "run", gone)
        with pytest.raises(documents.MissingDependency) as excinfo:
            documents._pdf_to_text(b"%PDF-fake")
        assert "poppler" in str(excinfo.value)


class TestEmptyDocuments:
    async def test_a_document_with_no_text_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A slide deck of images parses fine and yields nothing. Rendering a banner
        over one blank numbered line reads like a bug in the reader."""
        monkeypatch.setitem(documents.EXTRACTORS, "pptx", lambda raw: "   \n  ")
        path = tmp_path / "pictures.pptx"
        path.write_bytes(b"PK\x03\x04\x00binary")

        content = await read(path, tmp_path)
        assert "no extractable text" in content
        assert "\t" not in content, "no empty numbered line"
