"""What to ask next.

After a turn finishes, one small model call proposes the next thing the user is likely
to want, given what just happened. It lands in the prompt as ghost text and tab accepts
it, so a good guess costs one keystroke and a bad one costs nothing -- you type over it
without reading it.

The rules here exist because a suggestion has an unusually bad failure mode: it sits in
the input box, which is the most trusted surface in the UI. So it is capped hard, it is
rejected rather than shown when it comes back malformed, and **it never raises into the
UI** -- a suggestion is a nicety, and nothing about it is worth interrupting a session
for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from ramp.util.log import get_logger

log = get_logger(__name__)

Completer = Callable[[list[dict[str, str]]], Awaitable[str]]

# Long enough for a real instruction, short enough to sit in a prompt without wrapping.
MAX_CHARS = 90
TIMEOUT = 20.0

SUGGEST_PROMPT = """\
You are suggesting the single next thing a developer is most likely to ask their coding \
agent, given what just happened in their session.

Reply with that one instruction and nothing else. No preamble, no quotes, no bullet, no \
explanation, no trailing full stop.

Make it:
- specific to the work shown, naming the actual file or command where that helps
- the obvious next step, not an ambitious one -- verify, extend, clean up, commit
- phrased as an instruction to the agent, the way the user would type it
- under 90 characters

If nothing sensible follows, reply with exactly: NONE"""


def _clean(text: str) -> str:
    """Strip the wrappers a model puts round a one-line answer despite being told not to."""
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    for prefix in ("- ", "* ", "> ", "1. "):
        line = line.removeprefix(prefix)
    line = line.strip().strip('"').strip("'").strip()
    return line.removesuffix(".").strip()


PLAN_SUGGEST_PROMPT = """\
You are suggesting the single reply a developer is most likely to send about the plan \
their coding agent just proposed.

Reply with that one sentence and nothing else -- a refinement ("also cover the error \
path"), a scope cut, or an approval-shaped nudge. No preamble, no quotes, under 90 \
characters. If nothing sensible follows, reply with exactly: NONE"""


async def suggest_next(
    complete: Completer,
    *,
    task: str,
    answer: str,
    files_changed: list[str] | None = None,
    plan_mode: bool = False,
) -> str:
    """One suggested next prompt, or "" if there is nothing worth offering.

    Never raises. A provider that is down, slow or chatty produces no suggestion, which
    is exactly what the caller should do with it.
    """
    if not task.strip() and not answer.strip():
        return ""

    changed = ", ".join(files_changed or [])
    context = "\n\n".join(
        part
        for part in (
            f"They asked: {task.strip()}",
            f"The agent replied: {answer.strip()[:1500]}" if answer.strip() else "",
            f"Files changed: {changed}" if changed else "",
        )
        if part
    )

    try:
        raw = await asyncio.wait_for(
            complete(
                [
                    {
                        "role": "system",
                        "content": PLAN_SUGGEST_PROMPT if plan_mode else SUGGEST_PROMPT,
                    },
                    {"role": "user", "content": context},
                ]
            ),
            timeout=TIMEOUT,
        )
    except (TimeoutError, Exception) as exc:
        log.debug("next-prompt suggestion failed: %s", exc)
        return ""

    line = _clean(raw)
    if not line or line.upper().startswith("NONE"):
        return ""
    if len(line) > MAX_CHARS:
        # Truncating would leave a half-sentence in the input box. Dropping it is
        # better: the user loses a hint they never saw, not a broken one they did.
        log.debug("next-prompt suggestion too long (%d chars), dropped", len(line))
        return ""
    return line
