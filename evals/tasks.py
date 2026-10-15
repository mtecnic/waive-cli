"""Eval task corpus.

Each task builds a scratch git repo, hands ramp a prompt, and checks the *result* --
not the transcript. A task passes only if the code is genuinely correct afterwards,
which is the only definition that resists an agent that claims success.

Deliberately small and fast. The point is a regression signal that can be run after
every prompt or loop change, not a benchmark score. Nine tasks. Last full run against
the default local model: 2026-08-29 (see ``evals/results.jsonl``).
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
    #: Multi-turn goal task: re-prompt until this shell command passes (or turns run
    #: out). None = ordinary single-turn task.
    goal_until: str | None = None
    goal_turns: int = 10
    #: Environment gate: return a skip reason when this box cannot run the task
    #: (e.g. no npx). None = always runnable. A skip is reported as a skip, never as
    #: a pass -- a corpus that silently passes what it could not run measures nothing.
    available: Callable[[], str | None] | None = None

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




# --- the tasks that can fail (added 2026-08-27) ------------------------------------
#
# The original four passed 100% on every recorded run -- a smoke test labelled a
# regression signal. These four are sized to discriminate: a different language, a
# refactor wide enough to miss call sites, delegation, and a multi-turn goal run.


def _npx_available() -> str | None:
    import shutil

    if not shutil.which("npx"):
        return "npx not on PATH (node is required)"
    # The check itself compiles with `npx -y -p typescript tsc`, which downloads
    # TypeScript into the npx cache on first use. Prove that path works before the
    # task runs, so a network-less box skips instead of failing the agent for our
    # own tooling gap.
    # Probe with a real compile, not `--version` -- TypeScript 7's npx binary exits
    # non-zero for the version flag while compiling perfectly well.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="ts-probe-") as tmp:
        Path(tmp, "p.ts").write_text("export const n: number = 1;\n", encoding="utf-8")
        try:
            probe = subprocess.run(
                ["npx", "-y", "typescript", "p.ts", "--outDir", "out"],
                cwd=tmp, capture_output=True, timeout=180,
            )
        except subprocess.TimeoutExpired:
            return "typescript unavailable via npx (timeout)"
    return None if probe.returncode == 0 else "typescript unavailable via npx"


FIX_TS_BUILD = Task(
    name="fix_ts_build",
    description="Fix a TypeScript type error spanning two files; first non-Python task.",
    tags=["typescript", "debug"],
    available=_npx_available,
    prompt=(
        "The TypeScript build is broken. Compile with `npx -y typescript` and "
        "fix the code so it compiles AND `node dist/main.js` prints the correct "
        "total. Do not weaken tsconfig or add any `any`/`@ts-ignore`."
    ),
    files={
        "package.json": '{"name": "eval-ts", "private": true}\n',
        "tsconfig.json": (
            '{"compilerOptions": {"strict": true, "outDir": "dist", "rootDir": "src", '
            '"module": "commonjs", "target": "es2020"}, "include": ["src"]}\n'
        ),
        "src/api.ts": (
            "export interface Item { name: string; price: number; quantity: number }\n"
            "\n"
            "export function lineTotal(item: Item): number {\n"
            "  return item.price * item.quantity;\n"
            "}\n"
        ),
        # The caller predates `quantity`: objects miss a required field and the old
        # two-argument call shape is used. Both must be fixed at the call site.
        "src/main.ts": (
            "import { lineTotal, Item } from './api';\n"
            "\n"
            "const cart = [\n"
            "  { name: 'rope', price: 6 },\n"
            "  { name: 'tar', price: 10 },\n"
            "];\n"
            "\n"
            "// rope x2 (12) + tar x3 (30) should total 42\n"
            "const quantities = [2, 3];\n"
            "let total = 0;\n"
            "for (let i = 0; i < cart.length; i++) {\n"
            "  total += lineTotal(cart[i], quantities[i]);\n"
            "}\n"
            "console.log('TOTAL: ' + total);\n"
        ),
    },
    check=lambda root: _check_ts_build(root),
)


def _check_ts_build(root: Path) -> TaskResult:
    try:
        build = subprocess.run(
            ["npx", "-y", "typescript"],
            cwd=root, capture_output=True, text=True, timeout=180,
        )
    except subprocess.TimeoutExpired:
        return TaskResult(False, "tsc timed out")
    if build.returncode != 0:
        return TaskResult(False, f"tsc failed: {(build.stdout + build.stderr)[-400:]}")

    for guard, name in ((r"@ts-ignore", "@ts-ignore"), (r": any", "any")):
        for source in (root / "src").glob("*.ts"):
            if guard in source.read_text(encoding="utf-8"):
                return TaskResult(False, f"weakened the types with {name}")

    try:
        run = subprocess.run(
            ["node", "dist/main.js"], cwd=root, capture_output=True, text=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return TaskResult(False, "node timed out")
    if "TOTAL: 42" not in run.stdout:
        return TaskResult(False, f"wrong output: {run.stdout[-200:]!r}")
    return TaskResult(True)


def _wide_refactor_files() -> dict[str, str]:
    """A 30-file package where `fetch_data` has ~60 call sites -- plus near-misses
    that must NOT change: an unrelated method of the same name, and mentions inside
    strings and comments."""
    files = {
        "pkg/__init__.py": "",
        "pkg/core.py": (
            "def fetch_data(key: str) -> str:\n"
            '    """The symbol under rename."""\n'
            "    return f'data:{key}'\n"
        ),
        # The near-miss: same name, different symbol. Must survive the rename.
        "pkg/client.py": (
            "class Client:\n"
            "    def fetch_data(self, key: str) -> str:  # unrelated method, keep the name\n"
            "        return f'client:{key}'\n"
        ),
        "pkg/notes.py": (
            "# Historical note: fetch_data was once called fetch. The string below is\n"
            "# data, not code, and must not be rewritten.\n"
            "DOC = 'call fetch_data(key) to retrieve an item'\n"
        ),
    }
    for index in range(26):
        calls = "\n".join(
            f"    parts.append(fetch_data('m{index}k{call}'))" for call in range(2)
        )
        files[f"pkg/mod_{index:02d}.py"] = (
            "from pkg.core import fetch_data\n\n\n"
            f"def run_{index:02d}() -> str:\n"
            "    parts = []\n"
            f"{calls}\n"
            "    return '|'.join(parts)\n"
        )
    return files


WIDE_REFACTOR = Task(
    name="wide_refactor",
    description="Rename a symbol with ~60 call sites across 28 files; near-misses must survive.",
    tags=["refactor", "multi-file", "scale"],
    prompt=(
        "Rename the function `fetch_data` in pkg/core.py to `load_data`, updating every "
        "call site in the package. Do NOT touch the unrelated `Client.fetch_data` method "
        "in pkg/client.py, and do not rewrite strings or comments that merely mention "
        "the old name."
    ),
    files=_wide_refactor_files(),
    check=lambda root: _check_wide_refactor(root),
)


def _check_wide_refactor(root: Path) -> TaskResult:
    probe = (
        "import importlib\n"
        "from pkg.core import load_data\n"
        "assert load_data('x') == 'data:x'\n"
        "for i in range(26):\n"
        "    m = importlib.import_module(f'pkg.mod_{i:02d}')\n"
        "    out = getattr(m, f'run_{i:02d}')()\n"
        "    assert out.count('data:') == 2, (i, out)\n"
        "from pkg.client import Client\n"
        "assert Client().fetch_data('y') == 'client:y'\n"
        "import pkg.notes\n"
        "assert 'fetch_data' in pkg.notes.DOC\n"
        "print('PROBE OK')\n"
    )
    try:
        run = subprocess.run(
            ["python3", "-c", probe], cwd=root, capture_output=True, text=True, timeout=60
        )
    except subprocess.TimeoutExpired:
        return TaskResult(False, "probe timed out")
    if "PROBE OK" not in run.stdout:
        return TaskResult(False, f"probe failed: {(run.stdout + run.stderr)[-400:]}")
    if "def fetch_data" not in read(root, "pkg/client.py"):
        return TaskResult(False, "the unrelated Client.fetch_data was renamed")
    return TaskResult(True)


DELEGATE_SURVEY = Task(
    name="delegate_survey",
    description="Find a cross-subsystem inconsistency; prompt directs a delegate fan-out.",
    tags=["delegate", "survey"],
    prompt=(
        "The six subsystems under services/ each carry their own config.py and are "
        "supposed to agree on timeouts. Use the delegate tool to survey them in "
        "parallel, then write ANSWER.md at the repo root naming any subsystem whose "
        "configuration is inconsistent with the others, and what the inconsistency is."
    ),
    files={
        **{
            f"services/{name}/config.py": "TIMEOUT_MS = 5000\nRETRIES = 3\n"
            for name in ("auth", "catalog", "orders", "shipping", "notify")
        },
        "services/billing/config.py": "TIMEOUT_MS = 500\nRETRIES = 3\n",
        "README.md": "Six services; shared conventions live in each services/*/config.py.\n",
    },
    check=lambda root: _check_delegate_survey(root),
)


def _check_delegate_survey(root: Path) -> TaskResult:
    answer = read(root, "ANSWER.md").lower()
    if not answer:
        return TaskResult(False, "no ANSWER.md written")
    if "billing" not in answer:
        return TaskResult(False, "answer does not name the inconsistent subsystem")
    if "500" not in answer and "timeout" not in answer:
        return TaskResult(False, "answer does not name the inconsistency itself")
    return TaskResult(True)


# The same survey with the directive sentence removed. DELEGATE_SURVEY measures
# compliance ("use the delegate tool" is in the prompt); this measures the actual
# goal -- delegation as the *default* -- and the regression signal is turns/tokens
# against the directed twin, recorded per attempt in results.jsonl.
UNDIRECTED_SURVEY = Task(
    name="undirected_survey",
    description="The delegate_survey task without the directive; default behaviour decides.",
    tags=["delegate", "survey", "steering"],
    prompt=(
        "The six subsystems under services/ each carry their own config.py and are "
        "supposed to agree on timeouts. Write ANSWER.md at the repo root naming any "
        "subsystem whose configuration is inconsistent with the others, and what the "
        "inconsistency is."
    ),
    files=dict(DELEGATE_SURVEY.files),
    check=lambda root: _check_delegate_survey(root),
)


_MATRIX_TESTS = "\n".join(
    [
        "from matrix import Matrix",
        "",
        "def m():",
        "    return Matrix([[1, 2], [3, 4]])",
        "",
        "def test_rows(): assert m().rows == 2",
        "def test_cols(): assert m().cols == 2",
        "def test_get(): assert m().get(1, 0) == 3",
        "def test_set():",
        "    a = m(); a.set(0, 1, 9); assert a.get(0, 1) == 9",
        "def test_add(): assert (m() + m()).get(1, 1) == 8",
        "def test_scale(): assert m().scale(3).get(0, 0) == 3",
        "def test_transpose(): assert m().transpose().get(0, 1) == 3",
        "def test_identity(): assert Matrix.identity(2).get(0, 0) == 1",
        "def test_identity_off_diagonal(): assert Matrix.identity(2).get(0, 1) == 0",
        "def test_mul(): assert (m() @ Matrix.identity(2)).get(1, 0) == 3",
        "def test_eq(): assert m() == m()",
        "def test_trace(): assert m().trace() == 5",
    ]
)

GOAL_ENDURANCE = Task(
    name="goal_endurance",
    description="Multi-turn goal run: implement a class until 12 tests pass.",
    tags=["goal", "long-horizon"],
    goal_until="python3 -m pytest -q",
    goal_turns=10,
    prompt=(
        "Implement every unimplemented method of the Matrix class in matrix.py until "
        "the whole test suite passes. Work incrementally and run the tests as you go."
    ),
    files={
        "matrix.py": (
            "class Matrix:\n"
            "    def __init__(self, data):\n"
            "        self.data = [list(row) for row in data]\n"
            "\n"
            "    # Every method below is unimplemented on purpose.\n"
            + "".join(
                f"    def {sig}:\n        raise NotImplementedError\n\n"
                for sig in (
                    "rows(self)", "cols(self)", "get(self, r, c)", "set(self, r, c, v)",
                    "__add__(self, other)", "scale(self, k)", "transpose(self)",
                    "__matmul__(self, other)", "__eq__(self, other)", "trace(self)",
                )
            )
            + "    @staticmethod\n"
            "    def identity(n):\n"
            "        raise NotImplementedError\n"
        ),
        "test_matrix.py": _MATRIX_TESTS + "\n",
    },
    check=_check_tests_pass,
)


ALL_TASKS: list[Task] = [
    ADD_FLAG,
    FIX_FAILING_TEST,
    SEARCH_AND_EDIT,
    CREATE_FROM_SCRATCH,
    FIX_TS_BUILD,
    WIDE_REFACTOR,
    DELEGATE_SURVEY,
    UNDIRECTED_SURVEY,
    GOAL_ENDURANCE,
]
