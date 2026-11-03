"""Pure helpers over the examples corpus: where it is, how a README is read, and how
one of its command lines becomes an argv the tests can run.

The examples never import `waive`. They are what a user copies into a project, and the
structural gates (`scripts/deadcode.py` searches `waive`, `tests` and `scripts` with
`rg`) stay honest only while nothing outside those paths references a ramp symbol: a
symbol called from an example script would read as live to nobody and dead to the gate.
Tests may import ramp freely, and they are the only place a scripted model response
lives -- SSE bytes are a test seam owned by `tests/scripted.py`, never an example.

Fenced-block grammar (info string, `shlex`-split; token 1 is the language, then exactly
one role and its attributes; bare words map to ``""``):

    ```bash run id=X          checked against the Typer tree AND executed by the topic test
    ```bash doc reason=R      checked, never run; R in DOC_REASONS
    ```yaml file=home/x.yaml  body must equal the shipped file (both rstrip'd)
    ```yaml config            fragment; Config.model_validate; every dotted key documented
    ```yaml project           .ramp.yaml semantics: validates trusted and untrusted
    ```yaml mcp               save_server_configs / load_server_configs round-trip
    ```text output id=X       expected stdout; each non-blank line a substring, in order
    ```json output id=X       each line a JSON object contained by a stdout line, in order
    ```text tui               every `/name` line is a command in ramp.tui.commands.COMMANDS
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer.main
import yaml

from ramp.cli.main import app

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"

#: Every example directory, at import time, sorted -- like `tests/test_skills.py`
#: builds SHIPPED. A directory is an example when it carries a README.md.
DIRS: list[Path] = sorted(
    p for p in EXAMPLES.iterdir()
    if p.is_dir() and not p.name.startswith((".", "__")) and (p / "README.md").is_file()
)
#: What the index and the "every dir linked" guards see: the template is a fixture
#: for this package, not an example a reader is sent to.
INDEXED: list[Path] = [d for d in DIRS if d.name != "_template"]

TAGS = frozenset({
    "getting-started", "headless", "tui", "providers", "security", "project",
    "automation", "extensibility", "multi-agent", "loops", "observability",
})
NEEDS = frozenset({"git", "chromium", "live-model", "none"})
DOC_REASONS = frozenset({"network", "interactive", "long-running", "live-model", "illustrative"})

ROLES: tuple[str, ...] = ("run", "doc", "file", "config", "project", "mcp", "output", "tui")
#: Attributes each role accepts beside itself. `file=` carries its value in the role.
ROLE_ATTRS: dict[str, frozenset[str]] = {
    "run": frozenset({"id"}),
    "doc": frozenset({"reason"}),
    "file": frozenset(),
    "config": frozenset(),
    "project": frozenset({"plain"}),
    "mcp": frozenset(),
    "output": frozenset({"id"}),
    "tui": frozenset(),
}

FRONT = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n", re.S)
FENCE = re.compile(r"^```([^\n`]*)\n(.*?)^```[ \t]*$", re.M | re.S)
INDEX_ROW = re.compile(r"^\| \[([^\]]+)\]\(([^)]+)/\) \| ([^|]*) \| ([^|]*) \|$")
#: A `<NAME>` placeholder in a README command line, filled by `argv(**subs)`.
PLACEHOLDER = re.compile(r"<([A-Z][A-Z0-9_]*)>")
#: The one wildcard an output block may carry: a line that is exactly this.
WILDCARD = "…"

#: Segment separators a bash line may carry between commands. `<` and `>` are left
#: alone so a `<DIR>` placeholder survives tokenising.
_SEPARATORS = "|&;"
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True, slots=True)
class Block:
    example: str
    path: Path
    line: int
    lang: str
    attrs: dict[str, str]
    body: str

    @property
    def location(self) -> str:
        """`examples/<ex>/README.md:<line>` -- what a failure names."""
        where = self.path.relative_to(ROOT) if self.path.is_relative_to(ROOT) else self.path
        return f"{where.as_posix()}:{self.line}"

    @property
    def roles(self) -> list[str]:
        return [key for key in self.attrs if key in ROLES]

    @property
    def role(self) -> str:
        problem = validate(self)
        if problem:
            raise ValueError(f"{self.location}: {problem}")
        return self.roles[0]

    @property
    def id(self) -> str:
        return self.attrs.get("id", "")


def validate(block: Block) -> str | None:
    """Why this block's info string is not acceptable, or None when it is."""
    roles = block.roles
    if not roles:
        return f"no role among {sorted(block.attrs) or 'none'}; expected one of {ROLES}"
    if len(roles) > 1:
        return f"more than one role: {roles}"
    role = roles[0]
    unknown = sorted(set(block.attrs) - {role} - ROLE_ATTRS[role])
    if unknown:
        return f"unknown attribute(s) {unknown} on a {role} block"
    if role == "doc":
        reason = block.attrs.get("reason", "")
        if reason not in DOC_REASONS:
            return f"doc reason={reason!r} is not one of {sorted(DOC_REASONS)}"
    if role == "file" and not block.attrs["file"]:
        return "file= needs a path"
    if role in ("run", "output") and not block.attrs.get("id"):
        return f"a {role} block needs id=NAME"
    return None


def _parse_info(info: str) -> tuple[str, dict[str, str]]:
    tokens = shlex.split(info)
    lang = tokens[0] if tokens else ""
    attrs: dict[str, str] = {}
    for token in tokens[1:]:
        key, _, value = token.partition("=")
        attrs[key] = value
    return lang, attrs


def blocks(readme: Path) -> list[Block]:
    """Every fenced block in a README, in order, unvalidated."""
    text = readme.read_text(encoding="utf-8")
    example = readme.parent.name
    out: list[Block] = []
    for match in FENCE.finditer(text):
        lang, attrs = _parse_info(match.group(1))
        line = text.count("\n", 0, match.start()) + 1
        out.append(Block(example, readme, line, lang, attrs, match.group(2)))
    return out


def readme_of(example: str) -> Path:
    return EXAMPLES / example / "README.md"


def block(example: str, id: str, role: str | None = None) -> Block:
    """The block carrying `id=` in an example's README.

    A `run` and an `output` block share an id by convention; with no role asked for
    the run block wins, so `argv(block("goal-loops", "metric"))` reads naturally.
    """
    found = [b for b in blocks(readme_of(example)) if b.id == id and (role is None or b.role == role)]
    if not found:
        raise LookupError(f"examples/{example}/README.md has no {role or ''} block with id={id}")
    if len(found) > 1 and role is None:
        found = [b for b in found if b.role == "run"] or found
    if len(found) > 1:
        raise LookupError(f"examples/{example}/README.md has several {role or ''} blocks with id={id}")
    return found[0]


def output(example: str, id: str) -> Block:
    """The `output` block carrying `id=`, for `assert_output`."""
    return block(example, id, role="output")


def front_matter(readme: Path) -> dict[str, Any]:
    match = FRONT.match(readme.read_text(encoding="utf-8"))
    if not match:
        return {}
    loaded = yaml.safe_load(match.group(1))
    return dict(loaded) if isinstance(loaded, dict) else {}


def materialise(example: str, workspace: Path, home: Path) -> None:
    """Copy `workspace/**` into ``workspace`` and `home/**` into ``home``.

    Shell scripts get their execute bit back: git preserves it, a wheel or a zip does
    not, and a hook that is not executable fails with a message about permissions
    rather than about the hook.
    """
    root = EXAMPLES / example
    if not root.is_dir():
        raise LookupError(f"no example named {example!r}")
    for source, target in ((root / "workspace", workspace), (root / "home", home)):
        if not source.is_dir():
            continue
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            source, target, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        for script in target.rglob("*.sh"):
            script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def with_test_provider(config_text: str) -> str:
    """The config with its providers replaced by the scripted `test` endpoint.

    `providers` becomes the one test entry, `model.default` points at it and
    `model.roles` is emptied so every role derives from the default. Everything else
    the example set is kept: that is what the test is exercising.
    """
    raw = yaml.safe_load(config_text) if config_text.strip() else {}
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    data["providers"] = [{"name": "test", "url": "http://test.lan"}]
    model = data.get("model")
    model = dict(model) if isinstance(model, dict) else {}
    model["default"] = "test/test"
    model["roles"] = {}
    data["model"] = model
    return yaml.safe_dump(data, sort_keys=False)


def _lines(body: str) -> list[str]:
    """A bash block's command lines: `$ ` prompts stripped, comments dropped,
    backslash continuations joined."""
    out: list[str] = []
    pending = ""
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("$ "):
            line = line[2:].strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        out.append((pending + line).strip())
        pending = ""
    if pending.strip():
        out.append(pending.strip())
    return out


def _segments(line: str) -> list[list[str]]:
    """The line split on unquoted `|`, `||`, `&&`, `;` and `&`, each a token list."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token and all(c in _SEPARATORS for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    return [s for s in segments if s]


def ramp_segments(body: str) -> list[list[str]]:
    """Every `waive ...` command in a bash block as its tokens after the command name.

    Leading `KEY=VAL` assignments are dropped, so `RAMP_HOME=/x waive run` is a ramp
    command; a segment whose first token is anything else (`jq`, `echo`, `cat`) is
    not ours to check.
    """
    found: list[list[str]] = []
    for line in _lines(body):
        for tokens in _segments(line):
            while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
                tokens = tokens[1:]
            # `waive`, and `ramp`, the old name it still answers to.
            if tokens and tokens[0] in ("waive", "ramp"):
                found.append(tokens[1:])
    return found


def argv(block: Block, **subs: str) -> list[str]:
    """The first `waive ...` line of a run block as tokens after the command name, placeholders
    filled from ``subs``. Raises if a `<NAME>` is left unfilled."""
    commands = ramp_segments(block.body)
    if not commands:
        raise ValueError(f"{block.location}: no `waive ...` line in this block")
    filled: list[str] = []
    for token in commands[0]:
        def fill(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in subs:
                raise KeyError(f"{block.location}: placeholder <{name}> has no value")
            return str(subs[name])

        filled.append(PLACEHOLDER.sub(fill, token))
    return filled


TREE = typer.main.get_command(app)  # never `import click`; typer vendors it as typer._click
#: Options click adds to every command rather than listing in `params`.
_IMPLICIT_OPTIONS = frozenset({"--help"})


def check_command(tokens: list[str]) -> None:
    """Walk the Typer command tree with a README's tokens and fail on anything it
    does not have: an unknown subcommand, an unknown option, too many positionals.

    Flag values are consumed, `--opt=value` is accepted, `<NAME>` placeholders count
    as positionals, and `--help` passes on every node. Clustered short flags (`-yq`)
    fail on purpose: the READMEs write them long.
    """
    node: Any = TREE
    tokens = list(tokens)
    while tokens and hasattr(node, "commands") and tokens[0] in node.commands:
        node = node.commands[tokens.pop(0)]
    if hasattr(node, "commands") and tokens and not tokens[0].startswith("-"):
        raise AssertionError(f"unknown subcommand {tokens[0]!r} under `waive {node.name}`")

    opts = {
        opt: param
        for param in node.params
        if getattr(param, "param_type_name", "") == "option"
        for opt in (*param.opts, *param.secondary_opts)
    }
    positional_cap = sum(
        param.nargs if param.nargs > 0 else 10**6
        for param in node.params
        if getattr(param, "param_type_name", "") == "argument"
    )
    positional = 0
    it = iter(tokens)
    for token in it:
        if token.startswith("-") and token != "-":
            name, _, inline = token.partition("=")
            if name in _IMPLICIT_OPTIONS:
                continue
            if name not in opts:
                raise AssertionError(f"{name} is not an option of `waive {node.name}`")
            if not opts[name].is_flag and not inline:
                try:
                    next(it)
                except StopIteration:
                    raise AssertionError(f"{name} needs a value") from None
        else:
            positional += 1
    if positional > positional_cap:
        raise AssertionError(
            f"`waive {node.name}` takes at most {positional_cap} positional argument(s), got {positional}"
        )


def _contains(expected: Any, actual: Any) -> bool:
    """`expected` is a sub-structure of `actual`: every key present with a contained
    value, lists compared element-wise as prefixes."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _contains(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) >= len(expected) and all(
            _contains(e, a) for e, a in zip(expected, actual, strict=False)
        )
    return bool(expected == actual)


def assert_output(block: Block, text: str) -> None:
    """The README's expected output against what a command printed.

    A `text output` block: each non-blank line is a substring of ``text``, found in
    order, and a line that is exactly `…` matches anything. A `json output` block:
    each line parses as JSON and is contained by some later line of ``text`` that
    parses too -- so `{"type": "summary", "exit_code": 0}` matches the real summary
    line without spelling out its session id.
    """
    assert block.role == "output", f"{block.location} is not an output block"
    expected = [line for line in block.body.splitlines() if line.strip()]
    if block.lang == "json":
        candidates: list[Any] = []
        for line in text.splitlines():
            try:
                candidates.append(json.loads(line))
            except ValueError:
                continue
        index = 0
        for line in expected:
            if line.strip() == WILDCARD:
                continue
            want = json.loads(line)
            while index < len(candidates) and not _contains(want, candidates[index]):
                index += 1
            assert index < len(candidates), (
                f"{block.location}: no JSON line contains {line.strip()!r} (in order)\n--- stdout ---\n{text}"
            )
            index += 1
        return

    position = 0
    for line in expected:
        needle = line.rstrip()
        if needle.strip() == WILDCARD:
            continue
        found = text.find(needle, position)
        assert found >= 0, (
            f"{block.location}: expected {needle!r} after position {position} in output\n--- stdout ---\n{text}"
        )
        position = found + len(needle)


def flatten_keys(payload: dict[str, Any], prefix: str = "") -> list[str]:
    """Dotted keys of a config fragment, stopping at the containers whose entries
    carry their own shape -- the same parent-skip rule `explain.undocumented` uses."""
    skip = ("providers", "hooks", "permission.rules", "model.roles", "model.role_effort")
    out: list[str] = []
    for key, value in payload.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if any(path.startswith(f"{parent}.") for parent in skip):
            continue
        if isinstance(value, dict):
            if path not in skip:
                out.extend(flatten_keys(value, path))
        else:
            out.append(path)
    return sorted(set(out))
