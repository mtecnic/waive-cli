"""Tests for path resolution and text encoding preservation.

``TextForm`` is small but load-bearing: the model always emits ``\\n`` and never a BOM,
so without capture-and-restore every edit to a CRLF file silently rewrites the whole
file's line endings. In the previous implementation of this project that logic was a
literal ``pass`` under a comment describing what it should do.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ramp.util.fs import PathEscapeError, TextForm, atomic_write_bytes, resolve_in_workspace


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
