"""Filesystem helpers: path resolution, text encoding, atomic writes.

Encoding detail matters more than it looks. The model always emits ``\\n`` and never a
BOM, so any file that had CRLF line endings or a UTF-8 BOM will be silently rewritten
in a different encoding unless the original form is captured before the edit and
restored after. ``TextForm`` is that captured form.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_UTF8_BOM = b"\xef\xbb\xbf"


class PathEscapeError(Exception):
    """A path resolved outside the workspace root."""


def resolve_in_workspace(
    path: str | Path,
    workdir: str | Path,
    *,
    allow_outside: bool,
    extra_roots: Sequence[Path] = (),
) -> Path:
    """Resolve ``path`` relative to ``workdir``, optionally refusing to escape it.

    Symlinks are resolved before the containment check, so a symlink inside the
    workspace pointing outside it is caught rather than trusted.

    ``extra_roots`` widens the check to directories ramp itself owns. Readers pass the
    spill and screenshot directories: ramp telling the model "the full output is at
    <path>, read it with read_file" and then refusing that exact read is a dead end the
    model cannot reason its way out of. Writers pass only the session's scratch
    directory (``ToolContext.write_roots``); nothing else outside the workspace may be
    written.
    """
    root = Path(workdir).expanduser().resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate

    resolved = _resolve_lenient(candidate)

    if allow_outside:
        return resolved
    for allowed in (root, *(Path(extra).expanduser().resolve() for extra in extra_roots)):
        if allowed == resolved or allowed in resolved.parents:
            return resolved
    raise PathEscapeError(f"{resolved} is outside the workspace root {root}")


def _resolve_lenient(path: Path) -> Path:
    """``Path.resolve`` that works for not-yet-existing files.

    ``strict=False`` already handles this, but it does not resolve symlinked *parents*
    consistently across platforms when the leaf is missing, so resolve the deepest
    existing ancestor and re-attach the remainder.
    """
    path = path.absolute()
    if path.exists():
        return path.resolve()

    existing = path
    tail: list[str] = []
    while not existing.exists() and existing != existing.parent:
        tail.append(existing.name)
        existing = existing.parent

    resolved = existing.resolve()
    for part in reversed(tail):
        resolved = resolved / part
    return resolved


@dataclass(frozen=True, slots=True)
class TextForm:
    """The encoding shape of a text file, captured so it can be restored after editing."""

    encoding: str = "utf-8"
    has_bom: bool = False
    newline: str = "\n"  # "\n", "\r\n", or "\r"
    ends_with_newline: bool = True

    @classmethod
    def detect(cls, raw: bytes) -> TextForm:
        has_bom = raw.startswith(_UTF8_BOM)
        body = raw[len(_UTF8_BOM) :] if has_bom else raw

        # Count CRLF first, then bare CR, so CRLF is not double-counted as CR.
        crlf = body.count(b"\r\n")
        cr_total = body.count(b"\r")
        lf_total = body.count(b"\n")
        bare_cr = cr_total - crlf
        bare_lf = lf_total - crlf

        if crlf and crlf >= bare_lf and crlf >= bare_cr:
            newline = "\r\n"
        elif bare_cr and bare_cr > bare_lf:
            newline = "\r"
        else:
            newline = "\n"

        return cls(
            encoding="utf-8",
            has_bom=has_bom,
            newline=newline,
            ends_with_newline=body.endswith((b"\n", b"\r")),
        )

    def decode(self, raw: bytes) -> str:
        """Decode to text with all line endings normalised to ``\\n``."""
        body = raw[len(_UTF8_BOM) :] if self.has_bom else raw
        text = body.decode(self.encoding, errors="replace")
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def encode(self, text: str) -> bytes:
        """Encode back to bytes, restoring the original line endings and BOM.

        ``text`` is expected to use ``\\n`` only. Normalising first makes this safe to
        call on content that already picked up CRLF from somewhere.
        """
        normalised = text.replace("\r\n", "\n").replace("\r", "\n")
        if self.newline != "\n":
            normalised = normalised.replace("\n", self.newline)
        raw = normalised.encode(self.encoding)
        return _UTF8_BOM + raw if self.has_bom else raw


def relative_to_root(path: Path, root: Path) -> str:
    """``path`` relative to ``root`` when it is inside it, else unchanged.

    For model- and user-facing rendering: the leading directories are the part
    nobody reads, and a path outside the root is more honest left absolute.
    """
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write via a temp file in the same directory, then rename.

    Same-directory temp guarantees the rename is on one filesystem and therefore
    atomic, so a crash mid-write cannot leave a truncated source file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            # Preserve the existing mode; mkstemp creates 0600.
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

