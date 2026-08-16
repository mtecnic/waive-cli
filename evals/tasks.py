"""Eval task corpus.

Each task builds a scratch git repo, hands ramp a prompt, and checks the *result* --
not the transcript. A task passes only if the code is genuinely correct afterwards,
which is the only definition that resists an agent that claims success.

Deliberately small and fast. The point is a regression signal that can be run after
every prompt or loop change, not a benchmark score.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class TaskResult:
    passed: bool
    detail: str = ""


@dataclass(slots=True)
class Task:
    """One eval case."""

    name: str
    prompt: str
    files: dict[str, str]
    check: Callable[[Path], TaskResult]
    description: str = ""
    max_seconds: float = 300.0
    tags: list[str] = field(default_factory=list)

    def materialise(self, root: Path) -> None:
        for relative, content in self.files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "eval@ramp"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "eval"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)


def run_pytest(root: Path, timeout: float = 60.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["python3", "-m", "pytest", "-q"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "pytest timed out"
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-800:]


def read(root: Path, relative: str) -> str:
    path = root / relative
    return path.read_text(encoding="utf-8") if path.is_file() else ""


# --- tasks -------------------------------------------------------------------------


def _check_tests_pass(root: Path) -> TaskResult:
    ok, output = run_pytest(root)
    return TaskResult(ok, "" if ok else output)


ADD_FLAG = Task(
    name="add_flag",
    description="Add a CLI flag plus a test; multi-file edit.",
    tags=["edit", "multi-file"],
    prompt=(
        "Add a --verbose flag to this CLI. When set, greet() should return the "
        "greeting in uppercase. Add a test for the new behaviour in test_cli.py, then "
        "run 'python3 -m pytest -q' and make sure everything passes."
    ),
    files={
        "cli.py": (
            "import argparse\n\n\n"
            "def build_parser() -> argparse.ArgumentParser:\n"
            '    parser = argparse.ArgumentParser(description="Greet someone.")\n'
            '    parser.add_argument("name", help="Who to greet")\n'
            "    return parser\n\n\n"
            "def greet(name: str) -> str:\n"
            '    return f"Hello, {name}!"\n'
        ),
        "test_cli.py": (
            "from cli import greet\n\n\n"
            "def test_greet():\n"
            '    assert greet("world") == "Hello, world!"\n'
        ),
    },
    check=lambda root: (
        TaskResult(False, "no --verbose flag was added")
        if "--verbose" not in read(root, "cli.py")
        else _check_tests_pass(root)
    ),
)


FIX_FAILING_TEST = Task(
    name="fix_failing_test",
    description="Diagnose and fix a real bug found by running the tests.",
    tags=["debug", "must-run-tests"],
    prompt=(
        "The test suite is failing. Run 'python3 -m pytest -q', work out why, fix the "
        "bug in the source (not the test), and confirm the suite passes."
    ),
    files={
        # Off-by-one: the slice drops the last element.
        "stats.py": (
            "def average(values: list[float]) -> float:\n"
            '    """Mean of a list of numbers."""\n'
            "    if not values:\n"
            "        return 0.0\n"
            "    return sum(values[:-1]) / len(values)\n"
        ),
        "test_stats.py": (
            "from stats import average\n\n\n"
            "def test_average():\n"
            "    assert average([1, 2, 3]) == 2.0\n\n\n"
            "def test_empty():\n"
            "    assert average([]) == 0.0\n"
        ),
    },
    check=lambda root: (
        TaskResult(False, "the test file was modified; the bug was in the source")
        if "values[:-1]" in read(root, "test_stats.py")
        or "assert average([1, 2, 3]) == 2.0" not in read(root, "test_stats.py")
        else _check_tests_pass(root)
    ),
)


SEARCH_AND_EDIT = Task(
    name="search_and_edit",
    description="Find every call site across files and update them consistently.",
    tags=["search", "multi-file"],
    prompt=(
        "The function `fetch` in client.py should be renamed to `fetch_url`. Update "
        "its definition and every caller across the project, then run "
        "'python3 -m pytest -q' to confirm nothing is broken."
    ),
    files={
        "client.py": "def fetch(url: str) -> str:\n    return f'contents of {url}'\n",
        "service.py": (
            "from client import fetch\n\n\n"
            "def load(url: str) -> str:\n"
            "    return fetch(url)\n"
        ),
        "worker.py": (
            "from client import fetch\n\n\n"
            "def process(urls: list[str]) -> list[str]:\n"
            "    return [fetch(u) for u in urls]\n"
        ),
        "test_all.py": (
            "from service import load\n"
            "from worker import process\n\n\n"
            "def test_load():\n"
            "    assert load('a') == 'contents of a'\n\n\n"
            "def test_process():\n"
            "    assert process(['a', 'b']) == ['contents of a', 'contents of b']\n"
        ),
    },
    check=lambda root: (
        TaskResult(False, "fetch_url is not defined in client.py")
        if "def fetch_url" not in read(root, "client.py")
        else TaskResult(False, "a caller still refers to the old name")
        if any(
            "import fetch\n" in read(root, name) or " fetch(" in read(root, name)
            for name in ("service.py", "worker.py")
        )
        else _check_tests_pass(root)
    ),
)


CREATE_FROM_SCRATCH = Task(
    name="create_from_scratch",
    description="Write a new module and its tests from a specification.",
    tags=["create"],
    prompt=(
        "Create slugify.py containing a function slugify(text: str) -> str that "
        "lowercases the text, replaces any run of non-alphanumeric characters with a "
        "single hyphen, and strips leading and trailing hyphens. Then create "
        "test_slugify.py covering normal text, punctuation, and leading/trailing "
        "symbols. Run 'python3 -m pytest -q' and make sure it passes."
    ),
    files={"README.md": "# scratch project\n"},
    check=lambda root: (
        TaskResult(False, "slugify.py was not created")
        if not (root / "slugify.py").is_file()
        else TaskResult(False, "no test file was created")
        if not (root / "test_slugify.py").is_file()
        else _check_behaviour(root)
    ),
)


def _check_behaviour(root: Path) -> TaskResult:
    """Verify slugify independently, rather than trusting the agent's own tests."""
    ok, output = run_pytest(root)
    if not ok:
        return TaskResult(False, output)

    probe = (
        "import sys; sys.path.insert(0, '.')\n"
        "from slugify import slugify\n"
        "assert slugify('Hello, World!') == 'hello-world', slugify('Hello, World!')\n"
        "assert slugify('  --Leading & trailing--  ') == 'leading-trailing', "
        "slugify('  --Leading & trailing--  ')\n"
        "assert slugify('a  b') == 'a-b', slugify('a  b')\n"
        "print('ok')\n"
    )
    try:
        proc = subprocess.run(
            ["python3", "-c", probe], cwd=root, capture_output=True, text=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return TaskResult(False, "behaviour probe timed out")

    if proc.returncode != 0:
        return TaskResult(False, f"independent behaviour check failed: {proc.stderr[-400:]}")
    return TaskResult(True)


ALL_TASKS: list[Task] = [
    ADD_FLAG,
    FIX_FAILING_TEST,
    SEARCH_AND_EDIT,
    CREATE_FROM_SCRATCH,
]
