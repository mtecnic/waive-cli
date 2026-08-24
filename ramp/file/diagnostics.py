"""Static diagnostics beyond syntax (the largest capability gap in ARCH.md).

``write.py`` validates that a file *parses*. That catches a broken paren and nothing
else: a rename that breaks a caller's types, an import that does not resolve, a call
with the wrong arity are all invisible until a test happens to fail. Cursor and Claude
Code lean on a language server for exactly this.

A full LSP client is not needed to close most of the gap. Running the checkers a
project already has -- and that a developer would run anyway -- gets structured
file:line:message results back into the loop, which is what the agent actually needs.

Checkers are auto-detected and skipped silently when absent, so this degrades to a
no-op rather than an error on a project that has none.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

DEFAULT_TIMEOUT = 120.0


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(slots=True)
class Diagnostic:
    file: str
    line: int
    message: str
    severity: Severity = Severity.ERROR
    column: int | None = None
    code: str | None = None
    checker: str = ""

    def render(self) -> str:
        where = f"{self.file}:{self.line}"
        if self.column:
            where += f":{self.column}"
        code = f" [{self.code}]" if self.code else ""
        return f"{where}: {self.severity.value}: {self.message}{code}"


@dataclass(slots=True)
class CheckerSpec:
    """How to run one checker and read its output."""

    name: str
    executable: str
    args: list[str]
    parse: str  # which parser to use
    languages: tuple[str, ...]
    # Some checkers exit non-zero merely because they found problems.
    ok_returncodes: tuple[int, ...] = (0, 1)


# Ordered by usefulness. All are optional.
CHECKERS: list[CheckerSpec] = [
    CheckerSpec(
        name="ruff",
        executable="ruff",
        args=["check", "--output-format", "json", "--"],
        parse="ruff",
        languages=(".py",),
    ),
    CheckerSpec(
        name="mypy",
        executable="mypy",
        args=["--no-error-summary", "--no-color-output", "--show-column-numbers", "--"],
        parse="line",
        languages=(".py",),
        ok_returncodes=(0, 1, 2),
    ),
    CheckerSpec(
        name="pyright",
        executable="pyright",
        args=["--outputjson", "--"],
        parse="pyright",
        languages=(".py",),
    ),
    CheckerSpec(
        name="tsc",
        executable="tsc",
        args=["--noEmit", "--pretty", "false"],
        parse="tsc",
        languages=(".ts", ".tsx"),
    ),
]

_LINE_PATTERN = re.compile(
    r"^(?P<file>[^:]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*"
    r"(?P<severity>error|warning|note|info):\s*(?P<message>.*?)"
    r"(?:\s+\[(?P<code>[\w-]+)\])?$"
)

_TSC_PATTERN = re.compile(
    r"^(?P<file>[^(]+)\((?P<line>\d+),(?P<col>\d+)\):\s*"
    r"(?P<severity>error|warning)\s+(?P<code>TS\d+):\s*(?P<message>.*)$"
)


# Where a project keeps its own tools. Searched before PATH, because a project's
# mypy runs with the project's config and plugins -- and because ramp is typically
# installed as an isolated tool, so PATH alone finds nothing.
LOCAL_BIN_DIRS = (".venv/bin", "venv/bin", ".venv/Scripts", "node_modules/.bin")


def find_executable(name: str, root: Path | None = None) -> str | None:
    """Locate a checker, preferring the project's own copy over a global one."""
    if root is not None:
        for relative in LOCAL_BIN_DIRS:
            candidate = root / relative / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return shutil.which(name)


def available_checkers(
    languages: set[str] | None = None, root: Path | None = None
) -> list[CheckerSpec]:
    """Checkers reachable from ``root``, optionally filtered by file extension."""
    found = []
    for spec in CHECKERS:
        if languages is not None and not (set(spec.languages) & languages):
            continue
        if find_executable(spec.executable, root) is not None:
            found.append(spec)
    return found


@dataclass(slots=True)
class DiagnosticsReport:
    diagnostics: list[Diagnostic] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity is Severity.ERROR]

    def render(self, limit: int = 50) -> str:
        if not self.ran:
            return (
                "[no checkers available. Install ruff, mypy, pyright or tsc -- either "
                "in the project's .venv or on PATH -- to enable static diagnostics.]"
            )

        lines: list[str] = []
        if not self.diagnostics:
            lines.append(f"No problems found ({', '.join(self.ran)}).")
        else:
            by_severity = sorted(
                self.diagnostics,
                key=lambda d: (d.severity is not Severity.ERROR, d.file, d.line),
            )
            shown = by_severity[:limit]
            lines.extend(f"{d.checker}: {d.render()}" for d in shown)
            if len(by_severity) > limit:
                lines.append(f"\n[{len(by_severity) - limit} more not shown]")
            lines.append(
                f"\n{len(self.errors)} error(s), "
                f"{len(self.diagnostics) - len(self.errors)} warning(s) "
                f"from {', '.join(self.ran)}."
            )

        for name, reason in self.failed.items():
            lines.append(f"[{name} could not run: {reason}]")
        return "\n".join(lines)


async def run_diagnostics(
    root: Path,
    paths: list[str] | None = None,
    *,
    checkers: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> DiagnosticsReport:
    """Run every applicable checker over ``paths`` (or the whole project)."""
    targets = paths or ["."]
    languages = {Path(p).suffix for p in targets if Path(p).suffix} or None

    specs = available_checkers(languages, root)
    if checkers is not None:
        wanted = set(checkers)
        specs = [s for s in specs if s.name in wanted]

    report = DiagnosticsReport()
    runnable = []
    for spec in CHECKERS:
        if spec not in specs:
            if checkers is None or spec.name in (checkers or []):
                report.skipped.append(spec.name)
            continue
        runnable.append(spec)

    # Concurrently: ruff, mypy, pyright and tsc are independent subprocesses over the
    # same targets, so running them in sequence made the wall time their sum rather than
    # their maximum. On a real project mypy or tsc alone is 5-30 seconds, and this is
    # called after every edit. Each checker already owns its own timeout.
    settled = await asyncio.gather(
        *(_run_checker(spec, root, targets, timeout) for spec in runnable),
        return_exceptions=True,
    )
    for spec, outcome in zip(runnable, settled, strict=True):
        if isinstance(outcome, BaseException):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            report.failed[spec.name] = str(outcome)[:200]
            continue
        report.ran.append(spec.name)
        report.diagnostics.extend(outcome)

    return report


async def _run_checker(
    spec: CheckerSpec,
    root: Path,
    targets: list[str],
    timeout: float,
) -> list[Diagnostic]:
    executable = find_executable(spec.executable, root) or spec.executable
    args = [executable, *spec.args]
    if spec.name != "tsc":  # tsc reads tsconfig and rejects file arguments with it
        args.extend(targets)

    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise TimeoutError(f"{spec.name} timed out after {timeout:.0f}s") from None

        if process.returncode not in spec.ok_returncodes:
            detail = stderr.decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(detail or f"exit code {process.returncode}")
    finally:
        release(process)

    text = stdout.decode("utf-8", "replace")
    parser = {
        "ruff": _parse_ruff,
        "pyright": _parse_pyright,
        "tsc": _parse_tsc,
        "line": _parse_lines,
    }[spec.parse]
    return parser(text, spec.name, root)


def _parse_ruff(text: str, checker: str, root: Path) -> list[Diagnostic]:
    try:
        payload = json.loads(text or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []

    found = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        location = item.get("location") or {}
        found.append(
            Diagnostic(
                file=_relative(item.get("filename", ""), root),
                line=int(location.get("row") or 0),
                column=location.get("column"),
                message=str(item.get("message", "")),
                code=item.get("code"),
                severity=Severity.WARNING,  # ruff findings are lint, not type errors
                checker=checker,
            )
        )
    return found


def _parse_pyright(text: str, checker: str, root: Path) -> list[Diagnostic]:
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError:
        return []

    found = []
    for item in payload.get("generalDiagnostics", []):
        if not isinstance(item, dict):
            continue
        start = (item.get("range") or {}).get("start") or {}
        found.append(
            Diagnostic(
                file=_relative(item.get("file", ""), root),
                line=int(start.get("line", 0)) + 1,  # pyright is 0-indexed
                column=int(start.get("character", 0)) + 1,
                message=str(item.get("message", "")).split("\n")[0],
                code=item.get("rule"),
                severity=Severity(item.get("severity", "error"))
                if item.get("severity") in {"error", "warning", "info"}
                else Severity.ERROR,
                checker=checker,
            )
        )
    return found


def _parse_tsc(text: str, checker: str, root: Path) -> list[Diagnostic]:
    found = []
    for line in text.splitlines():
        match = _TSC_PATTERN.match(line.strip())
        if match is None:
            continue
        found.append(
            Diagnostic(
                file=_relative(match["file"], root),
                line=int(match["line"]),
                column=int(match["col"]),
                message=match["message"],
                code=match["code"],
                severity=Severity(match["severity"]),
                checker=checker,
            )
        )
    return found


def _parse_lines(text: str, checker: str, root: Path) -> list[Diagnostic]:
    """The `file:line:col: severity: message [code]` form mypy and friends emit."""
    found = []
    for line in text.splitlines():
        match = _LINE_PATTERN.match(line.strip())
        if match is None:
            continue
        severity = match["severity"]
        found.append(
            Diagnostic(
                file=_relative(match["file"], root),
                line=int(match["line"]),
                column=int(match["col"]) if match["col"] else None,
                message=match["message"],
                code=match["code"],
                severity=Severity.ERROR
                if severity == "error"
                else Severity.WARNING
                if severity == "warning"
                else Severity.INFO,
                checker=checker,
            )
        )
    return found


def _relative(path: str, root: Path) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except (ValueError, OSError):
        return path
