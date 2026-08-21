"""The gate that would have caught `_release` copied into four modules.

`deadcode.py` finds symbols nothing references; it cannot find the same logic written
twice. This repo has that failure on record, and had a live instance when the gate was
written: `GIT_TIMEOUT` defined three times with two different values.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "duplication.py"


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
        cwd=ROOT, check=False,
    )


class TestTheGateIsClean:
    def test_the_package_has_no_cross_file_duplication(self) -> None:
        result = run()
        assert result.returncode == 0, result.stdout


class TestItFindsWhatItIsFor:
    def test_a_copied_function_is_reported(self, tmp_path: Path) -> None:
        from scripts.duplication import find_duplicate_functions

        body = (
            "def {name}(root, flag):\n"
            "    total = 0\n"
            "    for item in root:\n"
            "        if item > flag:\n"
            "            total += item * 2\n"
            "        else:\n"
            "            total -= item\n"
            "    if total < 0:\n"
            "        raise ValueError(total)\n"
            "    return total\n"
        )
        (tmp_path / "a.py").write_text(body.format(name="tally"), encoding="utf-8")
        (tmp_path / "b.py").write_text(body.format(name="sum_up"), encoding="utf-8")

        found = find_duplicate_functions([tmp_path / "a.py", tmp_path / "b.py"], 10)

        assert len(found) == 1
        [(sites)] = found.values()
        assert {name for _, _, name in sites} == {"tally", "sum_up"}

    def test_renaming_does_not_hide_a_copy(self, tmp_path: Path) -> None:
        """Shape, not text: identifiers and literals are elided, so a reworded copy
        still collides."""
        from scripts.duplication import find_duplicate_functions

        (tmp_path / "a.py").write_text(
            "def parse(text):\n"
            "    out = []\n"
            "    for line in text.split('\\n'):\n"
            "        if line.startswith('#'):\n"
            "            continue\n"
            "        out.append(line.strip())\n"
            "    return out\n",
            encoding="utf-8",
        )
        (tmp_path / "b.py").write_text(
            "def scan(blob):\n"
            "    rows = []\n"
            "    for entry in blob.split(';'):\n"
            "        if entry.startswith('!'):\n"
            "            continue\n"
            "        rows.append(entry.upper())\n"
            "    return rows\n",
            encoding="utf-8",
        )

        assert find_duplicate_functions([tmp_path / "a.py", tmp_path / "b.py"], 10)

    def test_a_trivial_constructor_is_not_a_duplicate(self, tmp_path: Path) -> None:
        """That shape is identical in every codebase and carries no logic."""
        from scripts.duplication import find_duplicate_functions

        for name in ("a.py", "b.py"):
            (tmp_path / name).write_text(
                "class C:\n"
                "    def __init__(self, one, two, three) -> None:\n"
                "        self.one = one\n"
                "        self.two = two\n"
                "        self.three = three\n"
                "        self.extra = {}\n",
                encoding="utf-8",
            )

        assert find_duplicate_functions([tmp_path / "a.py", tmp_path / "b.py"], 5) == {}

    def test_the_same_function_in_one_file_is_not_cross_file(self, tmp_path: Path) -> None:
        from scripts.duplication import find_duplicate_functions

        (tmp_path / "a.py").write_text(
            "def one(x):\n    for i in x:\n        if i:\n            print(i, i, i)\n"
            "def two(x):\n    for i in x:\n        if i:\n            print(i, i, i)\n",
            encoding="utf-8",
        )
        assert find_duplicate_functions([tmp_path / "a.py"], 5) == {}


class TestTheConstantHeuristic:
    def test_a_subject_named_constant_in_two_files_is_reported(self, tmp_path: Path) -> None:
        from scripts.duplication import find_duplicate_constants

        (tmp_path / "a.py").write_text("GIT_TIMEOUT = 60.0\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("GIT_TIMEOUT = 30.0\n", encoding="utf-8")

        found = find_duplicate_constants([tmp_path / "a.py", tmp_path / "b.py"])
        assert "GIT_TIMEOUT" in found

    def test_a_generic_name_is_module_local_by_convention(self, tmp_path: Path) -> None:
        """`DEFAULT_TIMEOUT` in two unrelated modules is two subjects sharing a word.
        Reporting it teaches a reader to skim the output."""
        from scripts.duplication import find_duplicate_constants

        (tmp_path / "a.py").write_text("DEFAULT_TIMEOUT = 30.0\nMAX_ROWS = 5\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("DEFAULT_TIMEOUT = 120.0\nMAX_ROWS = 9\n", encoding="utf-8")

        assert find_duplicate_constants([tmp_path / "a.py", tmp_path / "b.py"]) == {}

    def test_a_deliberate_duplicate_needs_a_recorded_reason(self) -> None:
        from scripts.duplication import ALLOWED

        assert all(reason.strip() for reason in ALLOWED.values()), (
            "an unexplained ALLOWED entry is indistinguishable from one nobody fixed"
        )
