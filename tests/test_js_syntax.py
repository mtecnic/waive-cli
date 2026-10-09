"""The JavaScript check reads a file the way Node would run it.

It piped the text to `node --check -`, and stdin is CommonJS: every ES module failed
on its first `import`, and the message kept was stderr's last line -- Node's version
banner. All 104 JavaScript warnings in one machine's log read "syntax error: Node.js
v24.18.0", on files `node --check <file>` passes. Run against the real `node`.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ramp.file.write import _is_module, validate_syntax

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

ESM = "import fs from 'node:fs';\nimport path from 'node:path';\nexport const n = fs.existsSync(path.sep);\n"


def test_a_valid_es_module_passes(tmp_path: Path) -> None:
    assert validate_syntax(tmp_path / "tool.mjs", ESM) is None


def test_a_js_file_in_a_module_package_is_a_module(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"type": "module"}))
    (tmp_path / "src").mkdir()
    assert _is_module(tmp_path / "src" / "game.js")
    assert validate_syntax(tmp_path / "src" / "game.js", ESM) is None


def test_a_real_error_names_its_line_and_what_is_wrong(tmp_path: Path) -> None:
    issue = validate_syntax(tmp_path / "broken.mjs", "import fs from 'node:fs';\nconst x = {;\n")
    assert issue is not None and issue.line == 2
    assert issue.message == "SyntaxError: Unexpected token ';'"
    assert "Node.js v" not in issue.describe()


def test_commonjs_is_checked_as_commonjs(tmp_path: Path) -> None:
    assert not _is_module(tmp_path / "x.cjs")
    assert validate_syntax(tmp_path / "ok.cjs", "const fs = require('fs');\nmodule.exports = fs;\n") is None
    issue = validate_syntax(tmp_path / "bad.js", "const a = require('fs');\nfunction (\n")
    assert issue is not None and issue.line == 2 and "function name" in issue.message


def test_a_js_file_with_no_package_json_is_commonjs(tmp_path: Path) -> None:
    assert not _is_module(tmp_path / "loose.js")
