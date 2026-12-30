"""A ranked map of the repository's code, for the frozen system prompt.

The workspace snapshot shows a two-level tree and nothing inside a file, so a model's
first several steps in an unfamiliar repository are `list_dir` and `search_files`
spent finding out where things are. This puts the answer up front: the files that
matter most, each with its top-level definitions -- classes with their methods,
functions with their signatures -- in a budget sized from the model's window.

Ranking is by recent git activity (the files people keep changing are where the work
is), then by how many other files name the file's module, then by path. Python is
read with `ast`; other languages with one regex per definition form, which is crude
and deterministic -- the map orients, `code_intel` and `read_file` answer.

Deterministic for a given tree and history, so the prompt it goes into stays frozen
and cacheable across a session -- unless the tree is so large that the walk's caps or
the time budget cut it short, where a partial map beats a session that never starts.
"""

from __future__ import annotations

import ast
import math
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from ramp.util.log import get_logger

log = get_logger(__name__)

#: Files read at most, and bytes per file: the map is built at session start.
MAX_FILES = 4000
MAX_FILE_BYTES = 400_000
MAX_SYMBOLS_PER_FILE = 24
HISTORY_COMMITS = 400
#: Outside git: entries the walk looks at before it stops. `node_modules` and the like
#: are never entered, so this only bites on a folder of a great many real sources.
MAX_VISITS = 20_000
#: Wall time for the whole map. It is built while the session gets ready, and a folder
#: full of other people's projects once kept a first prompt waiting for minutes.
MAP_SECONDS = 5.0

PRUNE = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target",
    ".tox", ".mypy_cache", ".ruff_cache", ".pytest_cache", ".next", "vendor", "third_party",
})

_DEFS: dict[str, list[re.Pattern[str]]] = {
    "js": [
        re.compile(r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*(\([^)]*\))?"),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)"),
        re.compile(r"^\s*export\s+(?:const|let)\s+(\w+)\s*="),
        re.compile(r"^\s*export\s+(?:interface|type|enum)\s+(\w+)"),
        re.compile(r"^(?:async\s+)?function\s+(\w+)\s*(\([^)]*\))?"),
    ],
    "go": [
        re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)\s*(\([^)]*\))?"),
        re.compile(r"^type\s+(\w+)\s+(?:struct|interface)"),
    ],
    "rust": [
        re.compile(r"^\s*pub(?:\(crate\))?\s+(?:async\s+)?fn\s+(\w+)\s*(\([^)]*\))?"),
        re.compile(r"^\s*(?:pub(?:\(crate\))?\s+)?(?:struct|enum|trait|type)\s+(\w+)"),
        re.compile(r"^impl(?:<[^>]*>)?\s+(?:\w+\s+for\s+)?(\w+)"),
    ],
    "java": [
        re.compile(r"^\s*(?:public|protected|private|abstract|final|static|\s)*(?:class|interface|enum|record)\s+(\w+)"),
        re.compile(r"^\s*(?:public|protected)\s+(?:static\s+)?[\w<>\[\],\s]+\s+(\w+)\s*(\([^)]*\))\s*(?:throws [\w, .]+)?\s*\{"),
    ],
    "ruby": [
        re.compile(r"^\s*(?:class|module)\s+([\w:]+)"),
        re.compile(r"^\s*def\s+(self\.)?(\w+[?!]?)"),
    ],
    "c": [
        re.compile(r"^(?:struct|class|enum|union)\s+(\w+)\s*[{:]"),
        re.compile(r"^[A-Za-z_][\w\s\*&:<>,]*?\b(\w+)\s*(\([^;{]*\))\s*\{?\s*$"),
    ],
}
LANGUAGES: dict[str, str] = {
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "java", ".scala": "java",
    ".cs": "java", ".rb": "ruby", ".c": "c", ".h": "c", ".cc": "c", ".cpp": "c",
    ".hpp": "c", ".py": "python",
}


def _git(root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def source_files(root: Path, *, deadline: float | None = None) -> list[Path]:
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    names = [n for n in listed.split("\0") if n] if listed is not None else _walk(root, deadline)
    out = []
    for name in sorted(names):
        path = root / name
        if Path(name).suffix.lower() in LANGUAGES and not any(p in PRUNE for p in Path(name).parts):
            out.append(path)
        if len(out) >= MAX_FILES:
            break
    return out


def _walk(root: Path, deadline: float | None) -> list[str]:
    """Source-file names under ``root`` without git, pruning as it goes.

    The old fallback was `sorted(root.rglob("*"))`, which visited every file under every
    `node_modules` and `.venv` and filtered afterwards: minutes on a folder of cloned
    projects, at every session start. Pruned and hidden directories are never entered,
    symlinks are not followed, and the walk stops at `MAX_VISITS`, `MAX_FILES` or the
    deadline.
    """
    names: list[str] = []
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in PRUNE and not d.startswith("."))
        relative = Path(dirpath).relative_to(root)
        for filename in sorted(filenames):
            seen += 1
            if Path(filename).suffix.lower() in LANGUAGES:
                names.append((relative / filename).as_posix())
            if seen >= MAX_VISITS or len(names) >= MAX_FILES:
                log.info("repo map: stopped walking %s after %d entries", root, seen)
                return names
        seen += len(dirnames)
        if deadline is not None and time.monotonic() > deadline:
            log.info("repo map: stopped walking %s at its time budget", root)
            return names
    return names


def _activity(root: Path) -> Counter[str]:
    log_text = _git(root, "log", f"-n{HISTORY_COMMITS}", "--name-only", "--format=") or ""
    return Counter(line.strip() for line in log_text.splitlines() if line.strip())


def _python(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            out.append(f"def {node.name}({_args(node.args)})")
        elif isinstance(node, ast.ClassDef):
            methods = [
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (not n.name.startswith("_") or n.name == "__init__")
            ]
            shown = ", ".join(methods[:12]) + (", …" if len(methods) > 12 else "")
            out.append(f"class {node.name}" + (f": {shown}" if shown else ""))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name.isupper() and not name.startswith("_"):
                out.append(name)
    return out


def _args(args: ast.arguments) -> str:
    names = [a.arg for a in (*args.posonlyargs, *args.args) if a.arg not in ("self", "cls")]
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    names += [a.arg for a in args.kwonlyargs]
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    text = ", ".join(names)
    return text if len(text) <= 60 else text[:57] + "…"


def _regex(text: str, language: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if len(line) > 300:
            continue
        for pattern in _DEFS[language]:
            match = pattern.match(line)
            if match is None:
                continue
            groups = [g for g in match.groups() if g]
            name = next((g for g in groups if not g.startswith("(") and g != "self."), None)
            if not name or name in seen or name in ("if", "for", "while", "switch", "return"):
                break
            seen.add(name)
            signature = next((g for g in groups if g.startswith("(")), "")
            if len(signature) > 60:
                signature = signature[:57] + "…)"
            out.append(f"{name}{signature}")
            break
    return out


def symbols_of(path: Path) -> list[str]:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    language = LANGUAGES.get(path.suffix.lower())
    if language == "python":
        found = _python(text)
    elif language is not None:
        found = _regex(text, language)
    else:
        found = []
    return found[:MAX_SYMBOLS_PER_FILE]


def build_map(root: Path, budget: int, *, seconds: float | None = None) -> str:
    """The map, at most ``budget`` characters; empty when there is nothing to map.

    Stops reading files at ``seconds`` (`MAP_SECONDS` by default) and maps what it has.
    """
    if budget <= 0:
        return ""
    deadline = time.monotonic() + (MAP_SECONDS if seconds is None else seconds)
    files = source_files(root, deadline=deadline)
    if not files:
        return ""
    activity = _activity(root)
    texts: dict[Path, list[str]] = {}
    for path in files:
        if time.monotonic() > deadline:
            log.info("repo map: read %d of %d files in its time budget", len(texts), len(files))
            break
        texts[path] = symbols_of(path)
    files = [path for path in files if path in texts]
    stems = Counter[str]()
    for path in files:
        try:
            body = path.read_text(encoding="utf-8", errors="replace") if path.stat().st_size <= MAX_FILE_BYTES else ""
        except OSError:
            body = ""
        for word in set(re.findall(r"[A-Za-z_]\w{2,}", body)):
            stems[word] += 1

    def score(path: Path) -> tuple[float, str]:
        relative = str(path.relative_to(root))
        mentions = stems.get(path.stem, 0) - 1 if path.stem not in ("__init__", "index", "main", "mod") else 0
        value = 3 * math.log1p(activity.get(relative, 0)) + math.log1p(max(mentions, 0))
        if "test" in path.parts[0:1] or path.name.startswith("test_") or ".test." in path.name or "_test." in path.name:
            value -= 2
        return (-value, relative)

    ranked = sorted((p for p in files if texts[p]), key=score)
    lines: list[str] = []
    used = 0
    shown = 0
    for path in ranked:
        block = [str(path.relative_to(root))] + [f"  {symbol}" for symbol in texts[path]]
        size = sum(len(line) + 1 for line in block)
        if used + size > budget:
            if used + len(block[0]) + 1 <= budget:
                lines.append(block[0] + "  (…)")
                used += len(block[0]) + 7
                shown += 1
            continue
        lines += block
        used += size
        shown += 1
    rest = len(ranked) - shown
    if rest > 0:
        lines.append(f"… {rest} more file(s) with definitions; search_files and code_intel find them")
    return "\n".join(lines)


def budget_for(window: int | None, chars_per_token: float) -> int:
    """About 4% of the window, between 1,500 and 12,000 characters."""
    if not window:
        return 4_000
    return max(1_500, min(int(window * chars_per_token * 0.04), 12_000))


__all__ = ["budget_for", "build_map", "source_files", "symbols_of"]
