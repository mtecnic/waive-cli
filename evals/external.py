"""Tasks from a directory, so the corpus can grow without editing Python.

    evals/run.py --tasks-dir path/to/tasks

Each task is a directory holding `task.yaml`:

    name: fix-off-by-one            # defaults to the directory name
    prompt: The pager skips the last item. Fix it.
    check: python -m pytest -q      # exit 0 means pass, run in the workspace
    max_seconds: 300
    files: files/                   # copied in as the workspace (default: files/)
    repo: https://github.com/o/r    # or clone this instead...
    commit: 0123abcd                #   ...at this commit
    setup: pip install -e .         # then run this, once
    needs: [node, cargo]            # programs that must be on PATH, else skipped
    goal_until: python -m pytest -q # multi-turn, like `ramp goal --until`
    script:                         # a recorded model, for --scripted
      - tool: write_file
        args: {path: a.py, content: "..."}
      - text: done

The check decides, never the agent's account of its work.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from evals.tasks import Task, TaskResult

CHECK_TIMEOUT = 600.0


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _commit_all(root: Path) -> None:
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "config", "user.email", "eval@ramp")
    _git(root, "config", "user.name", "eval")
    _git(root, "add", "-A")
    subprocess.run(["git", "commit", "-qm", "initial", "--allow-empty"], cwd=root, check=True, capture_output=True)


def _check(command: str, timeout: float) -> Any:
    def check(root: Path) -> TaskResult:
        try:
            done = subprocess.run(
                command, shell=True, cwd=root, capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return TaskResult(False, f"`{command}` timed out after {timeout:.0f}s")
        tail = (done.stdout + done.stderr).strip()[-1500:]
        return TaskResult(done.returncode == 0, f"`{command}` exited {done.returncode}\n{tail}")

    return check


def load_task(directory: Path) -> Task:
    spec = yaml.safe_load((directory / "task.yaml").read_text(encoding="utf-8")) or {}
    if not isinstance(spec, dict) or not spec.get("prompt") or not spec.get("check"):
        raise ValueError(f"{directory}/task.yaml needs at least `prompt` and `check`")
    files = directory / str(spec.get("files") or "files")
    repo, commit, setup = spec.get("repo"), spec.get("commit"), spec.get("setup")
    needs = [str(n) for n in spec.get("needs") or []]

    def prepare(root: Path) -> None:
        if repo:
            subprocess.run(["git", "clone", "--quiet", str(repo), str(root)], check=True, capture_output=True)
            if commit:
                _git(root, "checkout", "--quiet", str(commit))
        elif files.is_dir():
            shutil.copytree(files, root, dirs_exist_ok=True)
        if setup:
            subprocess.run(str(setup), shell=True, cwd=root, check=True, capture_output=True, timeout=CHECK_TIMEOUT)
        _commit_all(root)

    def available() -> str | None:
        missing = [n for n in needs if shutil.which(n) is None]
        return f"needs {', '.join(missing)} on PATH" if missing else None

    script = spec.get("script")
    return Task(
        name=str(spec.get("name") or directory.name),
        prompt=str(spec["prompt"]),
        files={},
        check=_check(str(spec["check"]), float(spec.get("check_timeout") or CHECK_TIMEOUT)),
        description=str(spec.get("description") or ""),
        max_seconds=float(spec.get("max_seconds") or 300.0),
        tags=[str(t) for t in spec.get("tags") or []],
        goal_until=str(spec["goal_until"]) if spec.get("goal_until") else None,
        goal_turns=int(spec.get("goal_turns") or 10),
        available=available if needs else None,
        prepare=prepare,
        script=list(script) if isinstance(script, list) else None,
    )


def load_dir(root: Path) -> list[Task]:
    """Every task under ``root``, in name order. A malformed one fails loudly."""
    return [load_task(d) for d in sorted(p.parent for p in root.glob("*/task.yaml"))]


__all__ = ["load_dir", "load_task"]
