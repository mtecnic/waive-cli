"""Per-turn notes -- the one part of a request that is allowed to change every time.

ramp had nowhere to put a fact that is true *now*. The system prompt is frozen after the
first build for prompt-cache stability, so nothing per-turn may live there. History is
persisted and archived, so nothing ephemeral may live there either. This is the third
place: a short message appended after the conversation at send time, sent once, never
written to the store.

It exists because two failures had the same shape -- the model could not see something
it needed to see.

**The task list.** A ten-hour session set a seven-item list at 06:04 and did not touch it
again until 15:33. The prompt already says "mark each item completed the moment it is
done"; the problem is that after the one `todo` call, the list is *gone* from the model's
view. The tool result scrolls away, compaction collapses it, and nothing puts it back.
Being told once, thousands of tokens ago, to update a list you can no longer see is not
an instruction anyone can follow.

**The iteration budget.** Three turns in that session hit the 50-round ceiling with no
warning, because nothing ever told the model a ceiling existed. A model that knows it has
eight rounds left finishes; a model that does not spends them re-navigating a browser.

Appended *after* image attachment, deliberately: `images` treats the last user message as
the start of the current turn, so a note added first would push the turn window past this
turn's own screenshots and drop them.
"""

from __future__ import annotations

from typing import Any

# Marked as ramp's own words. Without this the model reads it as the user speaking, and
# a "you have 8 rounds left" note becomes something it apologises to the user about.
PREFIX = "[ramp, not the user]"


# How many single-call rounds in a row before it is worth mentioning. Low enough to
# catch a run of greps, high enough that ordinary back-and-forth never trips it.
SOLO_LIMIT = 5


def render(
    todos: Any = None,
    *,
    iterations: int = 0,
    budget: int = 0,
    warn_within: int = 10,
    solo_rounds: int = 0,
) -> str:
    """The note for this request, or "" when there is nothing worth saying.

    Empty is the common case and matters: a note on every request would change the tail
    of every prompt, and an empty string means no message is appended at all.
    """
    blocks: list[str] = []

    items = getattr(todos, "items", None)
    if items:
        done = sum(1 for _, state in items if str(state) == "completed")
        blocks.append(
            f"Your task list ({done}/{len(items)} done):\n"
            f"{todos.render()}\n"
            "Mark items with `todo` as you finish them -- this is what the user watches."
        )

    if budget and iterations >= budget - warn_within:
        left = max(0, budget - iterations)
        blocks.append(
            f"You have used {iterations} of {budget} tool-call iterations on this turn; "
            f"{left} left. Finish what you can and give the user a real answer. If the "
            "work genuinely needs more, say so when asked rather than stopping "
            "mid-edit."
        )

    if solo_rounds >= SOLO_LIMIT:
        blocks.append(
            f"Your last {solo_rounds} rounds each made a single tool call. Independent "
            "reads, searches and shell checks can go in one round -- up to 4 run at "
            "once, and each round costs a full model call. Batch the ones that do not "
            "depend on each other."
        )

    return "\n\n".join(blocks)


def message(text: str) -> dict[str, Any]:
    """Wrap a note as the message to append."""
    return {"role": "user", "content": f"{PREFIX}\n{text}"}


def append(messages: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Append a note to a rendered message list, if there is one."""
    return [*messages, message(text)] if text else messages
