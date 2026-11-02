"""Terminal-Bench tasks as ramp eval tasks.

    uv run python -m evals.adapters.terminal_bench SRC_DIR OUT_DIR
    uv run python evals/run.py --tasks-dir OUT_DIR --only-dir --model box/qwen3

Two layouts are read:

- Harbor (Terminal-Bench 2): `instruction.md`, `task.toml` (`[agent] timeout_sec`,
  `[verifier] timeout_sec`), `environment/` (a Dockerfile and its context),
  `tests/test.sh`, `solution/` (never copied).
- Terminal-Bench 1: `task.yaml` (`instruction`, `max_agent_timeout_sec`,
  `max_test_timeout_sec`), `run-tests.sh`, `tests/`, `solution.sh` (never copied).

The tests are kept out of the agent's workspace and copied in only for the check, as
the benchmark does. What this cannot reproduce is the task's container: a task whose
Dockerfile installs software, or whose tests assume paths like `/app`, is converted
with `tags: [container]` and a note, and will usually fail outside its image. Run those
in the benchmark's own harness; these conversions are for the tasks that only need the
files they ship.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

HIDDEN = {"solution", "solution.sh", "tests", "run-tests.sh", "task.toml", "task.yaml", "instruction.md"}


def _harbor(src: Path) -> dict[str, Any] | None:
    if not (src / "instruction.md").is_file() or not (src / "tests" / "test.sh").is_file():
        return None
    meta: dict[str, Any] = {}
    if (src / "task.toml").is_file():
        meta = tomllib.loads((src / "task.toml").read_text(encoding="utf-8"))
    return {
        "prompt": (src / "instruction.md").read_text(encoding="utf-8").strip(),
        "agent_timeout": float((meta.get("agent") or {}).get("timeout_sec") or 900),
        "test_timeout": float((meta.get("verifier") or {}).get("timeout_sec") or 600),
        "tests": src / "tests",
        "entry": "test.sh",
        "workspace": src / "environment" if (src / "environment").is_dir() else None,
        "container": (src / "environment" / "Dockerfile").is_file(),
    }


def _legacy(src: Path) -> dict[str, Any] | None:
    if not (src / "task.yaml").is_file() or not (src / "run-tests.sh").is_file():
        return None
    meta = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8")) or {}
    instruction = meta.get("instruction") or meta.get("descriptions", [{}])[0].get("description")
    if not instruction:
        return None
    return {
        "prompt": str(instruction).strip(),
        "agent_timeout": float(meta.get("max_agent_timeout_sec") or 900),
        "test_timeout": float(meta.get("max_test_timeout_sec") or 600),
        "tests": src,
        "entry": "run-tests.sh",
        "workspace": src,
        "container": (src / "Dockerfile").is_file(),
    }


def convert(src: Path, out: Path) -> Path:
    """Write one ramp task for the Terminal-Bench task at ``src``; returns its dir."""
    found = _harbor(src) or _legacy(src)
    if found is None:
        raise ValueError(f"{src} is not a Terminal-Bench task (no instruction.md+tests/test.sh, or task.yaml+run-tests.sh)")
    target = out / src.name
    files = target / "files"
    if target.exists():
        shutil.rmtree(target)
    files.mkdir(parents=True)
    workspace = found["workspace"]
    if workspace is not None:
        for entry in workspace.iterdir():
            if entry.name in HIDDEN or entry.name in ("Dockerfile", "docker-compose.yaml"):
                continue
            (shutil.copytree if entry.is_dir() else shutil.copy2)(entry, files / entry.name)
    tests = target / "tests"
    shutil.copytree(found["tests"], tests, ignore=shutil.ignore_patterns("solution*", "task.yaml", "Dockerfile"))
    entry = found["entry"]
    spec: dict[str, Any] = {
        "name": src.name,
        "prompt": found["prompt"],
        # The tests arrive only now, as the benchmark hands them over after the agent.
        "check": f"rm -rf .tb-tests && cp -r {tests.resolve()} .tb-tests && bash .tb-tests/{entry}",
        "check_timeout": found["test_timeout"],
        "max_seconds": found["agent_timeout"],
        "tags": ["terminal-bench"] + (["container"] if found["container"] else []),
    }
    if found["container"]:
        spec["description"] = (
            "Converted from a task that ships a Dockerfile; its environment is not reproduced here."
        )
    (target / "task.yaml").write_text(yaml.safe_dump(spec, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, help="A task directory, or a directory of them")
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    candidates = [args.source] if (args.source / "instruction.md").exists() or (args.source / "task.yaml").exists() else sorted(p for p in args.source.iterdir() if p.is_dir())
    converted = skipped = 0
    for src in candidates:
        try:
            convert(src, args.out)
            converted += 1
        except ValueError as exc:
            print(f"skipped: {exc}", file=sys.stderr)
            skipped += 1
    print(f"converted {converted} task(s) into {args.out}" + (f", skipped {skipped}" if skipped else ""))
    return 0 if converted else 1


if __name__ == "__main__":
    raise SystemExit(main())
