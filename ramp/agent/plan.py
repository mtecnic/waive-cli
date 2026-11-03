"""The plan → action handoff: one approval act, shared by every front end.

Plan mode's walls were built early and well; the exit was never designed. What
existed was a keystroke that flipped a flag and silently changed the permission
preset, with the plan itself living as chat text that compaction would eventually
eat. This module is the missing half: the model proposes with `exit_plan`, a
`PlanHandler` (wired at the composition root, exactly like the permission
ConfirmHandler -- invariant 6) asks whoever is in charge, and `land()` performs the
whole flip in one act -- preset, mode, PLAN.md, seeded task list, live plan note.

Both front ends call `land()`. It exists once on purpose: the TUI and the CLI
already answer ten questions twice (docs/CURRENT.md, known debt #9), and a handoff
implemented twice would drift exactly where drifting hurts most.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

PLAN_FILENAME = "PLAN.md"


@dataclass(slots=True)
class PlanRequest:
    """What the model proposed, handed to whoever can approve it.

    Deliberately just the proposal: where approval lands and what that is called are
    the handler's business -- the TUI knows the dial's names, headless knows its
    flags, and the tool should know neither.
    """

    title: str
    body: str


@dataclass(slots=True)
class PlanDecision:
    """The human's (or the flag's) answer."""

    approved: bool
    #: Permission preset execution lands on when approved. None on tweak.
    preset: str | None = None
    #: Free-text context for the transcript ("tweak requested", "--execute approval").
    reason: str = ""


#: Wired at the composition root; the TUI supplies a modal, headless supplies policy.
PlanHandler = Callable[[PlanRequest], Awaitable[PlanDecision]]

#: Top-level checkbox: `- [ ] step` or `* [x] done step`, at most 3 spaces of indent.
_CHECKBOX = re.compile(r"^ {0,3}[-*] \[([ xX])\] +(.+?)\s*$")
#: Top-level numbered step: `1. step` or `1) step`.
_NUMBERED = re.compile(r"^ {0,3}\d{1,3}[.)] +(.+?)\s*$")


def parse_steps(body: str) -> list[tuple[str, bool]]:
    """The plan's steps as ``(text, already_done)`` -- dumb and predictable.

    Checkboxes win outright when any exist; otherwise top-level numbered lines;
    otherwise nothing (the caller seeds a fallback item). Nested sub-bullets are
    deliberately ignored: the task list is the plan's spine, not its whole body,
    and a parser clever enough to guess structure is one nobody can predict while
    writing the plan.
    """
    checkboxes: list[tuple[str, bool]] = []
    numbered: list[tuple[str, bool]] = []
    for line in body.splitlines():
        if match := _CHECKBOX.match(line):
            checkboxes.append((match.group(2), match.group(1).lower() == "x"))
        elif match := _NUMBERED.match(line):
            numbered.append((match.group(1), False))
    return checkboxes or numbered


#: A markdown heading at the very top of a plan: `# MuxTer -- a tmux session browser`.
_HEADING = re.compile(r"^\s{0,3}#{1,3}\s+(.+?)\s*$")


#: What is sent to start the execution turn once a plan is approved. One constant
#: because both front ends must mean the same thing by "approved": headless sent this
#: and the TUI sent nothing at all, so a user who approved into AUTO watched the turn
#: end and the harness go quiet. Reported live on 2026-09-11, and the session sat idle
#: until the user typed "go".
EXECUTION_PROMPT = "The plan has been approved. Carry it out now, keeping the task list updated."


def title_from_body(body: str, *, limit: int = 100) -> str:
    """The plan's own first heading, for when the model did not pass a separate title.

    It is the same fact in two places. Asked for both, a live model wrote a complete
    3,900-character plan opening `# MuxTer -- tmux session browser TUI`, omitted the
    title, and was told `title: Field required` -- twelve times, re-sending the same
    good plan, until the iteration limit ended the session. Requiring a fact the body
    already carries is a wall the model cannot see, so the heading is read instead.
    """
    opening = ""
    for line in body.splitlines():
        if not line.strip():
            continue
        if (match := _HEADING.match(line)) and len(text := match.group(1).strip()) >= 3:
            return text[:limit].rstrip()
        if not opening:
            opening = line.strip().strip("#").strip()
    return opening[:limit].rstrip() if len(opening) >= 3 else "Plan"


def write_plan_file(workdir: Path, title: str, body: str) -> Path:
    """``PLAN.md`` in the workspace, written atomically. Returns the path.

    The title is prepended only when the body does not already open with it. A model
    that headed its own plan -- which is the common case, and now the source of the
    title itself -- produced a PLAN.md whose first and third lines were the same
    heading.
    """
    path = Path(workdir) / PLAN_FILENAME
    body = body.strip()
    title = title.strip()
    heading = f"# {title}"
    already = body.startswith(heading) or title_from_body(body) == title
    content = f"{body}\n" if already else f"{heading}\n\n{body}\n"
    atomic_write_bytes(path, content.encode("utf-8"))
    return path


async def land(
    runtime: Any,
    loop: Any,
    store: Any,
    session_id: str,
    *,
    title: str,
    body: str,
    preset: str,
) -> int:
    """Turn an approved plan into a running state, in one act. Returns tasks seeded.

    Everything the old manual flip forgot happens here, in a fixed order:

    1. The mode flip -- preset first, then ``set_plan_mode(False, loop)``, which
       drops ``read_only`` on the live loop's context and invalidates the frozen
       prompt (one prefill, the designed price of a mode the user asked for).
    2. ``PLAN.md``, unconditionally: the approval click IS the consent, whatever
       ``permission.plan_notes`` says about pre-approval writes.
    3. The task list, seeded from the plan's own checkboxes -- or one fallback item,
       so every approved plan seeds at least one. The seeded list is also the plan
       note's liveness signal: the note rides every request until the list is done.
    4. The durable record: a ``plans`` row with the landed preset, so a resumed
       session can restore the live note and `waive sessions` can show what was agreed.
    """
    from ramp.tool.builtin.todo import TodoState

    runtime.permission.mode = preset
    runtime.pre_plan_preset = None
    runtime.set_plan_mode(False, loop)

    write_plan_file(runtime.workdir, title, body)

    steps = parse_steps(body)
    if not steps:
        steps = [(f"Carry out the plan: {title.strip()}", False)]
    items = [
        (text, TodoState.COMPLETED if done else TodoState.PENDING) for text, done in steps
    ]
    if loop.tool_context.todos is not None:
        loop.tool_context.todos.items = list(items)
    await store.save_todos(session_id, [(text, str(state)) for text, state in items])

    loop.active_plan = f"# {title.strip()}\n\n{body.strip()}"
    await store.add_plan(session_id, title=title.strip(), body=body.strip(),
                         status="approved", landed_preset=preset)
    log.info("plan approved: %r -> %s, %d task(s) seeded", title.strip(), preset, len(items))
    return len(items)
