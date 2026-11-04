"""The README is checked against the tree, not against memory.

Every count in it was wrong before this file existed. The README said 18 built-in
tools when the registry discovered 20; it said 30 packaged skills in one paragraph and
45 in another; it said "~2,100 tests" against a suite that collected 3,130; and six
commands that ship -- `waive check`, `waive init`, `waive watch`, `waive goal`,
`waive undo`, `waive checkpoints` -- were not in the command reference at all. None of
those was a typo: each was true when it was written and nothing re-read it afterwards.

So the numbers are derived here and compared with the prose. A tool added to
`ramp/tool/builtin/` fails this file until the README names it; a new slash command
fails it until the table carries the summary the TUI shows; a command line in a fenced
block is walked through the real Typer tree by `tests.examples.corpus.check_command`,
so a flag that was renamed cannot survive in an example.

Two assertions are deliberately soft. The test count is compared within 5 %, because
`pytest --collect-only` is the only honest source and the README says `~`. And the
credits table skips while `<!-- credits:begin -->` and `<!-- credits:end -->` enclose
no table: that body is spliced in from a separate pass, and a placeholder README must
not read as a passing one.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import typer
import yaml

from ramp.cli.main import app
from ramp.cli.runtime import PACKAGED_SKILLS
from ramp.config.explain import DESCRIPTIONS
from ramp.config.schema import PermissionMode
from ramp.context.skills import FRONTMATTER, iter_skill_files
from ramp.tool.hooks import HookEvent
from ramp.tool.registry import ToolRegistry
from tests.examples.corpus import check_command, ramp_segments

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")

#: The example directories the README links. They are written by other units and may
#: not exist yet in a worktree; `test_linked_examples_exist` skips until they do.
EXAMPLES = (
    "first-run",
    "headless-and-json",
    "tui-basics",
    "providers",
    "permissions",
    "project-config",
    "hooks",
    "skills",
    "memory-and-distill",
    "mcp",
    "delegation",
    "goal-loops",
    "plan-mode",
    "browser",
    "cron",
    "archive",
    "telemetry-and-usage",
    "harness-principles",
)

#: The eight packaged skills written for ramp; every other one carries `source:`.
NATIVE_SKILLS = frozenset(
    {
        "background-services",
        "checking-deliverables",
        "checkpoints-and-undo",
        "delegating-work",
        "external-side-effects",
        "harness-principles",
        "python-testing",
        "recalling-past-work",
        "structuring-commits",
        "writing-skills",
    }
)

FENCE = re.compile(r"^```([^\n`]*)\n(.*?)^```", re.MULTILINE | re.DOTALL)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
CREDITS = re.compile(r"<!-- credits:begin -->(.*?)<!-- credits:end -->", re.DOTALL)


# --- helpers ---------------------------------------------------------------


def fences(info: str) -> list[str]:
    """The bodies of every fenced block whose info string starts with `info`."""
    return [body for head, body in FENCE.findall(README) if head.strip().startswith(info)]


def section(heading: str) -> str:
    """The text under a `## heading`, up to the next `## `."""
    match = re.search(
        rf"^## {re.escape(heading)}\s*$\n(.*?)(?=^## |\Z)", README, re.MULTILINE | re.DOTALL
    )
    assert match, f"README has no `## {heading}` section"
    return match.group(1)


def _numbers(pattern: str, text: str = README) -> list[tuple[str, ...]]:
    return [m.groups() for m in re.finditer(pattern, text)]


def skill_frontmatter() -> list[dict[str, Any]]:
    out = []
    for path in iter_skill_files(PACKAGED_SKILLS):
        raw = path.read_text(encoding="utf-8").lstrip("﻿")
        match = FRONTMATTER.match(raw)
        data = yaml.safe_load(match.group(1)) if match else {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("name", path.parent.name if path.name == "SKILL.md" else path.stem)
        out.append(data)
    return out


def cli_leaves() -> list[str]:
    """`waive run`, `waive archive sync`, ... every leaf command the CLI exposes."""
    root: Any = typer.main.get_command(app)
    leaves = []
    for name, command in root.commands.items():
        if getattr(command, "hidden", False):
            continue
        if hasattr(command, "commands"):
            leaves += [
                f"waive {name} {sub}"
                for sub, child in command.commands.items()
                if not getattr(child, "hidden", False)
            ]
        else:
            leaves.append(f"waive {name}")
    return sorted(leaves)


def slug(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def _strip_inline_comments(body: str) -> str:
    """Drop ` # ...` tails that are outside quotes; `_lines` only drops whole-line
    comments and a trailing comment would otherwise be walked as an argument."""
    out = []
    for line in body.splitlines():
        quote = ""
        for i, char in enumerate(line):
            if quote:
                if char == quote:
                    quote = ""
            elif char in "'\"":
                quote = char
            elif char == "#" and (i == 0 or line[i - 1].isspace()):
                line = line[:i]
                break
        out.append(line.rstrip())
    return "\n".join(out)


#: This repository's own top-level directories. Inside the credits section, only a
#: path under one of these is ours to resolve; the rest belong to other projects.
OURS = ("ramp/", "tests/", "docs/", "scripts/", "evals/", "examples/", ".github/")


def credits_section() -> str:
    """The text between the credits markers, or "" before the integrator splices it."""
    begin, end = "<!-- credits:begin -->", "<!-- credits:end -->"
    if begin not in README or end not in README:
        return ""
    return README[README.index(begin) + len(begin) : README.index(end)]


def cited_path_exists(token: str) -> bool:
    """A path the prose or a diagram cites, resolved the way a reader would: from the
    repository root, from `ramp/`, or by its tail (`wire/openai.py` is
    `ramp/provider/wire/openai.py`)."""
    token = token.rstrip("*").rstrip("/")
    if not token:
        return False
    if (ROOT / token).exists() or (ROOT / "ramp" / token).exists():
        return True
    suffix = "/" + token
    return any(p.as_posix().endswith(suffix) for p in (ROOT / "ramp").rglob("*"))


def examples_present() -> list[str]:
    directory = ROOT / "examples"
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_dir() and p.name != "_template")


# --- counts ----------------------------------------------------------------


def test_every_built_in_tool_is_named_and_counted() -> None:
    registry = ToolRegistry()
    registry.discover()
    names = sorted(tool.name for tool in registry.all_tools)

    claimed = _numbers(r"(\d+) built-in tools")
    assert claimed, "README never says how many built-in tools there are"
    assert {int(n) for (n,) in claimed} == {len(names)}, f"the registry discovers {len(names)}"

    missing = [name for name in names if f"`{name}`" not in README]
    assert not missing, f"README names no tool `{missing[0]}` (and {len(missing) - 1} more)"


def test_packaged_skill_counts_match_the_directory() -> None:
    skills = skill_frontmatter()
    total = len(skills)
    credited = sum(1 for s in skills if s.get("source"))
    native = {s["name"] for s in skills if not s.get("source")}

    assert native == NATIVE_SKILLS, "the set of skills without a `source:` line changed"

    claimed = _numbers(r"(\d+) (?:packaged )?skills")
    assert claimed, "README never says how many skills are packaged"
    assert {int(n) for (n,) in claimed} == {total}, f"{total} skills under {PACKAGED_SKILLS.name}/"

    pairs = _numbers(r"(\d+) of the (\d+) packaged skills")
    assert pairs, "README never states how many packaged skills are other people's work"
    assert {(int(a), int(b)) for a, b in pairs} == {(credited, total)}


def test_configuration_key_and_group_counts() -> None:
    body = section("Configuration")
    groups = {key.split(".")[0] for key in DESCRIPTIONS}

    keys = _numbers(r"(\d+) (?:configuration |config )?keys", body)
    assert keys, "the Configuration section never says how many keys `--explain` covers"
    assert {int(n) for (n,) in keys} == {len(DESCRIPTIONS)}

    named = _numbers(r"(\d+) groups", body)
    assert named, "the Configuration section never says how many groups there are"
    assert {int(n) for (n,) in named} == {len(groups)}


def test_the_stated_test_count_is_within_five_percent() -> None:
    claimed = _numbers(r"~([\d,]+) tests")
    assert claimed, "README never says roughly how many tests there are"
    stated = {int(n.replace(",", "")) for (n,) in claimed}
    assert len(stated) == 1, f"README states two different test counts: {sorted(stated)}"

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:randomly", "tests"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    match = re.search(r"(\d+)(?:/\d+)? tests? collected", result.stdout)
    assert match, f"could not read a collection count from pytest:\n{result.stdout[-2000:]}"
    actual = int(match.group(1))
    said = stated.pop()
    assert abs(said - actual) <= actual * 0.05, f"README says ~{said}, pytest collects {actual}"


def test_python_badge_matches_requires_python() -> None:
    spec = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["requires-python"]
    low = int(re.search(r">=\s*3\.(\d+)", spec).group(1))  # type: ignore[union-attr]
    high = int(re.search(r"<\s*3\.(\d+)", spec).group(1))  # type: ignore[union-attr]
    expected = [f"3.{minor}" for minor in range(low, high)]

    badge = re.search(r"img\.shields\.io/badge/python-([^-]+)-", README)
    assert badge, "README has no python badge"
    shown = re.findall(r"3\.\d+", badge.group(1).replace("%20", " ").replace("%7C", "|"))
    assert shown == expected, f"`requires-python = {spec}` means {expected}"


# --- the command surface ---------------------------------------------------


def test_every_cli_leaf_is_in_the_command_reference() -> None:
    body = section("Command reference")
    missing = [leaf for leaf in cli_leaves() if leaf not in body]
    assert not missing, f"the command reference omits {missing}"


def test_command_reference_states_the_shape_of_the_cli() -> None:
    body = section("Command reference")
    root: Any = typer.main.get_command(app)
    tops = [
        name
        for name, c in root.commands.items()
        if not hasattr(c, "commands") and not getattr(c, "hidden", False)
    ]
    groups = [
        name
        for name, c in root.commands.items()
        if hasattr(c, "commands") and not getattr(c, "hidden", False)
    ]

    stated = _numbers(r"(\d+) top-level commands", body)
    assert stated and {int(n) for (n,) in stated} == {len(tops)}
    named = _numbers(r"(\d+) (?:command )?groups", body)
    assert named and {int(n) for (n,) in named} == {len(groups)}


def test_slash_command_table_is_the_registry_verbatim() -> None:
    from ramp.tui.commands import COMMANDS

    body = section("Command reference")
    rows = {}
    for line in body.splitlines():
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip()) if c.strip()]
        if len(cells) != 3 or not cells[0].startswith("`/"):
            continue
        cells = [c.strip("`").replace(r"\|", "|") for c in cells]
        rows[cells[0]] = (cells[1], cells[2])

    for command in COMMANDS.commands:
        name = f"/{command.name}"
        assert name in rows, f"the slash table has no row for {name}"
        usage, summary = rows[name]
        assert usage == (command.usage or name), f"{name}: usage is `{command.usage or name}`"
        assert summary == command.summary, f"{name}: summary is {command.summary!r}"

    extra = set(rows) - {f"/{c.name}" for c in COMMANDS.commands}
    assert not extra, f"the slash table invents {sorted(extra)}"


def test_hook_events_and_permission_modes_are_all_named() -> None:
    for event in HookEvent:
        assert f"`{event.value}`" in README, f"README never names the {event.value} hook"
    for mode in PermissionMode.__args__:  # type: ignore[attr-defined]
        assert f"`{mode}`" in README, f"README never names permission mode {mode}"


def test_every_ramp_command_in_a_fence_exists() -> None:
    for body in fences("bash"):
        for tokens in ramp_segments(_strip_inline_comments(body)):
            check_command(tokens)


# --- links, paths and diagrams ---------------------------------------------


def test_headings_are_unique_and_every_anchor_resolves() -> None:
    headings = re.findall(r"^#{1,4} (.+?)\s*$", README, re.MULTILINE)
    assert len(headings) == len(set(headings)), "two headings share a name, so an anchor is ambiguous"

    slugs = {slug(h) for h in headings}
    for anchor in re.findall(r"\]\(#([^)]+)\)", README):
        assert anchor in slugs, f"#{anchor} matches no heading"


def test_every_relative_link_resolves() -> None:
    text = COMMENT.sub("", README)
    integrated = bool(examples_present())
    for target in re.findall(r"\]\((?!https?:|#)([^)#]+)", text):
        path = ROOT / target
        if target.startswith("examples/") and not integrated:
            continue
        assert path.exists(), f"link target {target} does not exist"
        if path.is_dir():
            assert (path / "README.md").exists(), f"{target} has no README.md"


def test_every_cited_source_path_exists() -> None:
    """Every repository path the README cites resolves.

    The credits section is the one place that names *other* projects' files --
    Hermes's `agent/file_safety.py` is not ours and never will be -- so there a
    path is only checked when it starts with one of this repository's own
    top-level directories. Everywhere else a bare `session/budget.py` still
    resolves through `ramp/`, which is how the design-choice entries cite it.
    """
    text = COMMENT.sub("", README)
    integrated = bool(examples_present())
    credits = credits_section()
    for token in re.findall(r"`([\w./*-]*/[\w./*-]*)`", text):
        if credits and token in credits and not token.startswith(OURS):
            continue  # an upstream project's file, cited as the source of a design
        if token.startswith((".", "~", "/")):
            continue  # `~/.ramp/...`, `.ramp/skills/`: not repository paths
        if token.startswith("examples/") and not integrated:
            continue
        if not (token.endswith(".py") or token.endswith("/")):
            continue
        assert cited_path_exists(token), f"`{token}` names nothing in the tree"


def test_mermaid_diagrams_are_diagrams_and_cite_real_modules() -> None:
    blocks = fences("mermaid")
    assert len(blocks) >= 4, "the README promised four diagrams"
    for body in blocks:
        first = next(line for line in body.splitlines() if line.strip())
        assert first.strip().startswith(("flowchart", "sequenceDiagram")), first
        for token in re.findall(r"[\w.-]+/[\w./*-]+", body):
            if not (token.endswith(".py") or token.endswith("*")):
                continue  # `/v1/models` is a URL, not a module
            assert cited_path_exists(token), f"diagram cites `{token}`, which is not here"


def test_examples_are_linked_and_present() -> None:
    for name in EXAMPLES:
        assert f"](examples/{name}/)" in README, f"README does not link examples/{name}/"
    assert "](examples/README.md)" in README, "README does not link the examples index"

    present = examples_present()
    if not present:
        pytest.skip("examples not yet integrated")
    assert set(present) == set(EXAMPLES), "examples/ and the README's table disagree"


def test_no_link_to_the_deleted_prompt_notes() -> None:
    assert "system-prompts.md" not in README


# --- credits ---------------------------------------------------------------


def test_credits_markers_are_present() -> None:
    assert CREDITS.search(README), "the credits body must sit between the credits markers"


def test_credits_table_matches_skill_frontmatter() -> None:
    body = CREDITS.search(README)
    assert body
    if "|" not in body.group(1):
        pytest.skip("credits not yet spliced")

    match = re.search(r"### Skills in the box\s*\n(.*?)(?=^### |\Z)", README, re.M | re.S)
    assert match, "the credits body has no `### Skills in the box`"
    rows = {}
    for line in match.group(1).splitlines():
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip()) if c.strip()]
        if len(cells) != 4 or not cells[0].startswith("`"):
            continue
        cells = [re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", c).strip("`").strip() for c in cells]
        rows[cells[0]] = tuple(cells[1:])

    for data in skill_frontmatter():
        name = data["name"]
        if not data.get("source"):
            assert name not in rows, f"`{name}` is ramp's own skill and must not be credited"
            continue
        expected = (str(data.get("author", "")), str(data["source"]), str(data.get("license", "")))
        assert name in rows, f"no credit row for `{name}`; expected | {' | '.join(expected)} |"
        assert rows[name] == expected, f"`{name}`: frontmatter says | {' | '.join(expected)} |"

    known = {d["name"] for d in skill_frontmatter()}
    assert not set(rows) - known, f"the table credits skills that are not packaged: {set(rows) - known}"


def test_the_examples_table_tags_match_each_example() -> None:
    """The Examples table's tags are the example's own, not a summary of them.

    Eleven of the eighteen rows disagreed with the front matter in the file each row
    links to -- `archive` was tagged `observability` where the example says
    `automation, security` -- and nothing noticed, because the index inside
    `examples/README.md` is generated from the front matter while this table was
    written by hand.
    """
    import yaml

    from tests.examples.corpus import FRONT, INDEXED

    want = {}
    for directory in INDEXED:
        match = FRONT.match((directory / "README.md").read_text(encoding="utf-8"))
        assert match, f"{directory.name} has no front matter"
        want[directory.name] = ", ".join(yaml.safe_load(match.group(1))["tags"])

    rows = re.findall(r"\| \[([\w-]+)\]\(examples/[\w-]+/\) \|[^|]*\|([^|]*)\|", README)
    assert rows, "the README has no Examples table"
    listed = {name: tags.strip() for name, tags in rows}
    assert listed == want, "the Examples table disagrees with the examples' front matter"
