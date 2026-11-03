"""`waive review`: the diff, the model's findings, validation, and posting via gh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli import review as reviewing
from ramp.testing.scripted import ScriptedProvider, install, scripted_config, text_turn

ANSWER = """Looked at it.
```json
{"summary": "Adds a divide helper.", "findings": [
  {"file": "b/calc.py", "line": 2, "severity": "high", "title": "Division by zero", "body": "divide(1, 0) raises."},
  {"file": "calc.py", "line": null, "severity": "weird", "title": "No tests"},
  {"title": "missing a file"}
]}
```"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(workspace: Path) -> Path:
    git(workspace, "init", "-q", "-b", "main")
    git(workspace, "config", "user.email", "t@example.invalid")
    git(workspace, "config", "user.name", "T")
    (workspace / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "base")
    git(workspace, "checkout", "-q", "-b", "feature")
    (workspace / "calc.py").write_text("def divide(a, b):\n    return a / b\n")
    return workspace


def test_the_answer_is_validated_and_ordered() -> None:
    review = reviewing.parse(ANSWER, "main")
    assert review.summary == "Adds a divide helper."
    assert [(f.file, f.line, f.severity) for f in review.findings] == [
        ("calc.py", 2, "high"), ("calc.py", None, "medium"),
    ], "b/ is stripped, an unknown severity is medium, a finding with no file is dropped"
    assert review.worst() == "high"


def test_prose_instead_of_json_is_an_error() -> None:
    with pytest.raises(reviewing.ReviewError):
        reviewing.parse("Looks good to me!", "main")


def test_the_diff_includes_uncommitted_work(repo: Path) -> None:
    base, diff = reviewing.collect_diff(repo, None)
    assert base == "main"
    assert "+def divide" in diff


def test_a_huge_diff_is_cut_and_the_model_told() -> None:
    prompt = reviewing.prompt_for("main", "x" * (reviewing.DIFF_LIMIT + 10))
    assert "only the first" in prompt


def test_posting_makes_one_review_with_inline_comments(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "gh.log"
    fake = tmp_path / "gh"
    fake.write_text(f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
stdin = sys.stdin.read() if "--input" in args else ""
open({str(log)!r}, "a").write(json.dumps({{"args": args, "stdin": stdin}}) + "\\n")
if args[:2] == ["repo", "view"]: print(json.dumps({{"nameWithOwner": "o/r"}}))
elif args[:2] == ["pr", "view"]: print(json.dumps({{"number": 7}}))
else: print(json.dumps({{"html_url": "https://github.com/o/r/pull/7#review"}}))
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    url = reviewing.post(reviewing.parse(ANSWER, "main"), repo, gh=str(fake))
    assert url.endswith("#review")
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    api = calls[-1]
    assert api["args"][:4] == ["api", "--method", "POST", "repos/o/r/pulls/7/reviews"]
    body = json.loads(api["stdin"])
    assert body["event"] == "COMMENT"
    assert [c["path"] for c in body["comments"]] == ["calc.py"], "only findings with a line go inline"
    assert "Division by zero" in body["body"]


def test_the_command_reviews_read_only(repo: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ramp.cli import main as cli
    from ramp.cli.runtime import Runtime

    (isolated_home / "config.yaml").write_text(scripted_config())
    provider = ScriptedProvider(text_turn(ANSWER))
    original = Runtime.create

    async def create(*args, **kwargs):  # type: ignore[no-untyped-def]
        runtime = await original(*args, **kwargs)
        install(runtime, provider)
        return runtime

    monkeypatch.setattr(Runtime, "create", create)
    result = CliRunner().invoke(cli.app, ["review", "-C", str(repo), "--json", "--fail-on", "high"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout[result.stdout.index("{"):])
    assert payload["findings"][0]["title"] == "Division by zero"
    offered = provider.tools_offered(0)
    # Plan mode: delete_file withheld; write_file and patch reach only the plan notes.
    assert "delete_file" not in offered
    assert os.path.exists(repo / "calc.py")
