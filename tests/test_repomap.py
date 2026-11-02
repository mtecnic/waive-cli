"""The ranked repository map in the system prompt."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ramp.context.builder import ContextBuilder
from ramp.context.repomap import budget_for, build_map, symbols_of


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(workspace: Path) -> Path:
    git(workspace, "init", "-q", "-b", "main")
    git(workspace, "config", "user.email", "t@example.invalid")
    git(workspace, "config", "user.name", "T")
    (workspace / "core.py").write_text(
        "LIMIT = 3\n\nclass Engine:\n    def __init__(self, n):\n        pass\n    def run(self, steps, *, fast=False):\n        pass\n    def _hidden(self):\n        pass\n\ndef start(engine, **opts):\n    pass\n"
    )
    (workspace / "quiet.py").write_text("def unused():\n    pass\n")
    (workspace / "web.ts").write_text("export function serve(port: number) {}\nexport class Router {}\nexport const handler = () => 1\n")
    (workspace / "main.go").write_text("package main\n\ntype Server struct{}\n\nfunc (s *Server) Handle(w int) {}\nfunc main() {}\n")
    (workspace / "lib.rs").write_text("pub struct Pool;\npub fn spawn(n: usize) -> Pool { Pool }\nfn private() {}\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "one")
    for n in range(3):
        (workspace / "core.py").write_text((workspace / "core.py").read_text() + f"\n# change {n}\n")
        git(workspace, "commit", "-qam", f"touch core {n}")
    return workspace


def test_each_language_gives_its_definitions(repo: Path) -> None:
    assert symbols_of(repo / "core.py") == ["LIMIT", "class Engine: __init__, run", "def start(engine, **opts)"]
    assert symbols_of(repo / "web.ts") == ["serve(port: number)", "Router", "handler"]
    assert symbols_of(repo / "main.go") == ["Server", "Handle(w int)", "main()"]
    assert symbols_of(repo / "lib.rs") == ["Pool", "spawn(n: usize)"]


def test_the_busiest_file_comes_first(repo: Path) -> None:
    text = build_map(repo, 5000)
    assert text.splitlines()[0] == "core.py"
    assert "quiet.py" in text


def test_the_budget_is_a_ceiling_and_says_what_it_left_out(repo: Path) -> None:
    text = build_map(repo, 120)
    assert len(text) <= 120 + 120  # the last line is the note, which may run over a little
    assert "more file(s)" in text


def test_the_same_tree_gives_the_same_map(repo: Path) -> None:
    assert build_map(repo, 3000) == build_map(repo, 3000)


def test_budget_scales_with_the_window() -> None:
    assert budget_for(None, 3.5) == 4000
    assert budget_for(16_000, 3.5) == 2240
    assert budget_for(1_000_000, 3.5) == 12_000
    assert budget_for(2_000, 3.5) == 1_500


async def test_the_prompt_carries_it_and_a_question_answering_subagent_does_not(repo: Path) -> None:
    main = ContextBuilder(workdir=repo, repo_map_budget=3000)
    prompt = await main.build()
    assert "<repo-map>" in prompt or "repo-map" in prompt
    assert "class Engine" in prompt
    reader = ContextBuilder(workdir=repo, repo_map_budget=3000, subagent=True)
    assert "class Engine" not in await reader.build()
    off = ContextBuilder(workdir=repo)
    assert "class Engine" not in await off.build()
