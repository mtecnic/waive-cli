"""Eval tasks from directories, the Terminal-Bench converter, and the scripted runner."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from evals.adapters.terminal_bench import convert  # noqa: E402
from evals.external import load_dir, load_task  # noqa: E402


def test_a_task_directory_becomes_a_task(tmp_path: Path) -> None:
    task_dir = tmp_path / "t1"
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "files" / "a.txt").write_text("x\n")
    (task_dir / "task.yaml").write_text(yaml.safe_dump({
        "prompt": "do it", "check": "test -e a.txt", "needs": ["definitely-not-a-program"],
    }))
    task = load_task(task_dir)
    assert task.name == "t1" and task.prompt == "do it"
    assert task.available is not None and "definitely-not-a-program" in (task.available() or "")
    root = tmp_path / "ws"
    root.mkdir()
    task.materialise(root)
    assert (root / "a.txt").exists() and (root / ".git").is_dir()
    assert task.check(root).passed


def test_harbor_tasks_hide_tests_and_solution_from_the_agent(tmp_path: Path) -> None:
    src = tmp_path / "tb" / "hello-file"
    (src / "tests").mkdir(parents=True)
    (src / "solution").mkdir()
    (src / "environment").mkdir()
    (src / "instruction.md").write_text("Create hello.txt containing hi.\n")
    (src / "task.toml").write_text("[agent]\ntimeout_sec = 120\n[verifier]\ntimeout_sec = 30\n")
    (src / "tests" / "test.sh").write_text("grep -q hi hello.txt\n")
    (src / "solution" / "solve.sh").write_text("echo hi > hello.txt\n")
    (src / "environment" / "seed.txt").write_text("seed\n")
    target = convert(src, tmp_path / "out")
    spec = yaml.safe_load((target / "task.yaml").read_text())
    assert spec["max_seconds"] == 120 and spec["check_timeout"] == 30
    assert sorted(p.name for p in (target / "files").iterdir()) == ["seed.txt"], "no tests, no solution"
    [task] = load_dir(tmp_path / "out")
    root = tmp_path / "ws"
    root.mkdir()
    task.materialise(root)
    assert not task.check(root).passed
    (root / "hello.txt").write_text("hi\n")
    assert task.check(root).passed


def test_legacy_terminal_bench_layout(tmp_path: Path) -> None:
    src = tmp_path / "old-task"
    src.mkdir()
    (src / "task.yaml").write_text(yaml.safe_dump({"instruction": "Make x.", "max_agent_timeout_sec": 60}))
    (src / "run-tests.sh").write_text("test -e x\n")
    (src / "Dockerfile").write_text("FROM ubuntu\n")
    spec = yaml.safe_load((convert(src, tmp_path / "out") / "task.yaml").read_text())
    assert spec["prompt"] == "Make x." and "container" in spec["tags"]


def test_the_scripted_corpus_passes_end_to_end() -> None:
    """The whole harness with a recorded model: what CI runs on every push."""
    done = subprocess.run(
        [sys.executable, "evals/run.py", "--tasks-dir", "evals/scripted", "--only-dir", "--scripted"],
        cwd=ROOT, capture_output=True, text=True, timeout=300, check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert "3/3 passed" in done.stdout
