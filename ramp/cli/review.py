"""`waive review`: a code review of the current branch, by the local model, read-only.

The diff is `git diff --merge-base BASE` -- committed and uncommitted work since the
branch left BASE. The agent runs in plan mode: it can read any file to understand a
hunk, and can change nothing. It answers with findings as JSON, which are validated
before anything is printed or posted; a reply that is not valid JSON is reported as
such rather than guessed at.

`--post` turns the findings into one GitHub review on the branch's pull request, with
inline comments where a finding names a line, through `gh` -- ramp holds no GitHub
token of its own.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SEVERITIES = ("high", "medium", "low")
#: The diff the model sees, at most. A review of a diff it cannot see whole is a
#: review of its first part, so the cut is said out loud in the prompt.
DIFF_LIMIT = 120_000

PROMPT = """Review this change as a senior engineer would review a pull request.

Look for correctness bugs first: wrong logic, unhandled errors, broken edge cases,
race conditions, security problems, and tests that do not test what they claim. Read
the surrounding code when a hunk alone does not settle a question. Do not report style
preferences, and do not report anything you have not checked against the code.

Answer with one JSON object in a ```json fenced block and nothing after it:

{{"summary": "<two sentences on the change and its overall state>",
  "findings": [{{"file": "<path as in the diff>", "line": <line number in the new file, or null>,
                "severity": "high" | "medium" | "low", "title": "<one line>",
                "body": "<what is wrong, the input that breaks it, and the fix>"}}]}}

An empty findings list is a valid answer.{cut}

The diff, against {base}:

```diff
{diff}
```
"""


class ReviewError(RuntimeError):
    pass


@dataclass(slots=True)
class Finding:
    file: str
    title: str
    body: str = ""
    severity: str = "medium"
    line: int | None = None


@dataclass(slots=True)
class Review:
    base: str
    summary: str = ""
    findings: list[Finding] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"base": self.base, "summary": self.summary, "findings": [asdict(f) for f in self.findings]}

    def worst(self) -> str | None:
        for severity in SEVERITIES:
            if any(f.severity == severity for f in self.findings):
                return severity
        return None


def _git(workdir: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ReviewError(done.stderr.strip() or f"git {' '.join(args)} failed")
    return done.stdout


def default_base(workdir: Path) -> str:
    """origin's default branch, else main, else master, else the previous commit."""
    try:
        head = _git(workdir, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").strip()
        if head:
            return head.removeprefix("refs/remotes/")
    except ReviewError:
        pass
    for candidate in ("origin/main", "origin/master", "main", "master"):
        try:
            _git(workdir, "rev-parse", "--verify", "--quiet", candidate)
            return candidate
        except ReviewError:
            continue
    return "HEAD~1"


def collect_diff(workdir: Path, base: str | None) -> tuple[str, str]:
    base = base or default_base(workdir)
    diff = _git(workdir, "diff", "--merge-base", base)
    return base, diff


def prompt_for(base: str, diff: str) -> str:
    cut = ""
    if len(diff) > DIFF_LIMIT:
        cut = (
            f"\n\nThe diff is {len(diff):,} characters and only the first {DIFF_LIMIT:,} are "
            "shown; say in the summary that the review covers part of the change."
        )
        diff = diff[:DIFF_LIMIT]
    return PROMPT.format(base=base, diff=diff, cut=cut)


def parse(text: str, base: str) -> Review:
    """The model's answer as a validated `Review`, or `ReviewError` saying why not."""
    fenced = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
    candidates = fenced or re.findall(r"(\{.*\})", text, re.S)
    payload: Any = None
    for candidate in reversed(candidates):
        try:
            payload = json.loads(candidate)
            break
        except ValueError:
            continue
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        raise ReviewError("the model did not answer with the findings JSON")
    findings: list[Finding] = []
    for raw in payload["findings"]:
        if not isinstance(raw, dict) or not raw.get("file") or not raw.get("title"):
            continue
        severity = str(raw.get("severity") or "medium").lower()
        line = raw.get("line")
        findings.append(
            Finding(
                file=str(raw["file"]).removeprefix("b/"),
                title=str(raw["title"]).strip(),
                body=str(raw.get("body") or "").strip(),
                severity=severity if severity in SEVERITIES else "medium",
                line=line if isinstance(line, int) and line > 0 else None,
            )
        )
    order = {s: i for i, s in enumerate(SEVERITIES)}
    findings.sort(key=lambda f: (order[f.severity], f.file, f.line or 0))
    return Review(base=base, summary=str(payload.get("summary") or "").strip(), findings=findings)


def markdown(review: Review) -> str:
    lines = [f"## Review against `{review.base}`", ""]
    if review.summary:
        lines += [review.summary, ""]
    if not review.findings:
        lines.append("No findings.")
        return "\n".join(lines)
    for finding in review.findings:
        where = f"{finding.file}:{finding.line}" if finding.line else finding.file
        lines.append(f"- **{finding.severity}** `{where}` — {finding.title}")
        if finding.body:
            lines += [f"  {line}" for line in finding.body.splitlines()]
    return "\n".join(lines)


def post(review: Review, workdir: Path, *, pr: int | None = None, gh: str = "gh") -> str:
    """One GitHub review on the pull request: the summary as its body, a comment per
    finding that names a line. Returns the review's URL."""
    def run(*args: str, stdin: str | None = None) -> str:
        done = subprocess.run([gh, *args], cwd=workdir, input=stdin, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise ReviewError(f"gh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
        return done.stdout

    repo = json.loads(run("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
    number = pr if pr is not None else int(json.loads(run("pr", "view", "--json", "number"))["number"])
    footer = "\n\n---\n_Reviewed by Waive with a local model._"
    body = {
        "event": "COMMENT",
        "body": markdown(review) + footer,
        "comments": [
            {"path": f.file, "line": f.line, "side": "RIGHT", "body": f"**{f.severity}** — {f.title}\n\n{f.body}"}
            for f in review.findings
            if f.line is not None
        ],
    }
    answer = run("api", "--method", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input", "-", stdin=json.dumps(body))
    try:
        return str(json.loads(answer).get("html_url") or "")
    except ValueError:
        return ""


__all__ = ["Finding", "Review", "ReviewError", "collect_diff", "markdown", "parse", "post", "prompt_for"]
