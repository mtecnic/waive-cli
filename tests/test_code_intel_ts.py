"""code_intel on JavaScript and TypeScript, through the TypeScript language service.

The model called code_intel on `.js` files four times in ten in the month before this,
and every call was refused. Two halves are tested here:

- The protocol, against a stand-in service written at the byte level: ids, concurrent
  questions, a child that dies, shutdown that releases the transport (invariant 10).
- The answers, against the real TypeScript language service on a plain-JS project --
  the case `findReferences` gets wrong alone, because asked from a declaration it never
  crosses `module.exports = { name }`. Runs wherever a `typescript` package is present.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.file import code_intel_ts
from ramp.file.code_intel import CodeIntelError
from ramp.file.code_intel_ts import PINNED_TYPESCRIPT, TsService, find_typescript
from ramp.file.concurrency import FileStateCache
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")

TOOLS = Path.home() / ".ramp" / "cache" / "tools"


def _real_typescript() -> Path | None:
    cached = TOOLS / f"typescript-{PINNED_TYPESCRIPT}" / "node_modules" / "typescript"
    return cached if (cached / "package.json").is_file() else None


needs_typescript = pytest.mark.skipif(
    shutil.which("node") is None or _real_typescript() is None,
    reason=f"no typescript {PINNED_TYPESCRIPT} in {TOOLS}",
)


def _package(root: Path, version: str) -> Path:
    package = root / "node_modules" / "typescript"
    package.mkdir(parents=True)
    (package / "package.json").write_text(f'{{"name": "typescript", "version": "{version}"}}')
    return package


class TestWhichTypescript:
    def test_the_projects_own_is_preferred(self, tmp_path: Path) -> None:
        package = _package(tmp_path, "5.4.5")
        assert find_typescript(tmp_path / "src", tmp_path / "tools") == package

    def test_typescript_7_is_answered_by_the_pin(self, tmp_path: Path) -> None:
        """7 is the Go port; its npm package has no LanguageService to load."""
        _package(tmp_path, "7.0.2")
        tools = tmp_path / "tools"
        assert find_typescript(tmp_path, tools) is None
        pinned = _package(tools / f"typescript-{PINNED_TYPESCRIPT}", PINNED_TYPESCRIPT)
        assert find_typescript(tmp_path, tools) == pinned


# A stand-in for ts_service.mjs: same protocol, canned answers. `slow` answers after the
# next request arrives, which proves replies are matched by id and not by order; `die`
# exits without answering.
FAKE_SERVICE = """
import readline from "node:readline";
const rl = readline.createInterface({ input: process.stdin });
let held = null;
rl.on("line", (line) => {
  const r = JSON.parse(line);
  if (r.symbol === "die") process.exit(3);
  const reply = r.op === "rename"
    ? { id: r.id, ok: true, files: { [r.file]: "const b = 1;\\r\\nb;\\r\\n" } }
    : r.symbol === "bad"
      ? { id: r.id, ok: false, error: "no symbol here" }
      : { id: r.id, ok: true, locations: [{ file: r.file, line: r.line, column: r.column, code: r.symbol }] };
  if (r.symbol === "slow") { held = reply; return; }
  process.stdout.write(JSON.stringify(reply) + "\\n");
  if (held) { process.stdout.write(JSON.stringify(held) + "\\n"); held = null; }
});
"""


@pytest.fixture
async def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    script = tmp_path / "fake_service.mjs"
    script.write_text(FAKE_SERVICE)
    monkeypatch.setattr(code_intel_ts, "_SCRIPT", script)
    tools = tmp_path / "tools"
    _package(tools / f"typescript-{PINNED_TYPESCRIPT}", PINNED_TYPESCRIPT)
    service = TsService(tools_dir=tools)
    yield service
    await service.aclose()


@needs_node
class TestTheProtocol:
    async def test_replies_are_matched_by_id_not_order(self, fake: TsService, tmp_path: Path) -> None:
        import asyncio

        f = tmp_path / "a.js"
        slow, quick = await asyncio.gather(
            fake.references(tmp_path, f, 1, 0, "slow"),
            fake.references(tmp_path, f, 2, 0, "quick"),
        )
        assert [loc.code for loc in slow] == ["slow"]
        assert [loc.code for loc in quick] == ["quick"]

    async def test_an_error_reply_is_a_code_intel_error(self, fake: TsService, tmp_path: Path) -> None:
        with pytest.raises(CodeIntelError, match="no symbol here"):
            await fake.definition(tmp_path, tmp_path / "a.js", 1, 0, "bad")

    async def test_a_dead_child_fails_the_question_and_the_next_one_restarts(
        self, fake: TsService, tmp_path: Path
    ) -> None:
        with pytest.raises(CodeIntelError, match="exited"):
            await fake.definition(tmp_path, tmp_path / "a.js", 1, 0, "die")
        found = await fake.definition(tmp_path, tmp_path / "a.js", 1, 0, "again")
        assert [loc.code for loc in found] == ["again"]

    async def test_rename_text_comes_back_with_plain_newlines(self, fake: TsService, tmp_path: Path) -> None:
        """The writer re-applies the file's own line endings; CRLF here would double."""
        changed = await fake.rename(tmp_path, tmp_path / "a.js", 1, 6, "a", "b")
        assert list(changed.values()) == ["const b = 1;\nb;\n"]

    async def test_aclose_is_idempotent_and_releases_the_child(self, fake: TsService, tmp_path: Path) -> None:
        await fake.definition(tmp_path, tmp_path / "a.js", 1, 0, "x")
        process = fake._process
        await fake.aclose()
        await fake.aclose()
        assert process is not None and process.returncode is not None


# --- the real language service -------------------------------------------------------

def _plain_js(root: Path) -> Path:
    (root / "src").mkdir()
    (root / "src" / "score.js").write_text(
        "function computeScore(hits, misses) {\n  return hits * 10 - misses * 3;\n}\n\n"
        "module.exports = { computeScore };\n"
    )
    (root / "src" / "round.js").write_text(
        "const { computeScore } = require('./score');\n\n"
        "function finishRound(state) {\n  return computeScore(state.hits, state.misses);\n}\n\n"
        "module.exports = { finishRound };\n"
    )
    (root / "src" / "board.js").write_text(
        "const score = require('./score');\n\n"
        "// computeScore ranks players; see score.js\n"
        "function rank(a, b) {\n  return score.computeScore(b, 0) - score.computeScore(a, 0);\n}\n\n"
        "module.exports = { rank };\n"
    )
    (root / "src" / "legacy.js").write_text(
        "function computeScore(points) {\n  return points * 2;\n}\n\n"
        "module.exports = { replay: (p) => computeScore(p) };\n"
    )
    return root


def _context(workdir: Path, service: TsService) -> ToolContext:
    return ToolContext(
        session_id="s",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        file_state=FileStateCache(),
        ts_service=service,
    )


@pytest.fixture
async def real(tmp_path: Path):  # type: ignore[no-untyped-def]
    service = TsService(tools_dir=TOOLS)
    yield service
    await service.aclose()


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.discover()
    return reg


@needs_typescript
class TestPlainJavaScript:
    async def test_references_from_the_declaration_reach_every_importer(
        self, real: TsService, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        root = _plain_js(tmp_path)
        result = await registry.execute(
            "code_intel",
            {"action": "references", "path": "src/score.js", "line": 1, "symbol": "computeScore"},
            _context(root, real),
        )
        assert not result.is_error, result.content
        places = [line.split(":")[0] for line in result.content.splitlines()]
        assert places.count("src/score.js") == 2
        assert places.count("src/round.js") == 2
        assert places.count("src/board.js") == 2  # the comment is not a reference
        assert "src/legacy.js" not in places

    async def test_rename_reaches_importers_and_spares_the_unrelated_local(
        self, real: TsService, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        root = _plain_js(tmp_path)
        legacy = (root / "src" / "legacy.js").read_bytes()
        result = await registry.execute(
            "code_intel",
            {"action": "rename", "path": "src/score.js", "line": 1, "symbol": "computeScore",
             "new_name": "scoreRound"},
            _context(root, real),
        )
        assert not result.is_error, result.content
        assert "module.exports = { scoreRound };" in (root / "src" / "score.js").read_text()
        assert "const { scoreRound } = require" in (root / "src" / "round.js").read_text()
        board = (root / "src" / "board.js").read_text()
        assert "score.scoreRound(b, 0) - score.scoreRound(a, 0)" in board
        assert "// computeScore ranks players" in board  # comments are not renamed
        assert (root / "src" / "legacy.js").read_bytes() == legacy

    async def test_definition_follows_require(
        self, real: TsService, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        root = _plain_js(tmp_path)
        result = await registry.execute(
            "code_intel",
            {"action": "definition", "path": "src/round.js", "line": 4, "symbol": "computeScore"},
            _context(root, real),
        )
        assert result.content.startswith("src/score.js:1:")

    async def test_crlf_files_keep_their_line_endings(
        self, real: TsService, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        (tmp_path / "a.ts").write_bytes(b"export const value = 1;\r\nexport const twice = value * 2;\r\n")
        result = await registry.execute(
            "code_intel",
            {"action": "rename", "path": "a.ts", "line": 1, "symbol": "value", "new_name": "amount"},
            _context(tmp_path, real),
        )
        assert not result.is_error, result.content
        assert (tmp_path / "a.ts").read_bytes() == (
            b"export const amount = 1;\r\nexport const twice = amount * 2;\r\n"
        )
