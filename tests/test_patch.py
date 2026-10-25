"""Adversarial tests for the edit tool.

Each strategy gets its own test. Per the plan, a strategy that cannot be made to work
is deleted rather than stubbed -- so every strategy named in ``Strategy`` appears here
with a passing test that proves it both *matches* and *splices in the right place*.

The prior implementation's defining bug was computing a match position and then
discarding it, so a "successful" fuzzy match overwrote the first N lines of the file.
``test_every_strategy_splices_at_the_real_location`` is the direct regression guard.
"""

from __future__ import annotations

import pytest

from ramp.file.patch import PatchError, Strategy, apply_patch, find_match, unified_diff

SAMPLE = """\
import os


def alpha():
    return 1


def beta():
    return 2


def gamma():
    return 3
"""


class TestExactMatching:
    def test_replaces_a_unique_block(self) -> None:
        result = apply_patch(SAMPLE, "def beta():\n    return 2", "def beta():\n    return 22")
        assert "return 22" in result.text
        assert result.strategy is Strategy.EXACT
        assert result.replacements == 1

    def test_untouched_regions_are_byte_identical(self) -> None:
        result = apply_patch(SAMPLE, "    return 2", "    return 22")
        assert "def alpha():\n    return 1" in result.text
        assert "def gamma():\n    return 3" in result.text

    def test_single_line_replacement(self) -> None:
        assert "import sys" in apply_patch(SAMPLE, "import os", "import sys").text

    def test_replacement_at_start_of_file(self) -> None:
        result = apply_patch(SAMPLE, "import os", "# header\nimport os")
        assert result.text.startswith("# header\nimport os")

    def test_replacement_at_end_of_file(self) -> None:
        result = apply_patch(SAMPLE, "    return 3", "    return 33")
        assert result.text.rstrip().endswith("return 33")


class TestAmbiguity:
    def test_ambiguous_match_is_an_error_not_a_guess(self) -> None:
        """The prior implementation took the first match with no uniqueness check."""
        text = "def a():\n    return None\n\ndef b():\n    return None\n"
        with pytest.raises(PatchError, match="matches 2 places"):
            apply_patch(text, "    return None", "    return 0")

    def test_error_tells_the_model_how_to_recover(self) -> None:
        text = "x = 1\nx = 1\n"
        with pytest.raises(PatchError) as caught:
            apply_patch(text, "x = 1", "x = 2")
        message = str(caught.value)
        assert "more surrounding context" in message
        assert "replace_all" in message

    def test_replace_all_changes_every_occurrence(self) -> None:
        text = "a = 1\nb = 1\na = 1\n"
        result = apply_patch(text, "a = 1", "a = 2", replace_all=True)
        assert result.replacements == 2
        assert result.text == "a = 2\nb = 1\na = 2\n"

    def test_replace_all_does_not_overlap_itself(self) -> None:
        text = "x\nx\nx\nx\n"
        result = apply_patch(text, "x\nx", "y", replace_all=True)
        assert result.text == "y\ny\n"


class TestStrategies:
    def test_trailing_whitespace_is_tolerated(self) -> None:
        text = "def f():   \n    return 1\n"
        result = apply_patch(text, "def f():\n    return 1", "def f():\n    return 2")
        assert result.strategy is Strategy.TRAILING_WHITESPACE
        assert "return 2" in result.text

    def test_tabs_match_spaces(self) -> None:
        text = "def f():\n\treturn 1\n"
        result = apply_patch(text, "def f():\n    return 1", "def f():\n    return 2")
        assert result.strategy is Strategy.INDENTATION
        assert "return 2" in result.text

    def test_collapsed_inner_whitespace(self) -> None:
        text = "x  =    1 +   2\n"
        result = apply_patch(text, "x = 1 + 2", "x = 3")
        assert result.strategy is Strategy.INNER_WHITESPACE
        assert result.text == "x = 3\n"

    def test_all_whitespace_ignored_as_a_last_structural_resort(self) -> None:
        text = "result=compute( a,b )\n"
        result = apply_patch(text, "result = compute(a, b)", "result = compute(a, b, c)")
        assert result.strategy is Strategy.ALL_WHITESPACE
        assert result.text == "result = compute(a, b, c)\n"

    def test_blank_line_runs_are_tolerated(self) -> None:
        text = "def f():\n\n\n    return 1\n"
        result = apply_patch(text, "def f():\n    return 1", "def f():\n    return 2")
        assert result.strategy is Strategy.BLANK_LINES
        assert "return 2" in result.text

    def test_anchored_fuzzy_matches_a_near_miss(self) -> None:
        text = "def handler(request):\n    value = compute(request)\n    return value\n"
        old = "def handler(request):\n    value = compute(req)\n    return value"
        result = apply_patch(text, old, "def handler(request):\n    return None")
        assert result.strategy is Strategy.ANCHORED_FUZZY
        assert result.text == "def handler(request):\n    return None\n"

    def test_fuzzy_requires_matching_anchors(self) -> None:
        """Without anchoring, a similarity scan wanders into unrelated code."""
        text = "def alpha():\n    return 1\n"
        with pytest.raises(PatchError):
            apply_patch(text, "def totally_different():\n    return 999", "x")

    def test_wildly_different_text_does_not_match(self) -> None:
        with pytest.raises(PatchError, match="was not found"):
            apply_patch(SAMPLE, "class Whatever:\n    pass", "x")


class TestIndentationDrift:
    """patch's largest failure was `old_string was not found`, and its commonest shape
    was a block quoted at the wrong depth -- from a prompt, or from memory -- against a
    file nested in tabs. Matching it is half the job; the other half is not splicing
    the drift in."""

    INVENTORY = (
        "function settle(items) {\n"
        "\tfor (const item of items) {\n"
        "\t\tif (item.count < 0) {\n"
        "\t\t\titem.count = 0;\n"
        "\t\t}\n"
        "\t}\n"
        "\treturn items;\n"
        "}\n"
    )

    def test_a_block_quoted_at_column_zero_matches_its_nested_self(self) -> None:
        old = "if (item.count < 0) {\n    item.count = 0;\n}"
        new = "if (item.count < 0) {\n    item.backorder = -item.count;\n    item.count = 0;\n}"
        result = apply_patch(self.INVENTORY, old, new)
        assert result.strategy is Strategy.SHIFTED_INDENT
        assert result.reindented
        assert result.text == self.INVENTORY.replace(
            "\t\t\titem.count = 0;\n", "\t\t\titem.backorder = -item.count;\n\t\t\titem.count = 0;\n"
        )

    def test_a_trailing_newline_on_both_sides_does_not_add_a_blank_line(self) -> None:
        """It made every line strategy demand a blank line after the block, and let
        `blank-lines` splice the newline in as an extra one."""
        old = "    if (item.count < 0) {\n        item.count = 0;\n    }\n"
        new = "    if (item.count < 0) {\n        item.count = 1;\n    }\n"
        result = apply_patch(self.INVENTORY, old, new)
        assert result.text == self.INVENTORY.replace("item.count = 0;", "item.count = 1;")

    def test_spaces_keep_the_files_step(self) -> None:
        text = "class A:\n    def f(self):\n        if x:\n            y = 1\n        return y\n"
        result = apply_patch(text, "if x:\n    y = 1", "if x:\n    y = 2\n    z = 3")
        assert result.text == (
            "class A:\n    def f(self):\n        if x:\n            y = 2\n"
            "            z = 3\n        return y\n"
        )

    def test_tabs_quoted_as_spaces_are_written_as_tabs(self) -> None:
        text = "def f():\n\treturn 1\n"
        result = apply_patch(text, "def f():\n    return 1", "def f():\n    return 2")
        assert result.text == "def f():\n\treturn 2\n"

    def test_a_replacement_shallower_than_its_quote_is_left_verbatim(self) -> None:
        """Its intent is not a shift, so re-expressing it would be a guess."""
        text = "def f():\n\tif x:\n\t\treturn 1\n"
        result = apply_patch(text, "    if x:\n        return 1", "return 1")
        assert not result.reindented
        assert result.text == "def f():\nreturn 1\n"

    def test_two_shifted_copies_are_ambiguous(self) -> None:
        text = "a:\n\tif x:\n\t\ty()\nb:\n\t\tif x:\n\t\t\ty()\n"
        with pytest.raises(PatchError, match="matches 2 places"):
            apply_patch(text, "if x:\n    y()", "if x:\n    z()")

    def test_an_exact_match_is_never_reindented(self) -> None:
        text = "def f():\n    return 1\n"
        result = apply_patch(text, "    return 1", "\treturn 2")
        assert result.strategy is Strategy.EXACT
        assert result.text == "def f():\n\treturn 2\n"


class TestSpliceLocation:
    @pytest.mark.parametrize(
        ("text", "old"),
        [
            ("A\nB\nTARGET\nC\n", "TARGET"),
            ("A\nB\nTARGET   \nC\n", "TARGET"),
            ("A\nB\n\tTARGET\nC\n", "    TARGET"),
            ("A\nB\nTAR  GET\nC\n", "TAR GET"),
            ("A\nB\nTARGET\nC\n", "TAR GET"),
        ],
    )
    def test_every_strategy_splices_at_the_real_location(self, text: str, old: str) -> None:
        """Direct regression guard for the prior implementation's file-destroying bug.

        Whatever strategy matches, the replacement must land where the match was --
        never at offset zero.
        """
        result = apply_patch(text, old, "REPLACED")

        assert result.text.startswith("A\nB\n"), (
            f"{result.strategy.value} spliced at the wrong offset: {result.text!r}"
        )
        assert "REPLACED" in result.text
        assert result.text.rstrip().endswith("C")

    def test_blank_line_strategy_splices_correctly(self) -> None:
        text = "A\nB\nX\n\n\nY\nC\n"
        result = apply_patch(text, "X\nY", "REPLACED")
        assert result.text == "A\nB\nREPLACED\nC\n"

    def test_fuzzy_strategy_splices_correctly(self) -> None:
        text = "A\nB\nstart here\n  middle bit\nend here\nC\n"
        result = apply_patch(text, "start here\n  middle bt\nend here", "REPLACED")
        assert result.text == "A\nB\nREPLACED\nC\n"


class TestRejections:
    def test_empty_old_string_is_rejected(self) -> None:
        with pytest.raises(PatchError, match="must not be empty"):
            apply_patch(SAMPLE, "", "x")

    def test_no_op_patch_is_rejected(self) -> None:
        with pytest.raises(PatchError, match="identical"):
            apply_patch(SAMPLE, "import os", "import os")

    def test_needle_longer_than_file_does_not_match(self) -> None:
        with pytest.raises(PatchError):
            apply_patch("one line\n", "a\nb\nc\nd\ne\n", "x")


class TestDiff:
    def test_diff_shows_the_change(self) -> None:
        result = apply_patch(SAMPLE, "    return 1", "    return 11")
        assert "-    return 1" in result.diff
        assert "+    return 11" in result.diff
        assert "a/file" in result.diff

    def test_identical_text_produces_no_diff(self) -> None:
        assert unified_diff("same\n", "same\n") == ""


class TestFindMatch:
    def test_reports_strategy_and_count(self) -> None:
        span, strategy, count = find_match("a\nb\nc\n", "b")
        assert (span.start, span.end) == (2, 3), "character offsets into the original text"
        assert strategy is Strategy.EXACT
        assert count == 1

    def test_counts_multiple_candidates(self) -> None:
        _, _, count = find_match("b\nx\nb\n", "b")
        assert count == 2


class TestUnicodeAndEdgeCases:
    def test_unicode_content_is_preserved(self) -> None:
        text = "greeting = 'héllo wörld'\nemoji = '🎉'\n"
        result = apply_patch(text, "greeting = 'héllo wörld'", "greeting = 'hello'")
        assert "🎉" in result.text
        assert "hello" in result.text

    def test_file_without_a_trailing_newline(self) -> None:
        result = apply_patch("a\nb", "b", "c")
        assert result.text == "a\nc"

    def test_replacement_spanning_the_whole_file(self) -> None:
        result = apply_patch("a\nb\n", "a\nb", "x\ny")
        assert result.text == "x\ny\n"

    def test_regex_metacharacters_are_literal(self) -> None:
        """old_string is text, never a pattern."""
        text = "value = data[.*]\n"
        result = apply_patch(text, "data[.*]", "data[0]")
        assert result.text == "value = data[0]\n"


class TestBatchEdits:
    """Several edits to one file in one call — atomically.

    Round trips are ~99% of an agent turn's wall-clock, so N patch calls where one
    would do is the costliest habit a tool schema can teach. The batch keeps the
    single edit's whole contract: any failure leaves the file byte-identical.
    """

    def _context(self, tmp_path):
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext

        return ToolContext(
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
        )

    async def _run(self, tmp_path, **arguments):
        from ramp.tool.builtin.patch import PatchTool

        tool = PatchTool()
        return await tool.run(tool.input_model(path="f.py", **arguments), self._context(tmp_path))

    async def test_three_edits_apply_in_one_call(self, tmp_path) -> None:
        (tmp_path / "f.py").write_text("a = 1\nb = 2\nc = 3\n")
        result = await self._run(
            tmp_path,
            edits=[
                {"old_string": "a = 1", "new_string": "a = 10"},
                {"old_string": "b = 2", "new_string": "b = 20"},
                {"old_string": "c = 3", "new_string": "c = 30"},
            ],
        )
        assert "3 replacements across 3 edits" in result.content
        assert (tmp_path / "f.py").read_text() == "a = 10\nb = 20\nc = 30\n"

    async def test_a_failing_middle_edit_leaves_the_file_byte_identical(self, tmp_path) -> None:
        """The batch extends invariant 3, not weakens it: edit 2 of 3 failing must
        not leave edit 1 applied."""
        from ramp.error.types import ToolError

        before = "a = 1\nb = 2\n"
        (tmp_path / "f.py").write_text(before)
        with pytest.raises(ToolError, match="edit 2 of 3; nothing was applied"):
            await self._run(
                tmp_path,
                edits=[
                    {"old_string": "a = 1", "new_string": "a = 10"},
                    {"old_string": "NOT PRESENT", "new_string": "x"},
                    {"old_string": "b = 2", "new_string": "b = 20"},
                ],
            )
        assert (tmp_path / "f.py").read_text() == before

    async def test_later_edits_see_earlier_results(self, tmp_path) -> None:
        """Edits apply in order to the evolving text — a rename then a use of the
        renamed text in one call."""
        (tmp_path / "f.py").write_text("def old_name():\n    return old_name\n")
        await self._run(
            tmp_path,
            edits=[
                {"old_string": "def old_name():", "new_string": "def new_name():"},
                {"old_string": "return old_name", "new_string": "return new_name"},
            ],
        )
        text = (tmp_path / "f.py").read_text()
        assert "old_name" not in text

    async def test_single_edit_form_still_works(self, tmp_path) -> None:
        (tmp_path / "f.py").write_text("x = 1\n")
        result = await self._run(tmp_path, old_string="x = 1", new_string="x = 2")
        assert "1 replacement" in result.content
        assert (tmp_path / "f.py").read_text() == "x = 2\n"

    async def test_both_forms_at_once_is_refused(self, tmp_path) -> None:
        from ramp.error.types import ToolError

        (tmp_path / "f.py").write_text("x = 1\n")
        with pytest.raises(ToolError, match="not both"):
            await self._run(
                tmp_path,
                old_string="x = 1",
                new_string="x = 2",
                edits=[{"old_string": "x = 1", "new_string": "x = 3"}],
            )

    async def test_neither_form_is_refused(self, tmp_path) -> None:
        from ramp.error.types import ToolError

        (tmp_path / "f.py").write_text("x = 1\n")
        with pytest.raises(ToolError, match="old_string is required"):
            await self._run(tmp_path)


class TestTheHintWhenNothingMatches:
    """A miss should cost a correction, not a re-read.

    `old_string was not found in the file` was the single largest source of
    `invalid_arguments` in the store -- 114 of them, all before the hint existed. What
    the model went back for on every one was "what does that region actually say", and
    that text was in this process's memory the whole time.

    Replaying those 118 misses against the file each model had actually read showed the
    first version of the hint was the wrong size and often the wrong place: the text
    being replaced was longer than the three lines quoted 87 times out of 97, so the
    model still had to re-read. The numbers below are what that replay now reports.
    """

    FILE = (
        "import os\n"
        "\n"
        "def load(path):\n"
        "    with open(path) as handle:\n"
        "        data = handle.read()\n"
        "    return data.strip()\n"
        "\n"
        "def save(path, text):\n"
        "    with open(path, 'w') as handle:\n"
        "        handle.write(text)\n"
    )

    def _refusal(self, needle: str) -> str:
        from ramp.file.patch import PatchError, find_match

        with pytest.raises(PatchError) as caught:
            find_match(self.FILE, needle)
        return str(caught.value)

    def test_the_window_is_as_long_as_the_text_being_replaced(self) -> None:
        """The whole point: the model can copy the answer out of the refusal. A window
        shorter than the needle sends it back to `read_file`, which is the round trip
        the hint exists to remove."""
        needle = (
            "def load(path):\n"
            "    with open(path) as f:\n"
            "        data = f.read()\n"
            "    return data.strip()\n"
        )
        text = self._refusal(needle)
        quoted = [line for line in text.splitlines() if line[:1].isdigit()]
        assert len(quoted) >= len(needle.strip().splitlines())
        assert "    with open(path) as handle:" in text, "the real line is quoted verbatim"

    def test_it_names_the_lines_that_differ(self) -> None:
        needle = "def load(path):\n    with open(path) as f:\n        data = f.read()\n    return data.strip()\n"
        text = self._refusal(needle)
        assert "What differs" in text
        assert "as f:" in text and "as handle:" in text

    def test_it_points_at_the_right_region(self) -> None:
        """Two similar functions; the hint must land on the one the needle resembles."""
        needle = "def save(path, text):\n    with open(path, 'w') as f:\n        f.write(text)\n"
        text = self._refusal(needle)
        assert "handle.write(text)" in text
        # The two lines of margin may reach back into `load`'s last line, which is the
        # margin doing its job; what must not appear is `load`'s body.
        assert "handle.read()" not in text, "it landed on `load`, which is not what was asked for"

    def test_nothing_resembling_it_gets_no_region(self) -> None:
        """A hint invented out of an unrelated region is worse than none: it reads as
        the answer."""
        text = self._refusal("wibble = frobnicate(quux, zort)\n")
        assert "copy from here" not in text
        assert "Copy the text you want to replace exactly" in text

    def test_the_advice_is_not_stated_twice(self) -> None:
        """It was written at two call sites and the copies had already drifted -- both
        still said "read the file again", which is what the region replaces."""
        text = self._refusal("def load(path):\n    with open(path) as f:\n")
        assert text.count("Copy the text") == 1
        assert "read the file again" not in text.lower()

    def test_the_hint_is_bounded(self) -> None:
        """It rides in every later request until compaction, so the cap has to hold on a
        needle that asks for half the file."""
        from ramp.file.patch import HINT_MAX_CHARS, PatchError, find_match

        body = "\n".join(f"    step_{n} = compute({n})" for n in range(400))
        needle = "\n".join(f"    step_{n} = compute({n + 1})" for n in range(400))
        with pytest.raises(PatchError) as caught:
            find_match(body, needle)
        assert len(str(caught.value)) < HINT_MAX_CHARS + 200

    def test_a_file_of_near_identical_lines_still_gets_a_region(self) -> None:
        """The common-word pruning that makes this fast once turned the hint off
        entirely here: every token was on most lines, so nothing scored."""
        body = "\n".join(f"def function_{n}(a, b):  # line {n}" for n in range(2000))
        text = self._refusal_in(body, "def function_400(a, b, c):  # line 400\n")
        assert "function_400" in text

    def _refusal_in(self, body: str, needle: str) -> str:
        from ramp.file.patch import PatchError, find_match

        with pytest.raises(PatchError) as caught:
            find_match(body, needle)
        return str(caught.value)
