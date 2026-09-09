"""examples/archive: a scripted conversation, then the README's own archive commands.

`archive.path` is redirected into tmp through `RAMP_ARCHIVE__PATH` -- env is the
highest config layer, so the shipped `~/archives/ramp` is overridden without editing
the file the README quotes. Everything else is the shipped code: a real git repository
is created, committed to, and pushed into a real bare one.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import argv, assert_output, block, output
from tests.scripted import text_turn

EXAMPLE = "archive"
ANSWER = "Two files changed: the parser and its test."


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def archive_example(scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):  # type: ignore[no-untyped-def]
    """`install()` -> (workspace, archive root). The scripted answer is the README's."""

    def install(**env: str) -> tuple[Path, Path]:
        ws = example_workspace(EXAMPLE)
        scripted_cli(EXAMPLE, text_turn(ANSWER), workspace=ws)
        root = tmp_path / "archive-repo"
        monkeypatch.setenv("RAMP_ARCHIVE__PATH", str(root))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.chdir(ws)
        return ws, root

    return install


def _chat() -> str:
    result = CliRunner().invoke(app, argv(block("archive", "chat")))
    assert result.exit_code == 0, result.output
    assert_output(output("archive", "chat"), result.output)
    return result.output


def test_a_conversation_is_archived_as_one_jsonl_file(archive_example) -> None:  # type: ignore[no-untyped-def]
    _ws, root = archive_example()
    _chat()

    result = CliRunner().invoke(app, argv(block("archive", "sync")))

    assert result.exit_code == 0, result.output
    assert_output(output("archive", "sync"), result.output)
    [session_file] = sorted(root.glob("sessions/default/*/*/*.jsonl"))
    lines = [json.loads(line) for line in session_file.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["kind"] == "session", "the first line describes the session"
    assert any(ANSWER in json.dumps(line) for line in lines[1:]), lines
    assert "archive:" in _git(root, "log", "--oneline")


def test_sync_is_a_no_op_when_nothing_is_pending(archive_example) -> None:  # type: ignore[no-untyped-def]
    """Re-running it must not produce an empty commit on top of the last one."""
    _ws, root = archive_example()
    _chat()
    assert CliRunner().invoke(app, argv(block("archive", "sync"))).exit_code == 0
    commits = _git(root, "log", "--oneline")

    result = CliRunner().invoke(app, argv(block("archive", "sync")))

    assert result.exit_code == 0, result.output
    assert "archive is up to date" in result.output
    assert _git(root, "log", "--oneline") == commits


def test_the_scan_reports_what_is_pending_before_it_is_written(archive_example) -> None:  # type: ignore[no-untyped-def]
    _ws, root = archive_example()
    _chat()

    result = CliRunner().invoke(app, argv(block("archive", "scan")))

    assert result.exit_code == 0, result.output
    assert_output(output("archive", "scan"), result.output)
    assert not root.exists(), "scanning reads the queue; it writes no repository"


def test_status_reports_the_repository_and_an_empty_queue(archive_example) -> None:  # type: ignore[no-untyped-def]
    _ws, _root = archive_example()
    _chat()
    assert CliRunner().invoke(app, argv(block("archive", "sync"))).exit_code == 0

    result = CliRunner().invoke(app, argv(block("archive", "status")))

    assert result.exit_code == 0, result.output
    assert_output(output("archive", "status"), result.output)


def test_a_local_bare_remote_receives_the_commit(archive_example, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """`archive.remote` is a git URL, and a path is one. Both dials are required."""
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True
    )
    _ws, _root = archive_example(RAMP_ARCHIVE__REMOTE=str(remote), RAMP_ARCHIVE__PUSH="true")
    _chat()

    result = CliRunner().invoke(app, argv(block("archive", "sync")))

    assert result.exit_code == 0, result.output
    assert "pushed" in result.output, result.output
    assert "archive:" in _git(remote, "log", "--oneline")
