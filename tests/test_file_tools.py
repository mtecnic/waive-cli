"""End-to-end tests for the file tools.

The encoding tests matter most. In the previous implementation, line-ending
preservation was a literal ``pass``: a CRLF file would fail exact matching (the model
sends ``\\n``), fall through to a fuzzy strategy that returned offset 0, and be
destroyed from byte zero. Here every failure path is asserted to leave the file
byte-identical.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig, PermissionRuleConfig
from ramp.file.concurrency import FileStateCache
from ramp.file.output_store import OutputStore
from ramp.file.write import validate_syntax
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


@pytest.fixture
def context(workspace: Path) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        file_state=FileStateCache(),
    )


async def read(registry: ToolRegistry, context: ToolContext, path: str) -> str:
    result = await registry.execute("read_file", {"path": path}, context)
    return result.content


def _delete_context(workspace: Path) -> ToolContext:
    """auto still asks for delete; these tests are about the tool, not the prompt."""
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(
            PermissionConfig(
                mode="auto",
                rules=[PermissionRuleConfig(action="delete", policy="auto")],
            )
        ),
        file_state=FileStateCache(),
    )


class TestDeleteFile:
    async def test_it_removes_a_file(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        target = workspace / "gone.txt"
        target.write_text("bye\n")
        result = await registry.execute(
            "delete_file", {"path": "gone.txt"}, _delete_context(workspace)
        )
        assert not result.is_error, result.content
        assert not target.exists()
        assert result.metadata["path"] == "gone.txt"

    async def test_permission_action_is_delete(self, registry: ToolRegistry) -> None:
        tool = registry.get("delete_file")
        assert tool is not None
        assert tool.permission_action == "delete"
        assert tool.mutates

    async def test_a_directory_is_refused(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "keep").mkdir()
        result = await registry.execute(
            "delete_file", {"path": "keep"}, _delete_context(workspace)
        )
        assert result.is_error
        assert "directory" in result.content
        assert (workspace / "keep").is_dir()

    async def test_a_missing_file_is_not_found(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "delete_file", {"path": "nope.txt"}, _delete_context(workspace)
        )
        assert result.is_error
        assert "does not exist" in result.content

    async def test_outside_the_workspace_is_refused(
        self, registry: ToolRegistry, workspace: Path, tmp_path: Path
    ) -> None:
        outsider = tmp_path / "elsewhere.txt"
        outsider.write_text("no\n")
        result = await registry.execute(
            "delete_file", {"path": str(outsider)}, _delete_context(workspace)
        )
        assert result.is_error
        assert outsider.exists()

    async def test_a_secret_is_refused(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / ".env").write_text("TOKEN=secret\n")
        result = await registry.execute(
            "delete_file", {"path": ".env"}, _delete_context(workspace)
        )
        assert result.is_error
        assert (workspace / ".env").exists()

    async def test_plan_mode_withholds_it(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        ctx = _delete_context(workspace)
        ctx.read_only = True
        names = {t.name for t in registry.available(ctx)}
        assert "delete_file" not in names

    async def test_auto_mode_deletes_without_asking(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """AUTO is "never ask": one file inside the workspace is in the turn's
        checkpoint. Deleting a whole tree is the shell's `catastrophic` finding."""
        target = workspace / "x.txt"
        target.write_text("x\n")
        result = await registry.execute("delete_file", {"path": "x.txt"}, context)
        assert not result.is_error, result.content
        assert not target.exists()

    async def test_dev_mode_still_asks(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        context.permission.mode = "dev"
        target = workspace / "x.txt"
        target.write_text("x\n")
        result = await registry.execute("delete_file", {"path": "x.txt"}, context)
        assert result.is_error
        assert "confirmation" in result.content
        assert target.exists()

    async def test_safe_mode_denies_without_asking(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        target = workspace / "x.txt"
        target.write_text("x\n")
        ctx = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="safe")),
        )
        result = await registry.execute("delete_file", {"path": "x.txt"}, ctx)
        assert result.is_error
        assert target.exists()


class TestReadFile:
    async def test_reads_with_line_numbers(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        content = await read(registry, context, "a.txt")
        assert "     1\talpha" in content
        assert "     2\tbeta" in content

    async def test_pagination_tells_you_how_to_continue(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "big.txt").write_text("\n".join(str(i) for i in range(200)), encoding="utf-8")
        result = await registry.execute(
            "read_file", {"path": "big.txt", "offset": 1, "limit": 50}, context
        )
        assert "offset=51" in result.content

    async def test_missing_file_is_a_clean_error(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute("read_file", {"path": "nope.txt"}, context)
        assert result.is_error
        assert "no such file" in result.content

    async def test_directory_suggests_the_right_tool(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "sub").mkdir()
        result = await registry.execute("read_file", {"path": "sub"}, context)
        assert result.is_error
        assert "search_files" in result.content or "directory" in result.content

    async def test_binary_file_is_refused(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "b.bin").write_bytes(b"\x00\x01\x02binary")
        result = await registry.execute("read_file", {"path": "b.bin"}, context)
        assert result.is_error
        assert "binary" in result.content

    async def test_escaping_the_workspace_is_policy_not_blanket(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """Outside reads are governed by `external_directory` now, not hard-refused:
        allowed under `auto` (this fixture's mode), refused under `safe` -- the full
        matrix lives in tests/test_external.py."""
        allowed = await registry.execute("read_file", {"path": "/etc/hostname"}, context)
        assert not allowed.is_error

        strict = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="safe"), non_interactive=True),
        )
        refused = await registry.execute("read_file", {"path": "/etc/hostname"}, strict)
        assert refused.is_error
        assert "external_directory" in refused.content


class TestWriteFile:
    async def test_creates_a_file(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        result = await registry.execute(
            "write_file", {"path": "new.py", "content": "x = 1\n"}, context
        )
        assert not result.is_error
        assert "created" in result.content
        assert (workspace / "new.py").read_text() == "x = 1\n"

    async def test_creates_parent_directories(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        await registry.execute(
            "write_file", {"path": "a/b/c.txt", "content": "deep\n"}, context
        )
        assert (workspace / "a" / "b" / "c.txt").read_text() == "deep\n"

    async def test_a_dot_dot_below_a_new_directory_cannot_leave_the_workspace(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """It passed the workspace check on its spelling; the write then created
        `nonexist`, and the kernel resolved the rest to a file beside the workspace."""
        result = await registry.execute(
            "write_file", {"path": "nonexist/../../escaped.txt", "content": "x\n"}, context
        )
        assert result.is_error
        assert "outside the workspace" in result.content
        assert not (workspace.parent / "escaped.txt").exists()
        assert not (workspace / "nonexist").exists()

    async def test_a_dot_dot_back_into_the_workspace_cannot_follow_a_symlink_out(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path, tmp_path: Path
    ) -> None:
        """`missing/../link` climbs back into the workspace, where `link` points out of
        it. The path was resolved by its spelling past `missing`, so it read as
        `link/...`, inside on paper, and the write went through the link -- in `auto`
        and in `dev` alike, where `link/escaped.txt` itself was refused."""
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s\n", encoding="utf-8")
        (workspace / "link").symlink_to(outside)

        result = await registry.execute(
            "write_file", {"path": "missing/../link/escaped.txt", "content": "x\n"}, context
        )
        assert result.is_error
        assert "outside the workspace" in result.content
        assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]

        strict = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="safe"), non_interactive=True),
        )
        direct = await registry.execute("read_file", {"path": "link/secret.txt"}, strict)
        around = await registry.execute("read_file", {"path": "missing/../link/secret.txt"}, strict)
        assert around.is_error and "external_directory" in around.content
        assert around.content == direct.content

    async def test_syntax_warning_is_reported_but_the_write_happens(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """An intermediate broken state is legitimate mid-refactor; warn, do not block."""
        result = await registry.execute(
            "write_file", {"path": "broken.py", "content": "def f(\n"}, context
        )
        assert not result.is_error
        assert "WARNING" in result.content
        assert "Python syntax error" in result.content
        assert (workspace / "broken.py").exists()

    async def test_overwrite_preserves_crlf(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        target = workspace / "win.txt"
        target.write_bytes(b"one\r\ntwo\r\n")

        await registry.execute(
            "write_file", {"path": "win.txt", "content": "three\nfour\n"}, context
        )
        assert target.read_bytes() == b"three\r\nfour\r\n"

    async def test_overwrite_preserves_bom(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        target = workspace / "bom.txt"
        target.write_bytes(b"\xef\xbb\xbfold\n")

        await registry.execute("write_file", {"path": "bom.txt", "content": "new\n"}, context)
        assert target.read_bytes() == b"\xef\xbb\xbfnew\n"


class TestPatchTool:
    async def test_an_unread_file_takes_only_an_exact_unique_quote(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """Quoting unseen text exactly, once, proves the model's picture of it right;
        refusing cost a round to read what it already had."""
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
        result = await registry.execute(
            "patch", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}, context
        )
        assert not result.is_error
        assert "without a read" in result.content
        assert (workspace / "a.py").read_text() == "x = 2\n"

    async def test_an_unread_file_refuses_a_loose_match(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """Anything looser than exact against unseen text is a guess the matcher would
        be completing, and the file stays byte-identical."""
        (workspace / "a.py").write_text("def f():\n    x  =  1\n    return x\n", encoding="utf-8")
        result = await registry.execute(
            "patch",
            {"path": "a.py", "old_string": "def f():\n    x = 1", "new_string": "def f():\n    x = 2"},
            context,
        )
        assert result.is_error
        assert "read a.py before editing" in result.content
        assert (workspace / "a.py").read_text() == "def f():\n    x  =  1\n    return x\n"

    async def test_patches_after_reading(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
        await read(registry, context, "a.py")

        result = await registry.execute(
            "patch", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}, context
        )
        assert not result.is_error
        assert (workspace / "a.py").read_text() == "x = 2\n"
        assert "-x = 1" in result.content and "+x = 2" in result.content

    async def test_stale_content_is_detected(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """The check the prior implementation wired up but could never fire."""
        target = workspace / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        await read(registry, context, "a.py")

        target.write_text("x = 999\n", encoding="utf-8")  # changed underneath

        result = await registry.execute(
            "patch", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}, context
        )
        assert result.is_error
        assert "modified" in result.content
        assert target.read_text() == "x = 999\n", "the external change must survive"

    async def test_crlf_file_is_edited_without_being_destroyed(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """The exact case that destroyed CRLF files from byte zero previously."""
        target = workspace / "win.py"
        target.write_bytes(b"alpha = 1\r\nbeta = 2\r\ngamma = 3\r\n")
        await read(registry, context, "win.py")

        result = await registry.execute(
            "patch",
            {"path": "win.py", "old_string": "beta = 2", "new_string": "beta = 22"},
            context,
        )
        assert not result.is_error
        assert target.read_bytes() == b"alpha = 1\r\nbeta = 22\r\ngamma = 3\r\n"

    async def test_bom_file_is_edited_without_losing_the_bom(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        target = workspace / "bom.py"
        target.write_bytes(b"\xef\xbb\xbfx = 1\n")
        await read(registry, context, "bom.py")

        await registry.execute(
            "patch", {"path": "bom.py", "old_string": "x = 1", "new_string": "x = 2"}, context
        )
        assert target.read_bytes() == b"\xef\xbb\xbfx = 2\n"

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("does not exist", "x"),           # no match
            ("dup", "x"),                       # ambiguous
            ("", "x"),                          # empty
        ],
    )
    async def test_every_failure_path_leaves_the_file_byte_identical(
        self,
        registry: ToolRegistry,
        context: ToolContext,
        workspace: Path,
        old: str,
        new: str,
    ) -> None:
        target = workspace / "a.py"
        original = b"dup\nmiddle\ndup\n"
        target.write_bytes(original)
        await read(registry, context, "a.py")

        result = await registry.execute(
            "patch", {"path": "a.py", "old_string": old, "new_string": new}, context
        )

        assert result.is_error
        assert target.read_bytes() == original, "a failed patch must not touch the file"

    async def test_ambiguity_is_reported_with_a_recovery_hint(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_bytes(b"dup\nmiddle\ndup\n")
        await read(registry, context, "a.py")

        result = await registry.execute(
            "patch", {"path": "a.py", "old_string": "dup", "new_string": "x"}, context
        )
        assert "matches 2 places" in result.content
        assert "replace_all" in result.content

    async def test_replace_all_works(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_bytes(b"dup\nmiddle\ndup\n")
        await read(registry, context, "a.py")

        result = await registry.execute(
            "patch",
            {"path": "a.py", "old_string": "dup", "new_string": "x", "replace_all": True},
            context,
        )
        assert not result.is_error
        assert (workspace / "a.py").read_text() == "x\nmiddle\nx\n"

    async def test_patch_breaking_syntax_warns(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """Validation must run after patch, not only after write."""
        (workspace / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        await read(registry, context, "a.py")

        result = await registry.execute(
            "patch",
            {"path": "a.py", "old_string": "def f():", "new_string": "def f(:"},
            context,
        )
        assert not result.is_error
        assert "WARNING" in result.content
        assert "Python syntax error" in result.content

    async def test_missing_file_points_at_write_file(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute(
            "patch", {"path": "nope.py", "old_string": "a", "new_string": "b"}, context
        )
        assert result.is_error
        assert "write_file" in result.content


class TestSearchTool:
    async def test_finds_content(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("def target():\n    pass\n", encoding="utf-8")
        (workspace / "b.py").write_text("x = 1\n", encoding="utf-8")

        result = await registry.execute("search_files", {"pattern": "target"}, context)
        assert "a.py" in result.content
        assert "b.py" not in result.content

    async def test_glob_restricts_the_search(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("needle\n", encoding="utf-8")
        (workspace / "a.txt").write_text("needle\n", encoding="utf-8")

        result = await registry.execute(
            "search_files", {"pattern": "needle", "glob": "*.py"}, context
        )
        assert "a.py" in result.content
        assert "a.txt" not in result.content

    async def test_filename_search(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "findme.py").write_text("x\n", encoding="utf-8")
        (workspace / "other.js").write_text("x\n", encoding="utf-8")

        result = await registry.execute(
            "search_files", {"pattern": "*.py", "target": "files"}, context
        )
        assert "findme.py" in result.content
        assert "other.js" not in result.content

    async def test_no_matches_says_so_plainly(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("x\n", encoding="utf-8")
        result = await registry.execute("search_files", {"pattern": "zzzz"}, context)
        assert result.content == "[no matches]"

    async def test_count_mode(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("hit\nhit\nhit\n", encoding="utf-8")
        result = await registry.execute(
            "search_files", {"pattern": "hit", "output_mode": "count"}, context
        )
        assert "3" in result.content and "a.py" in result.content

    async def test_context_lines(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("before\nMATCH\nafter\n", encoding="utf-8")
        result = await registry.execute(
            "search_files", {"pattern": "MATCH", "context": 1}, context
        )
        assert "before" in result.content
        assert "after" in result.content

    async def test_a_minified_line_is_clipped_and_numbers_stay_real(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path, tmp_path: Path
    ) -> None:
        """ripgrep ignores --max-columns under --json, so a match in a minified bundle
        came back whole: one 633,007-character line of three.js, spilled six times."""
        (workspace / "vendor.min.js").write_text("needle " + "x" * 100_000, encoding="utf-8")
        (workspace / "app.js").write_text("first\nneedle here\n", encoding="utf-8")
        ctx = replace(
            context, output_store=OutputStore(tmp_path / "out"), max_result_chars=32_000
        )

        result = await registry.execute("search_files", {"pattern": "needle"}, ctx)

        assert not result.metadata.get("spilled")
        assert len(result.content) < 8_000
        assert "[line truncated, 100007 chars]" in result.content
        assert "     2:needle here" in result.content

    async def test_a_long_context_line_is_clipped_too(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.js").write_text(
            "y" * 50_000 + "\nneedle\n" + "z" * 40_000 + "\n", encoding="utf-8"
        )

        result = await registry.execute(
            "search_files", {"pattern": "needle", "context": 1}, context
        )

        assert "[line truncated, 50000 chars]" in result.content
        assert "[line truncated, 40000 chars]" in result.content
        assert "     2:needle" in result.content
        assert len(result.content) < 5_000


class TestSyntaxValidation:
    @pytest.mark.parametrize(
        ("name", "content", "expect_issue"),
        [
            ("a.py", "def f():\n    pass\n", False),
            ("a.py", "def f(\n", True),
            ("a.json", '{"a": 1}', False),
            ("a.json", "{oops", True),
            ("a.yaml", "a: 1\n", False),
            ("a.yaml", "a: [1, 2\n", True),
            ("a.toml", 'a = "b"\n', False),
            ("a.toml", "a = = b\n", True),
            ("a.md", "# anything goes\n", False),
        ],
    )
    def test_validation(self, name: str, content: str, expect_issue: bool) -> None:
        issue = validate_syntax(Path(name), content)
        assert (issue is not None) is expect_issue

    def test_issue_describes_itself_with_a_line(self) -> None:
        issue = validate_syntax(Path("a.py"), "x = 1\ndef f(\n")
        assert issue is not None
        assert "line" in issue.describe()


class TestListDir:
    async def test_hides_noise_by_default(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "src").mkdir()
        (workspace / "__pycache__").mkdir()
        (workspace / "a.py").write_text("x\n", encoding="utf-8")

        result = await registry.execute("list_dir", {}, context)
        assert "src/" in result.content
        assert "__pycache__" not in result.content
        assert "hidden" in result.content

    async def test_all_shows_everything(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "__pycache__").mkdir()
        result = await registry.execute("list_dir", {"all": True}, context)
        assert "__pycache__/" in result.content


class TestSearchLiteralFallback:
    """A pattern that does not parse as a regex is retried as a literal, and says so.

    The live case: the model pasted `(?:export type { GameState` — a code snippet,
    braces and all — and got `rg: regex parse error` back, costing the round trip.
    The question actually being asked ("where is this text?") has an answer.
    """

    async def test_an_unparseable_pattern_finds_its_literal_text(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.ts").write_text("export type { GameState } from './state';\n")
        result = await registry.execute(
            "search_files", {"pattern": "export type { GameState", "path": "."}, context
        )
        assert not result.is_error, result.content
        assert "did not parse as a regex" in result.content
        assert "literal" in result.content
        assert "a.ts" in result.content

    async def test_the_literal_retry_still_keeps_secrets_out(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """The retry dropped the protected-path exclusions, so a pattern that failed to
        parse searched `id_rsa` -- not a dot-file, so nothing else hid it -- and returned
        its lines (invariant 20)."""
        (workspace / "id_rsa").write_text("TOP SECRET x[y\n")
        (workspace / "notes.txt").write_text("plain x[y\n")
        result = await registry.execute("search_files", {"pattern": "x[y", "path": "."}, context)
        assert "did not parse as a regex" in result.content
        assert "notes.txt" in result.content
        assert "TOP SECRET" not in result.content
        assert "id_rsa" not in result.content

    async def test_a_valid_regex_never_carries_the_note(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        (workspace / "a.py").write_text("def alpha():\n    pass\n")
        result = await registry.execute(
            "search_files", {"pattern": r"def \w+\(\)", "path": "."}, context
        )
        assert not result.is_error
        assert "did not parse" not in result.content

    async def test_generous_context_is_accepted_now(
        self, registry: ToolRegistry, context: ToolContext, workspace: Path
    ) -> None:
        """`context` was capped at 10 while the byte budget already bounded output —
        the cap only bought a failed round trip for an over-ask (observed live)."""
        (workspace / "a.py").write_text("\n".join(f"line{i}" for i in range(60)) + "\nNEEDLE\n")
        result = await registry.execute(
            "search_files", {"pattern": "NEEDLE", "path": ".", "context": 40}, context
        )
        assert not result.is_error, result.content
        assert "line59" in result.content
