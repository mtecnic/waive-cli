"""The GitHub Action's one step: build the `waive` command from the inputs, run it, and
turn its final JSON line into step outputs. Standard library only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid


def command_line(env: dict[str, str]) -> tuple[list[str], str | None]:
    """The ramp argv for these inputs, and what to send on stdin."""
    command = env.get("COMMAND", "run") or "run"
    model = ["-m", env["MODEL"]] if env.get("MODEL") else []
    until = ["--until", env["UNTIL"]] if env.get("UNTIL") else []
    if command == "review":
        argv = ["waive", "review", "--json", "--fail-on", env.get("FAIL_ON") or "never", *model]
        if env.get("BASE"):
            argv += ["--base", env["BASE"]]
        if env.get("POST", "false").lower() == "true":
            argv.append("--post")
        return argv, None
    if command == "fix-ci":
        if not env.get("LOG_FILE"):
            raise SystemExit("fix-ci needs the log-file input")
        return ["waive", "fix-ci", "--json", "--log", env["LOG_FILE"], "--mode", env.get("MODE") or "auto", *model, *until], None
    if command != "run":
        raise SystemExit(f"unknown command {command!r}: run, review or fix-ci")
    if not env.get("PROMPT"):
        raise SystemExit("run needs the prompt input")
    return ["waive", "run", "--json", "--mode", env.get("MODE") or "auto", *model, *until], env["PROMPT"]


def outputs(command: str, stdout: str) -> dict[str, str]:
    """Step outputs from what ramp printed."""
    if command == "review":
        try:
            review = json.loads(stdout[stdout.index("{"):])
        except ValueError:
            return {"outcome": "error", "text": stdout[-2000:], "files-changed": ""}
        lines = [review.get("summary", "")] + [
            f"- {f['severity']} {f['file']}{':' + str(f['line']) if f.get('line') else ''} — {f['title']}"
            for f in review.get("findings", [])
        ]
        return {"outcome": "ok", "text": "\n".join(lines).strip(), "files-changed": ""}
    summary: dict[str, object] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "summary":
            summary = event
    return {
        "outcome": str(summary.get("outcome", "error")),
        "text": str(summary.get("text") or ""),
        "files-changed": "\n".join(str(f) for f in summary.get("files_changed") or []),  # type: ignore[union-attr]
    }


def write_outputs(values: dict[str, str], path: str) -> None:
    with open(path, "a", encoding="utf-8") as out:
        for key, value in values.items():
            marker = f"EOF_{uuid.uuid4().hex}"
            out.write(f"{key}<<{marker}\n{value}\n{marker}\n")


def main() -> int:
    env = dict(os.environ)
    argv, stdin = command_line(env)
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    sys.stderr.write(done.stderr)
    values = outputs(env.get("COMMAND", "run") or "run", done.stdout)
    if env.get("GITHUB_OUTPUT"):
        write_outputs(values, env["GITHUB_OUTPUT"])
    print(values["text"])
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
