"""File writing with syntax validation (ARCH.md §6).

Validation runs after **both** write and patch. The previous implementation validated
only on write, so the tool most likely to produce broken syntax -- the fuzzy patcher --
was the one that never checked.

Validation is advisory: the write still happens and the warning goes back to the model
as part of the result. Refusing the write would strand the agent mid-refactor with no
way to reach a valid state, since an intermediate step is often legitimately broken.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml

from ramp.util.fs import TextForm, atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class SyntaxIssue:
    language: str
    message: str
    line: int | None = None

    def describe(self) -> str:
        where = f" at line {self.line}" if self.line else ""
        return f"{self.language} syntax error{where}: {self.message}"


def validate_syntax(path: Path, text: str) -> SyntaxIssue | None:
    """Check ``text`` against the syntax implied by ``path``'s extension."""
    suffix = path.suffix.lower()

    if suffix == ".py":
        try:
            ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            return SyntaxIssue("Python", exc.msg or str(exc), exc.lineno)
        return None

    if suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return SyntaxIssue("JSON", exc.msg, exc.lineno)
        return None

    if suffix in (".yaml", ".yml"):
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as exc:
            line = getattr(getattr(exc, "problem_mark", None), "line", None)
            return SyntaxIssue("YAML", str(exc).split("\n")[0], line + 1 if line else None)
        return None

    if suffix == ".toml":
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return SyntaxIssue("TOML", str(exc))
        return None

    if suffix in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
        return _validate_with_node(path, text)

    return None


def _validate_with_node(path: Path, text: str) -> SyntaxIssue | None:
    """Best-effort JS check via ``node --check``. Silent when node is absent.

    Only plain JS is checked: ``node --check`` does not understand TypeScript or JSX
    and would report false errors on valid code.

    The text goes in on stdin, and stdin is CommonJS unless told otherwise -- so every
    ES module failed on its first ``import``, and the message kept was stderr's last
    line, Node's version banner. All 104 JavaScript warnings in one machine's log read
    "syntax error: Node.js v24.18.0", on files ``node --check <file>`` passes; the
    model was shown it 25 times in one session. The module type is now the file's own
    (`_is_module`), and the message is the error and its line.
    """
    if path.suffix.lower() not in (".js", ".mjs", ".cjs"):
        return None

    command = ["node", "--check"]
    if _is_module(path):
        command.append("--input-type=module")
    try:
        proc = subprocess.run(
            [*command, "-"],
            input=text,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None

    if proc.returncode == 0:
        return None
    return _node_issue(proc.stderr or "")


_NODE_WHERE = re.compile(r"^\[stdin\]:(\d+)\s*$", re.M)
_NODE_ERROR = re.compile(r"^(\w*Error): (.+)$", re.M)


def _node_issue(stderr: str) -> SyntaxIssue:
    """The error and its line out of ``node --check`` stderr: ``[stdin]:N``, the source
    line and a caret, ``SyntaxError: ...``, a stack, and Node's version banner last."""
    where = _NODE_WHERE.search(stderr)
    error = _NODE_ERROR.search(stderr)
    message = f"{error.group(1)}: {error.group(2).strip()}" if error else "invalid syntax"
    return SyntaxIssue("JavaScript", message, int(where.group(1)) if where else None)


def _is_module(path: Path) -> bool:
    """Whether Node runs ``path`` as an ES module: ``.mjs`` always, ``.cjs`` never, and a
    ``.js`` when the nearest ``package.json`` says ``"type": "module"``."""
    suffix = path.suffix.lower()
    if suffix in (".mjs", ".cjs"):
        return suffix == ".mjs"
    for directory in path.resolve().parents:
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                return json.loads(manifest.read_text(encoding="utf-8")).get("type") == "module"
            except (OSError, ValueError, AttributeError):
                return False
    return False


@dataclass(slots=True)
class WriteOutcome:
    path: Path
    created: bool
    bytes_written: int
    issue: SyntaxIssue | None = None


def write_text(
    path: Path, text: str, *, form: TextForm | None = None, validate: bool = True
) -> WriteOutcome:
    """Write ``text`` to ``path``, preserving encoding and validating syntax.

    ``form`` carries the file's original BOM and line endings. When absent and the file
    exists, the existing form is detected and reused, so an edit never silently
    rewrites a CRLF file to LF.
    """
    existed = path.exists()

    if form is None and existed:
        form = TextForm.detect(path.read_bytes())
    resolved = form or TextForm()

    issue = validate_syntax(path, text) if validate else None
    data = resolved.encode(text)
    atomic_write_bytes(path, data)

    if issue is not None:
        log.info("wrote %s with a syntax warning: %s", path, issue.describe())

    return WriteOutcome(
        path=path, created=not existed, bytes_written=len(data), issue=issue
    )
