"""Text extraction from documents ``read_file`` cannot otherwise open.

A ``.docx`` or ``.xlsx`` in the workspace used to be a dead end: ``read_file`` found a
null byte, said "appears to be a binary file", and there was nowhere to go from there.
These extractors turn the four common office formats into plain text so the file can at
least be read.

Adapted from the ``CONTEXT_EXTRACTORS`` half of waive.online's ``agent/doc_convert.py``
(the other half renders HTML for a browser canvas, which has no meaning in a terminal).

Two deliberate limits:

- **The parsers are optional imports.** ramp pins its dependencies exactly and stays
  lean; three document libraries to read a file type most projects do not contain is a
  bad trade. Missing one produces an error naming the install command, which is still
  strictly better than "binary file".
- **Notebooks are not handled here**, even though the conversion is free. ``.ipynb`` is
  JSON, so ``read_file`` already reads it and ``patch`` can already edit it. Converting
  it to prose would make a notebook readable and no longer editable, which is a worse
  trade than the noisy JSON. The rule this module follows is: extract only what could
  not be read at all.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from pathlib import Path

# Bounded so one enormous spreadsheet cannot produce an unbounded string. read_file
# paginates within whatever comes back, so these only cap the extreme case.
MAX_ROWS = 1000
MAX_COLS = 50
MAX_SLIDES = 200


class MissingDependency(Exception):
    """A parser for this format is not installed."""

    def __init__(self, package: str, extension: str) -> None:
        super().__init__(package)
        self.package = package
        self.extension = extension

    def __str__(self) -> str:
        return (
            f"reading .{self.extension} needs the {self.package} package: "
            f"`uv pip install {self.package}` (or pip install {self.package})"
        )


def _docx_to_text(raw: bytes) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise MissingDependency("python-docx", "docx") from exc

    document = Document(io.BytesIO(raw))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def _xlsx_to_text(raw: bytes) -> str:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise MissingDependency("openpyxl", "xlsx") from exc

    workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    parts: list[str] = []
    try:
        for sheet in workbook.worksheets:
            parts.append(f"### Sheet: {sheet.title}")
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= MAX_ROWS:
                    parts.append(f"[… more rows truncated at {MAX_ROWS}]")
                    break
                parts.append(
                    ", ".join("" if c is None else str(c) for c in row[:MAX_COLS])
                )
    finally:
        workbook.close()
    return "\n".join(parts)


def _pptx_to_text(raw: bytes) -> str:
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise MissingDependency("python-pptx", "pptx") from exc

    presentation = Presentation(io.BytesIO(raw))
    parts: list[str] = []
    for number, slide in enumerate(presentation.slides, start=1):
        if number > MAX_SLIDES:
            parts.append(f"[… more slides truncated at {MAX_SLIDES}]")
            break
        title_shape = slide.shapes.title
        title = (title_shape.text or "").strip() if title_shape is not None else ""
        parts.append(f"### Slide {number}" + (f": {title}" if title else ""))
        for shape in slide.shapes:
            if shape is title_shape or not getattr(shape, "has_text_frame", False):
                continue
            text = shape.text_frame.text.strip()
            if text:
                parts.append(text)
    return "\n".join(parts)


def _rtf_to_text(raw: bytes) -> str:
    try:
        from striprtf.striprtf import rtf_to_text
    except ImportError as exc:
        raise MissingDependency("striprtf", "rtf") from exc

    return str(rtf_to_text(raw.decode("utf-8", errors="replace")))


EXTRACTORS: dict[str, Callable[[bytes], str]] = {
    "docx": _docx_to_text,
    "xlsx": _xlsx_to_text,
    "pptx": _pptx_to_text,
    "rtf": _rtf_to_text,
}


def is_document(path: Path) -> bool:
    """Whether this is a format we can turn into text."""
    return path.suffix.lstrip(".").lower() in EXTRACTORS


def extract(path: Path, raw: bytes) -> str:
    """Plain text from a document, or raise MissingDependency.

    The caller is responsible for not recording the result as a file the model has
    "seen" for editing purposes: ``patch`` has no binary guard of its own, so treating
    a converted .docx as read would let an edit write text over the archive.
    """
    extension = path.suffix.lstrip(".").lower()
    return EXTRACTORS[extension](raw)
