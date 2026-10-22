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

    resolved = resolve_lenient(candidate)

    if allow_outside:
        return resolved
    for allowed in (root, *(Path(extra).expanduser().resolve() for extra in extra_roots)):
        if relative_inside(resolved, allowed) is not None:
            return resolved
    raise PathEscapeError(f"{resolved} is outside the workspace root {root}")


def resolve_lenient(path: Path) -> Path:
    """``Path.resolve`` that works for not-yet-existing files.

    ``strict=False`` already handles this, but it does not resolve symlinked *parents*
    consistently across platforms when the leaf is missing. So the path is resolved one
    component at a time, left to right, as the kernel resolves it: a component that
    exists is followed, through a symlink if it is one, and the first that does not, and
    everything below it, is kept by its spelling -- nothing there exists to follow, and
    `atomic_write_bytes` creates those directories as they are spelled.

    Every probe is ``os.path.exists``, which answers False where ``Path.exists`` raises:
    a name longer than the OS will look up (ENAMETOOLONG), or one under a directory that
    may not be searched (EACCES). Such a component counts as missing, so `sudo cat
    /root/.env` is judged by what it names -- a secret -- instead of crashing whatever
    asked. A symlink loop, or a link to nothing, counts as missing too.

    A ``..`` below a missing component takes it back off, which is where the kernel lands
    once the directory exists. Kept as spelled, `missing/../../outside/x` passed the
    workspace check and was then written outside the workspace, and
    `locked/../../.aws/credentials` matched no absolute pattern, so a pinned secret was
    asked about instead of refused. A ``..`` that climbs back into the tree that exists
    goes on being resolved there. Folded by spelling, `missing/../link/x` was `link/x`:
    inside the workspace on paper while `link` pointed out of it, and `write_file` wrote
    through it. The result is `realpath`'s, apart from a loop or a link to nothing.

    It takes one pass, and below a missing component no syscall at all. It used to walk
    up from the leaf, building a new Path for each missing component, which is
    quadratic: past PATH_MAX nothing refuses a long path any more, and at 20,000
    components that walk alone took 4 s on the event loop.
    """
    path = path.absolute()
    if os.path.exists(path):
        return path.resolve()

    parts = path.parts
    known = parts[0]  # the root: it exists, and is resolved
    missing: list[str] = []  # spelled, from the first component that does not exist
    for part in parts[1:]:
        if part == "..":
            if missing:
                missing.pop()
            else:
                known = os.path.dirname(known)  # resolved, so its parent is its dirname
        elif missing:
            missing.append(part)
        else:
            step = os.path.join(known, part)
            if not os.path.exists(step):
                missing.append(part)
            else:
                known = os.path.realpath(step) if os.path.islink(step) else step
    return Path(known, *missing)


def relative_inside(path: Path, root: Path) -> str | None:
    """``path`` relative to ``root`` (``.`` for the root itself), or None when it is not
    inside it. Both must already be resolved.

    Compared as strings. On 3.12, `Path.relative_to` and `root in path.parents` build a
    Path for every parent, quadratic in the components, and both ran on every
    protected-path check and every file tool's workspace check.
    """
    text, base = str(path), str(root)
    if text == base:
        return "."
    prefix = base if base.endswith("/") else f"{base}/"
    return text[len(prefix) :] if text.startswith(prefix) else None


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

