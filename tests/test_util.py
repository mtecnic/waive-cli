"""Tests for path resolution and text encoding preservation.

``TextForm`` is small but load-bearing: the model always emits ``\\n`` and never a BOM,
so without capture-and-restore every edit to a CRLF file silently rewrites the whole
file's line endings. In the previous implementation of this project that logic was a
literal ``pass`` under a comment describing what it should do.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

from ramp.util.fs import (
    PathEscapeError,
    TextForm,
    atomic_write_bytes,
    relative_inside,
    resolve_in_workspace,
    resolve_lenient,
)
from ramp.util.text import cut_middle


class TestTextForm:
    def test_detects_and_restores_lf(self) -> None:
        raw = b"line one\nline two\n"
        form = TextForm.detect(raw)
        assert form.newline == "\n"
        assert not form.has_bom
        assert form.decode(raw) == "line one\nline two\n"
        assert form.encode(form.decode(raw)) == raw

    def test_detects_and_restores_crlf(self) -> None:
        raw = b"line one\r\nline two\r\n"
        form = TextForm.detect(raw)

        assert form.newline == "\r\n"
        text = form.decode(raw)
        assert text == "line one\nline two\n", "decode normalises for the model"
        assert form.encode(text) == raw, "encode restores the file's original endings"

    def test_detects_and_restores_bom(self) -> None:
        raw = b"\xef\xbb\xbfhello\n"
        form = TextForm.detect(raw)

        assert form.has_bom
        assert form.decode(raw) == "hello\n", "BOM is not part of the text the model sees"
        assert form.encode("hello\n") == raw

    def test_bom_and_crlf_together(self) -> None:
        raw = b"\xef\xbb\xbfa\r\nb\r\n"
        form = TextForm.detect(raw)
        assert form.has_bom and form.newline == "\r\n"
        assert form.encode(form.decode(raw)) == raw

    def test_crlf_is_not_double_counted_as_bare_cr(self) -> None:
        """A naive count of b'\\r' sees CRLF files as classic-Mac CR files."""
        form = TextForm.detect(b"a\r\nb\r\nc\r\n")
        assert form.newline == "\r\n"

    def test_classic_cr_endings(self) -> None:
        raw = b"a\rb\rc"
        form = TextForm.detect(raw)
        assert form.newline == "\r"
        assert form.decode(raw) == "a\nb\nc"
        assert form.encode("a\nb\nc") == raw

    def test_encode_is_idempotent_on_already_crlf_content(self) -> None:
        """Content that picked up CRLF elsewhere must not become CRCRLF."""
        form = TextForm(newline="\r\n")
        assert form.encode("a\r\nb") == b"a\r\nb"

    def test_mixed_endings_pick_the_majority(self) -> None:
        form = TextForm.detect(b"a\r\nb\r\nc\r\nd\n")
        assert form.newline == "\r\n"

    def test_empty_file(self) -> None:
        form = TextForm.detect(b"")
        assert form.newline == "\n"
        assert form.encode("") == b""

    def test_trailing_newline_is_recorded(self) -> None:
        assert TextForm.detect(b"a\n").ends_with_newline
        assert not TextForm.detect(b"a").ends_with_newline

    def test_undecodable_bytes_do_not_raise(self) -> None:
        """A file with broken encoding should degrade, not crash the read tool."""
        text = TextForm.detect(b"ok \xff\xfe bad").decode(b"ok \xff\xfe bad")
        assert "ok" in text


class TestResolveInWorkspace:
    def test_relative_path_resolves_under_root(self, workspace: Path) -> None:
        resolved = resolve_in_workspace("src/main.py", workspace, allow_outside=False)
        assert resolved == workspace.resolve() / "src" / "main.py"

    def test_nonexistent_path_still_resolves(self, workspace: Path) -> None:
        """Write targets do not exist yet; resolution must not require them to."""
        resolved = resolve_in_workspace("new/deep/file.txt", workspace, allow_outside=False)
        assert resolved.name == "file.txt"

    def test_traversal_is_blocked(self, workspace: Path) -> None:
        with pytest.raises(PathEscapeError):
            resolve_in_workspace("../../etc/passwd", workspace, allow_outside=False)

    def test_absolute_outside_path_is_blocked(self, workspace: Path) -> None:
        with pytest.raises(PathEscapeError):
            resolve_in_workspace("/etc/passwd", workspace, allow_outside=False)

    def test_outside_path_allowed_when_permitted(self, workspace: Path) -> None:
        resolved = resolve_in_workspace("/etc/hostname", workspace, allow_outside=True)
        assert resolved == Path("/etc/hostname")

    def test_dot_dot_below_a_missing_directory_cannot_escape(self, workspace: Path) -> None:
        """Kept as spelled, `missing/../../outside/x` was inside the root on paper; the
        write then created `missing` and the kernel put the file outside."""
        with pytest.raises(PathEscapeError):
            resolve_in_workspace("missing/../../outside/x", workspace, allow_outside=False)
        resolved = resolve_in_workspace("missing/../x", workspace, allow_outside=False)
        assert resolved == workspace.resolve() / "x"

    def test_symlink_escaping_the_workspace_is_caught(self, workspace: Path, tmp_path: Path) -> None:
        """A symlink inside the workspace pointing out of it must not be trusted."""
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s", encoding="utf-8")
        (workspace / "link").symlink_to(outside)

        with pytest.raises(PathEscapeError):
            resolve_in_workspace("link/secret.txt", workspace, allow_outside=False)

    def test_workspace_root_itself_is_allowed(self, workspace: Path) -> None:
        assert resolve_in_workspace(".", workspace, allow_outside=False) == workspace.resolve()

    def test_a_long_path_resolves_in_one_pass(self, workspace: Path) -> None:
        """A path past PATH_MAX is resolved by its spelling now, not refused by the OS,
        so nothing bounds its length. Walking up from the leaf built a Path per missing
        component, and `root in path.parents` built every parent: at this depth the two
        took 15 s and 6 s, on the event loop. ~20 ms now, so the bound is slack."""
        deep = "a/" * 40_000 + "x"
        started = time.monotonic()
        resolved = resolve_in_workspace(deep, workspace, allow_outside=False)
        assert time.monotonic() - started < 2.0
        assert resolved == workspace.resolve() / deep


class TestRelativeInside:
    def test_inside_the_root_and_the_root_itself(self) -> None:
        assert relative_inside(Path("/a/b/c"), Path("/a")) == "b/c"
        assert relative_inside(Path("/a"), Path("/a")) == "."
        assert relative_inside(Path("/x/y"), Path("/")) == "x/y"

    def test_outside_including_a_sibling_that_shares_a_prefix(self) -> None:
        assert relative_inside(Path("/ab/c"), Path("/a")) is None
        assert relative_inside(Path("/a"), Path("/a/b")) is None
        assert relative_inside(Path("/b"), Path("/a")) is None


def test_resolve_lenient_never_raises(tmp_path: Path) -> None:
    """A component the OS will not look up is treated as missing, and the rest is kept
    by its spelling. `Path.exists` raised on both, and every caller -- the shell
    classifier's protected-path check, every file tool -- crashed with it."""
    root = tmp_path.resolve()
    too_long = "n" * 300  # past NAME_MAX: ENAMETOOLONG
    assert resolve_lenient(tmp_path / too_long) == root / too_long

    if os.geteuid() == 0:
        pytest.skip("root searches a mode-000 directory anyway")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "x").write_text("x", encoding="utf-8")
    locked.chmod(0)  # EACCES on anything below it
    try:
        assert resolve_lenient(locked / "x") == root / "locked" / "x"
    finally:
        locked.chmod(0o755)


def test_resolve_lenient_folds_dot_dot_below_what_it_cannot_look_up(tmp_path: Path) -> None:
    """Below a component that is missing, too long or unsearchable, `..` is its parent,
    where the kernel lands once the directory exists. It used to stay in the path, which
    then matched no absolute pattern and passed the workspace check on its spelling."""
    root = tmp_path.resolve()
    assert resolve_lenient(tmp_path / "missing" / ".." / "x") == root / "x"
    assert resolve_lenient(tmp_path / "missing" / ".." / ".." / "x") == root.parent / "x"
    assert resolve_lenient(tmp_path / ("n" * 300) / ".." / "x") == root / "x"

    if os.geteuid() == 0:
        pytest.skip("root searches a mode-000 directory anyway")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert resolve_lenient(locked / ".." / ".." / "x") == root.parent / "x"
    finally:
        locked.chmod(0o755)


def test_a_dot_dot_back_into_the_tree_follows_what_it_finds(tmp_path: Path) -> None:
    """A `..` that climbs out of a missing component lands in the tree that exists, where
    the next component may be a symlink. Folded by spelling, `missing/../link/x` was
    `link/x`: inside the workspace on paper while `link` pointed out of it, and
    `write_file` wrote through the link."""
    root = tmp_path.resolve()
    workspace = root / "ws"
    workspace.mkdir()
    outside = root / "outside"
    outside.mkdir()
    (workspace / "link").symlink_to(outside)

    assert resolve_lenient(workspace / "missing" / ".." / "link" / "x") == outside / "x"
    # The `..` after the link is the parent of what it points to, as the kernel takes it.
    assert resolve_lenient(workspace / "missing" / ".." / "link" / ".." / "x") == root / "x"
    with pytest.raises(PathEscapeError):
        resolve_in_workspace("missing/../link/x", workspace, allow_outside=False)


@pytest.mark.parametrize(
    "spelled",
    [
        "missing/../link/x",
        "missing/../link/../x",
        "d/missing/../../link/o/x",
        "d/up/link/x",
        "link/../ws/d/x",
        "missing/m2/../../d/up/d/x",
        "f.txt/../link/o",
        "missing/../link/o/../../ws/x",
    ],
)
def test_resolve_lenient_is_realpath_wherever_realpath_follows_a_link(tmp_path: Path, spelled: str) -> None:
    """The one place they part is a loop or a link to nothing, which this keeps by its
    spelling. Everywhere else a symlink, followed or climbed back out of, ends where the
    kernel's walk would."""
    root = tmp_path.resolve()
    workspace = root / "ws"
    (workspace / "d").mkdir(parents=True)
    (workspace / "f.txt").write_text("x", encoding="utf-8")
    (root / "outside" / "o").mkdir(parents=True)
    (workspace / "link").symlink_to(root / "outside")
    (workspace / "d" / "up").symlink_to("..")
    path = workspace / spelled
    assert resolve_lenient(path) == Path(os.path.realpath(path))


class TestCutMiddle:
    """The one head-and-tail cut, shared by the terminal's render and a spill that could
    not be saved: the marker comes out of the room, not on top of it."""

    def test_text_that_fits_is_untouched(self) -> None:
        assert cut_middle("abc", 3) == "abc"

    def test_the_cut_fits_the_room_and_keeps_both_ends(self) -> None:
        text = "\n".join(str(n) for n in range(1, 20_001))
        cut = cut_middle(text, 2_000)
        assert len(cut) <= 2_000
        assert cut.startswith("1\n2\n3\n")
        assert cut.endswith("\n19999\n20000"), "the tail is where a failing run reports"

    def test_the_marker_counts_exactly_what_it_dropped(self) -> None:
        text = "x" * 10_000
        cut = cut_middle(text, 1_000)
        marker = re.search(r"\n\n\[\.\.\. (\d+) characters omitted \.\.\.\]\n\n", cut)
        assert marker is not None
        kept = len(cut) - len(marker.group(0))
        assert kept + int(marker.group(1)) == len(text)


class TestAtomicWrite:
    def test_writes_content(self, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        atomic_write_bytes(target, b"hello")
        assert target.read_bytes() == b"hello"

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        target = tmp_path / "a" / "b" / "out.txt"
        atomic_write_bytes(target, b"x")
        assert target.read_bytes() == b"x"

    def test_overwrite_preserves_mode(self, tmp_path: Path) -> None:
        """mkstemp creates 0600; an executable script must not silently lose its bit."""
        target = tmp_path / "script.sh"
        target.write_bytes(b"old")
        target.chmod(0o755)

        atomic_write_bytes(target, b"new")

        assert target.read_bytes() == b"new"
        assert oct(target.stat().st_mode & 0o777) == "0o755"

    def test_no_temp_files_left_behind(self, tmp_path: Path) -> None:
        directory = tmp_path / "target"
        directory.mkdir()
        atomic_write_bytes(directory / "out.txt", b"x")
        assert [p.name for p in directory.iterdir()] == ["out.txt"]

    def test_failure_cleans_up_the_temp_file(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        directory = tmp_path / "target"
        directory.mkdir()
        target = directory / "out.txt"

        def boom(*args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError, match="disk full"):
            atomic_write_bytes(target, b"x")

        assert list(directory.iterdir()) == [], "a failed write must not leave a .tmp behind"
