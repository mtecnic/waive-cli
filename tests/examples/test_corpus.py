"""Static guards over every example, and the template run end to end.

Each guard is parametrised over `DIRS` (id: the directory name) or over the fenced
blocks of every README (id: `dir:line`), so a failure names the example -- and, for a
block, the line -- that broke it. The `_template` example carries one block of every
role so that every guard and every helper runs against something small before the
real examples exist.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.config.explain import DESCRIPTIONS
from ramp.config.loader import load_config
from ramp.config.schema import Config
from ramp.config.trust import GATED_KEYS, MODE_RANK, extract_manifest, strip_gated
from ramp.context.skill_guard import highest, scan_skill
from ramp.context.skills import MAX_DESCRIPTION, parse_skill
from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.mcp.registry import load_server_configs, save_server_configs
from ramp.tui.commands import COMMANDS
from ramp.util import secrets
from tests.examples.corpus import (
    DIRS,
    DOC_REASONS,
    EXAMPLES,
    INDEX_ROW,
    INDEXED,
    NEEDS,
    ROOT,
    TAGS,
    Block,
    argv,
    assert_output,
    block,
    blocks,
    flatten_keys,
    front_matter,
    output,
    ramp_segments,
    validate,
    with_test_provider,
)
from tests.scripted import text_turn
from tests.test_skills import FOREIGN_TOOLS

ALL_BLOCKS: list[Block] = [b for d in DIRS for b in blocks(d / "README.md")]
GUARD_PATHS = ROOT / "ramp" / "skills" / "harness-principles" / "scripts" / "guard-paths.sh"

PRIVATE_ADDRESS = re.compile(r"\b(10|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")
#: A quoted literal assigned to a secret-shaped name; the same rule tests/test_skills.py
#: applies to the shipped skills, with the same placeholder allowance.
CREDENTIAL = re.compile(
    r"\b(password|passwd|secret|api_key|apikey|token)\s*[:=]\s*"
    r"[\"'][A-Za-z0-9!@#$%^&*_-]{8,}[\"']",
    re.I,
)
PLACEHOLDERS = ("YOUR", "EXAMPLE", "XXX", "CHANGEME", "REPLACE", "<")
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _id(path: Path) -> str:
    return path.name


def _block_id(b: Block) -> str:
    return f"{b.example}:{b.line}"


def of_role(role: str) -> list[Block]:
    return [b for b in ALL_BLOCKS if validate(b) is None and b.roles == [role]]


def _text_files(directory: Path) -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        try:
            out.append((path, path.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            continue  # a PNG, say
    return out


def _without_fences(text: str) -> str:
    return re.sub(r"^```.*?^```[ \t]*$", "", text, flags=re.M | re.S)


def _gated_keys_in(raw: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in GATED_KEYS:
        head, _, tail = key.partition(".")
        present = head in raw if not tail else isinstance(raw.get(head), dict) and tail in raw[head]
        if present:
            found.append(key)
    return found


# --- the README ------------------------------------------------------------------------


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_front_matter_is_valid(directory: Path) -> None:
    readme = directory / "README.md"
    front = front_matter(readme)
    assert set(front) == {"title", "tags", "needs", "tested-by"}, f"{readme}: keys {sorted(front)}"
    assert front["title"] and isinstance(front["title"], str)
    tags = front["tags"]
    assert tags and set(tags) <= TAGS, f"{readme}: tags {tags} not within {sorted(TAGS)}"
    assert set(front["needs"]) <= NEEDS, f"{readme}: needs {front['needs']}"
    tested_by = ROOT / front["tested-by"]
    assert tested_by.is_file(), f"{readme}: tested-by {front['tested-by']} does not exist"
    assert directory.name in tested_by.read_text(encoding="utf-8"), (
        f"{front['tested-by']} never names {directory.name!r}"
    )


@pytest.mark.parametrize("b", ALL_BLOCKS, ids=_block_id)
def test_every_fenced_block_carries_a_recognised_role(b: Block) -> None:
    problem = validate(b)
    assert problem is None, f"{b.location}: {problem}"


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_links_resolve(directory: Path) -> None:
    readme = directory / "README.md"
    for target in LINK.findall(_without_fences(readme.read_text(encoding="utf-8"))):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, _anchor = target.partition("#")
        if not path:
            continue
        assert (directory / path).exists(), f"{readme}: link to {target} does not resolve"


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_doc_blocks_are_bounded(directory: Path) -> None:
    """A README that only describes is a README nothing runs."""
    ours = [b for b in ALL_BLOCKS if b.example == directory.name and validate(b) is None]
    runs = [b for b in ours if b.roles == ["run"]]
    docs = [b for b in ours if b.roles == ["doc"]]
    assert len(docs) <= len(runs), (
        f"{directory.name}: {len(docs)} doc blocks against {len(runs)} run blocks"
    )
    for b in docs:
        assert b.attrs["reason"] in DOC_REASONS


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_every_output_id_is_asserted(directory: Path) -> None:
    """An expected-output block nobody asserts is documentation pretending to be a test."""
    front = front_matter(directory / "README.md")
    module = (ROOT / front["tested-by"]).read_text(encoding="utf-8")
    for b in [b for b in ALL_BLOCKS if b.example == directory.name and b.roles == ["output"]]:
        pattern = re.compile(
            rf"(block|output)\(\s*[\"']{re.escape(directory.name)}[\"'],\s*[\"']{re.escape(b.id)}[\"']"
        )
        assert pattern.search(module), (
            f"{b.location}: output id={b.id} is never referenced from {front['tested-by']}"
        )


# --- what the directory ships ------------------------------------------------------------


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_no_private_address(directory: Path) -> None:
    for path, text in _text_files(directory):
        for number, line in enumerate(text.splitlines(), 1):
            assert not PRIVATE_ADDRESS.search(line), (
                f"{path.relative_to(ROOT)}:{number}: private address; use 192.0.2.x, "
                "198.51.100.x, 203.0.113.x, 127.0.0.1 or *.invalid"
            )


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_no_credential_shaped_string(directory: Path) -> None:
    for path, text in _text_files(directory):
        assert secrets.scan(text) == [], f"{path.relative_to(ROOT)}: credential-shaped string"
        for number, line in enumerate(text.splitlines(), 1):
            if CREDENTIAL.search(line) and not any(p in line.upper() for p in PLACEHOLDERS):
                pytest.fail(f"{path.relative_to(ROOT)}:{number}: looks like a credential")


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_example_python_never_imports_ramp(directory: Path) -> None:
    for path in sorted(directory.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert name != "ramp" and not name.startswith("ramp."), (
                    f"{path.relative_to(ROOT)}:{node.lineno}: example scripts never import ramp"
                )


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_home_configs_load(directory: Path, tmp_path: Path, isolated_home: Path) -> None:
    configs = sorted((directory / "home").glob("config*.yaml"))
    empty = tmp_path / "empty"
    empty.mkdir()
    for path in configs:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        shutil.copy(path, isolated_home / "config.yaml")
        load_config(workdir=empty, home=isolated_home, trusted=False)
        for key in flatten_keys(raw):
            assert key in DESCRIPTIONS, f"{path.relative_to(ROOT)}: {key} is not a documented key"


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_project_config_loads_trusted_and_untrusted(
    directory: Path, tmp_path: Path, isolated_home: Path
) -> None:
    project = directory / "workspace" / ".ramp.yaml"
    if not project.is_file():
        return
    raw = yaml.safe_load(project.read_text(encoding="utf-8")) or {}
    ws = tmp_path / "ws"
    shutil.copytree(directory / "workspace", ws)
    home_config = directory / "home" / "config.yaml"
    if home_config.is_file():
        shutil.copy(home_config, isolated_home / "config.yaml")
    empty = tmp_path / "empty"
    empty.mkdir()
    home_only = load_config(workdir=empty, home=isolated_home)

    trusted = load_config(workdir=ws, home=isolated_home, trusted=True)
    assert len(trusted.hooks) == len(raw.get("hooks") or [])
    assert [str(p) for p in trusted.skills.paths] == [
        str(p) for p in ((raw.get("skills") or {}).get("paths") or [])
    ]

    untrusted = load_config(workdir=ws, home=isolated_home, trusted=False)
    assert untrusted.hooks == []
    assert untrusted.skills.paths == []
    for key in flatten_keys(strip_gated(raw)):
        if key.startswith("permission."):
            continue  # clamped separately below
        expected: Any = raw
        actual: Any = untrusted.model_dump(mode="json")
        for part in key.split("."):
            expected = expected[part]
            actual = actual[part]
        assert actual == expected, f"{project.relative_to(ROOT)}: non-gated {key} was not kept"
    for loaded in (trusted, untrusted):
        assert MODE_RANK[loaded.permission.mode] <= MODE_RANK[home_only.permission.mode], (
            f"{project.relative_to(ROOT)}: a project may only lower permission.mode"
        )


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_gated_project_keys_are_explained_with_ramp_trust(directory: Path) -> None:
    project = directory / "workspace" / ".ramp.yaml"
    if not project.is_file():
        return
    raw = yaml.safe_load(project.read_text(encoding="utf-8")) or {}
    gated = _gated_keys_in(raw)
    if gated:
        readme = (directory / "README.md").read_text(encoding="utf-8")
        assert "ramp trust" in readme, (
            f"{project.relative_to(ROOT)} sets gated {gated}; the README must say `ramp trust`"
        )


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_skills_parse_and_pass_the_guard(directory: Path) -> None:
    for path in sorted(directory.rglob("SKILL.md")):
        skill = parse_skill(path)
        assert skill is not None, f"{path.relative_to(ROOT)} does not parse as a skill"
        assert skill.name == path.parent.name, f"{path.relative_to(ROOT)}: name != directory"
        assert len(skill.description) <= MAX_DESCRIPTION
        findings = scan_skill(path.parent)
        assert highest(findings) != "high", [f.render() for f in findings]
        body = path.read_text(encoding="utf-8")
        assert not FOREIGN_TOOLS.findall(body), f"{path.relative_to(ROOT)} names a tool ramp lacks"
        for match in re.finditer(r"(?<![\w/])scripts/([\w.-]+)", body):
            assert (path.parent / match.group(0)).exists(), (
                f"{path.relative_to(ROOT)} references missing {match.group(0)}"
            )


@pytest.mark.parametrize("directory", DIRS, ids=_id)
async def test_mcp_servers_list_their_tools(directory: Path) -> None:
    readme = (directory / "README.md").read_text(encoding="utf-8")
    for path in sorted(directory.rglob("*_server.py")):
        client = MCPClient(
            MCPServerConfig(name=path.stem, command=sys.executable, args=[str(path)])
        )
        try:
            tools = await client.connect()
        finally:
            await client.disconnect()
        assert tools, f"{path.relative_to(ROOT)} lists no tools"
        for tool in tools:
            assert tool.name in readme, f"{path.relative_to(ROOT)}: tool {tool.name} is not in the README"


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_guard_paths_copies_are_byte_identical(directory: Path) -> None:
    """A shipped copy that drifts from the skill's script documents a hook nobody has."""
    for path in sorted(directory.rglob("guard-paths.sh")):
        assert path.read_bytes() == GUARD_PATHS.read_bytes(), (
            f"{path.relative_to(ROOT)} differs from {GUARD_PATHS.relative_to(ROOT)}"
        )


# --- the index -----------------------------------------------------------------------


def _index_rows() -> list[tuple[str, str, list[str], str]]:
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    begin, end = text.index("<!-- index:begin -->"), text.index("<!-- index:end -->")
    rows: list[tuple[str, str, list[str], str]] = []
    for line in text[begin:end].splitlines():
        match = INDEX_ROW.match(line)
        if match:
            name, target, tags, summary = match.groups()
            rows.append((name, target, [t.strip() for t in tags.split(",") if t.strip()], summary.strip()))
    return rows


def test_index_rows_match_indexed_dirs() -> None:
    rows = _index_rows()
    assert [name for name, *_ in rows] == [d.name for d in INDEXED]
    for name, target, tags, summary in rows:
        assert target == name, f"index row {name} links to {target}/"
        assert tags == list(front_matter(EXAMPLES / name / "README.md")["tags"]), (
            f"index row {name}: tags differ from the README's front matter"
        )
        assert summary, f"index row {name} has no summary"


def test_every_tag_is_used() -> None:
    if not INDEXED:
        pytest.skip("no indexed examples yet; the vocabulary is unused by construction")
    used = {t for d in INDEXED for t in front_matter(d / "README.md")["tags"]}
    assert used == TAGS, f"unused tags: {sorted(TAGS - used)}"


# --- block roles ---------------------------------------------------------------------


@pytest.mark.parametrize("b", of_role("file"), ids=_block_id)
def test_file_blocks_equal_the_shipped_file(b: Block) -> None:
    shipped = EXAMPLES / b.example / b.attrs["file"]
    assert shipped.is_file(), f"{b.location}: {b.attrs['file']} is not shipped"
    assert b.body.rstrip("\n") == shipped.read_text(encoding="utf-8").rstrip("\n"), (
        f"{b.location}: the block differs from {shipped.relative_to(ROOT)}"
    )


@pytest.mark.parametrize("b", of_role("config"), ids=_block_id)
def test_config_blocks_validate(b: Block) -> None:
    raw = yaml.safe_load(b.body)
    assert isinstance(raw, dict) and raw, f"{b.location}: not a mapping"
    Config.model_validate(raw)
    for key in flatten_keys(raw):
        assert key in DESCRIPTIONS, f"{b.location}: {key} is not a documented key"


@pytest.mark.parametrize("b", of_role("project"), ids=_block_id)
def test_project_blocks_validate(b: Block) -> None:
    raw = yaml.safe_load(b.body)
    assert isinstance(raw, dict) and raw, f"{b.location}: not a mapping"
    Config.model_validate(raw)
    Config.model_validate(strip_gated(raw))
    if "plain" not in b.attrs:
        assert not extract_manifest(raw, Path("/x")).is_empty, (
            f"{b.location}: a project block with nothing gated wants the `plain` attribute"
        )


@pytest.mark.parametrize("b", of_role("mcp"), ids=_block_id)
def test_mcp_blocks_round_trip(b: Block, tmp_path: Path) -> None:
    first = tmp_path / "mcp_servers.yaml"
    first.write_text(b.body, encoding="utf-8")
    loaded = load_server_configs(first)
    assert loaded, f"{b.location}: no server loads from this block"
    second = tmp_path / "again.yaml"
    save_server_configs(second, loaded)
    assert [c.name for c in load_server_configs(second)] == [c.name for c in loaded]


@pytest.mark.parametrize("b", of_role("tui"), ids=_block_id)
def test_tui_blocks_name_real_commands(b: Block) -> None:
    named = [line.split()[0][1:] for line in b.body.splitlines() if line.startswith("/")]
    assert named, f"{b.location}: no /command lines"
    for name in named:
        assert COMMANDS.find(name) is not None, f"{b.location}: /{name} is not a TUI command"


# --- the template, end to end ----------------------------------------------------------


class TestTemplate:
    """The template's run blocks through `scripted_cli`, which proves the fixture and
    every helper on the way: materialise, with_test_provider, block, argv, output,
    assert_output."""

    def test_template_run_block_executes_through_the_scripted_cli(
        self, scripted_cli, example_workspace, isolated_home: Path
    ) -> None:  # type: ignore[no-untyped-def]
        ws = example_workspace("_template")
        assert (ws / ".ramp.yaml").is_file() and (ws / "template_server.py").is_file()
        assert (isolated_home / "config.yaml").is_file()
        provider = scripted_cli("_template", text_turn("hello from the template"), workspace=ws)
        rewritten = yaml.safe_load((isolated_home / "config.yaml").read_text(encoding="utf-8"))
        assert rewritten["providers"] == [{"name": "test", "url": "http://test.invalid"}]
        assert rewritten["model"]["default"] == "test/test" and rewritten["model"]["roles"] == {}
        assert rewritten["agent"]["max_iterations"] == 20, "everything else is kept"

        result = CliRunner().invoke(app, argv(block("_template", "hello")))
        assert result.exit_code == 0, result.output
        assert provider.turns == 1
        assert_output(output("_template", "hello"), result.output)

    def test_template_json_block_matches_the_stream(self, scripted_cli, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        ws = tmp_path / "ws"
        scripted_cli("_template", text_turn("hello"), workspace=ws)
        result = CliRunner().invoke(app, argv(block("_template", "json")))
        assert result.exit_code == 0, result.output
        assert_output(output("_template", "json"), result.output)

    def test_template_config_block_shows_the_project_override(
        self, scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        ws = example_workspace("_template")
        scripted_cli("_template", workspace=ws)
        monkeypatch.chdir(ws)
        result = CliRunner().invoke(app, argv(block("_template", "config")))
        assert result.exit_code == 0, result.output
        assert_output(output("_template", "config"), result.output)
        assert "template-hook" not in result.output, "an untrusted project's hooks never load"

    def test_scripted_completer_answers_whole(self, scripted_completer, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        ws = tmp_path / "ws"
        seen = scripted_completer("_template", "hello from the completer", workspace=ws)
        result = CliRunner().invoke(app, argv(block("_template", "hello")))
        assert result.exit_code == 0, result.output
        assert "hello from the completer" in result.output
        assert seen and seen[0].get("stream") is True

    async def test_fake_mcp_http_server_speaks_the_wire(self, fake_mcp_http_server) -> None:  # type: ignore[no-untyped-def]
        server = fake_mcp_http_server(sse=True)
        client = server.client()
        try:
            tools = await client.connect()
            assert [t.name for t in tools] == ["echo"]
            assert await client.call("echo", {"message": "hi"}) == "hi"
        finally:
            await client.disconnect()
        assert server.calls == 1 and server.deleted == ["sess-1"]

    def test_example_workspace_makes_a_repository_when_git_is_needed(
        self, example_workspace, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        import tests.examples.conftest as fixtures

        monkeypatch.setattr(
            fixtures, "front_matter", lambda _readme: {"needs": ["git"], "tags": [], "title": "", "tested-by": ""}
        )
        ws = example_workspace("_template")
        log = subprocess.run(
            ["git", "log", "--format=%ae"], cwd=ws, check=True, capture_output=True, text=True
        )
        assert log.stdout.split() == ["t@example.invalid"]


class TestHelpers:
    def test_with_test_provider_from_nothing(self) -> None:
        raw = yaml.safe_load(with_test_provider(""))
        assert raw == {
            "providers": [{"name": "test", "url": "http://test.invalid"}],
            "model": {"default": "test/test", "roles": {}},
        }

    def test_argv_strips_prompts_joins_continuations_and_fills_placeholders(self) -> None:
        b = Block("x", EXAMPLES / "x" / "README.md", 1, "bash", {"run": "", "id": "a"},
                  "# a comment\n$ RAMP_HOME=/tmp/h ramp goal \"lower it\" \\\n    -C <DIR> --metric 'python bench.py' | tee log\n")
        assert argv(b, DIR="/work") == ["goal", "lower it", "-C", "/work", "--metric", "python bench.py"]
        with pytest.raises(KeyError, match="<DIR>"):
            argv(b)

    def test_ramp_segments_finds_every_ramp_command_on_a_line(self) -> None:
        assert ramp_segments("ramp models && ramp tools; echo done || ramp check .\n") == [
            ["models"], ["tools"], ["check", "."],
        ]
        assert ramp_segments("echo 'fix it' | ramp run --json 2>&1\n") == [["run", "--json", "2>"]]

    def test_block_prefers_the_run_block_when_run_and_output_share_an_id(self) -> None:
        assert block("_template", "hello").role == "run"
        assert output("_template", "hello").role == "output"
        with pytest.raises(LookupError):
            block("_template", "no-such-id")

    def test_assert_output_names_the_block_and_honours_the_wildcard(self) -> None:
        b = Block("x", EXAMPLES / "x" / "README.md", 7, "text", {"output": "", "id": "o"}, "one\n…\nthree\n")
        assert_output(b, "one\ntwo\nthree\n")
        with pytest.raises(AssertionError, match=re.escape("examples/x/README.md:7")):
            assert_output(b, "three\none\n")
        j = Block("x", EXAMPLES / "x" / "README.md", 9, "json", {"output": "", "id": "j"}, '{"a": 1}\n{"b": [1]}\n')
        assert_output(j, 'noise\n{"a": 1, "z": 0}\n{"b": [1, 2]}\n')
        with pytest.raises(AssertionError, match=re.escape("README.md:9")):
            assert_output(j, '{"b": [1]}\n{"a": 1}\n')

    def test_flatten_keys_follows_the_parent_skip_rule(self) -> None:
        raw = {
            "providers": [{"name": "x"}],
            "model": {"default": "a/b", "roles": {"main": ["a/b"]}, "role_effort": {"main": "low"}},
            "permission": {"rules": [{"action": "write"}], "mode": "safe"},
            "agent": {"max_iterations": 3},
        }
        assert flatten_keys(raw) == [
            "agent.max_iterations", "model.default", "permission.mode", "permission.rules", "providers",
        ]

    def test_an_untagged_fence_is_named_by_file_and_line(self, tmp_path: Path) -> None:
        readme = tmp_path / "broken" / "README.md"
        readme.parent.mkdir()
        readme.write_text("# x\n\n```bash\nramp models\n```\n\n```bash run doc id=a\nramp tools\n```\n")
        found = blocks(readme)
        assert [b.line for b in found] == [3, 7]
        assert validate(found[0]) is not None and "no role" in validate(found[0])  # type: ignore[operator]
        assert validate(found[1]) is not None and "more than one role" in validate(found[1])  # type: ignore[operator]
        with pytest.raises(ValueError, match=re.escape("README.md:3")):
            _ = found[0].role


@pytest.mark.parametrize("directory", DIRS, ids=_id)
def test_project_config_files_are_not_ignored(directory: Path) -> None:
    """`.ramp.yaml` and `.ramp/` are ignored everywhere else in the checkout; the
    negations in .gitignore re-admit them under examples/, and this is the proof --
    a dropped negation would make every example's project config vanish from a diff."""
    shipped = [
        p for p in directory.rglob("*")
        if p.is_file() and (p.name == ".ramp.yaml" or ".ramp" in p.relative_to(directory).parts)
    ]
    for path in shipped:
        result = subprocess.run(
            ["git", "check-ignore", "-q", str(path.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True,
        )
        assert result.returncode == 1, f"{path.relative_to(ROOT)} is ignored: {result.stdout}"
