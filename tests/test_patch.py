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
