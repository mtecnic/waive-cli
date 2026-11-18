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

**The iteration budget used to be here too, and telling the model about it was a
mistake.** Warned that it had ten rounds left, the model stopped working and started
winding down -- "I'm at my call budget, so I'm going to make the repo clean and verified
before stopping" -- and spent its last ten iterations on ceremony. Budget is a fact about
the harness. The harness keeps it.

Appended *after* image attachment, deliberately: `images` treats the last user message as
the start of the current turn, so a note added first would push the turn window past this
turn's own screenshots and drop them.
"""

from __future__ import annotations

from typing import Any

from ramp.session.message import Message, Role

# Marked as ramp's own words. Without this the model reads it as the user speaking, and
# a "you have 8 rounds left" note becomes something it apologises to the user about.
PREFIX = "[Waive, not the user]"


# How many single-call rounds in a row before it is worth mentioning. Low enough to
# catch a run of greps, high enough that ordinary back-and-forth never trips it.
SOLO_LIMIT = 5

# Read/search/list calls since the last delegation or landed edit before the survey
# advisory appears. Well under the 40-call mark that defined "read-heavy" in the
# archived sessions, high enough that a normal read-then-edit cycle (which resets the
# counter) never sees it.
SURVEY_LIMIT = 12


def render(
    todos: Any = None,
    *,
    solo_rounds: int = 0,
    undelegated_reads: int = 0,
    plan: str | None = None,
) -> str:
    """The note for this request, or "" when there is nothing worth saying.

    Empty is the common case and matters: a note on every request would change the tail
    of every prompt, and an empty string means no message is appended at all.
    """
    blocks: list[str] = []

    if plan:
        # The approved plan rides every request while its task list is unfinished --
        # the mechanism that replaces the DEVLOG *convention* a long game build
        # survived on. Appended at send time and never stored, so compaction cannot
        # eat it and it costs its tokens exactly once per request, measured.
        blocks.append(
            "The approved plan you are executing:\n"
            f"{plan}\n"
            "It stays here until its task list is complete."
        )

    items = getattr(todos, "items", None)
    if items:
        done = sum(1 for _, state in items if str(state) == "completed")
        blocks.append(
            f"Your task list ({done}/{len(items)} done):\n"
            f"{todos.render()}\n"
            "Mark items with `todo` as you finish them -- this is what the user watches."
        )

    if solo_rounds >= SOLO_LIMIT:
        blocks.append(
            f"Your last {solo_rounds} rounds each made a single tool call. Independent "
            "reads, searches and shell checks can go in one round -- up to 4 run at "
            "once, and each round costs a full model call. Batch the ones that do not "
            "depend on each other."
        )

    if undelegated_reads >= SURVEY_LIMIT:
        # Recomputed per request while the counter stays high, never stored --
        # advice, not a veto (invariant 16). The counter resets when a delegation
        # runs or an edit lands, so this only describes a genuine survey.
        blocks.append(
            f"You have made {undelegated_reads} read and search calls this turn "
            "without delegating. Survey work belongs in `delegate`: send the open "
            "questions out as subagents and keep your own context for the answers "
            "and the files you are actually editing."
        )

    return "\n\n".join(blocks)


def mode_change_message(old: str, new: str) -> Message:
    """The user flipped the mode mid-turn; the prompt is stale until next turn.

    Stored, like the doom reminders, because it explains a transcript that otherwise
    shows a model getting refusals (or new powers) with no visible cause: the system
    prompt is built once per turn, while the offered tools follow the live context
    immediately.
    """
    return Message(
        role=Role.USER,
        content=(
            f"{PREFIX} The user switched mode mid-turn: {old} -> {new}. Your system "
            "prompt still describes the old mode; the tools offered from now on "
            "follow the new one. Adjust without asking."
        ),
        # Visible, as the docstring always said: it was stored `hidden`, so the model it
        # was written for never saw it. Synthetic, so nothing mistakes it for the user.
        synthetic=True,
    )


def interrupted_message(calls: list[str]) -> Message:
    """Tool calls a crash cut off, told to the model on resume.

    Recovery settled them and showed the user a banner, and the model -- the one that
    issued them -- was told nothing: its call vanished from the history, so it carried
    on as if a half-finished write or command had either never started or finished.
    """
    listed = "\n".join(f"- {c}" for c in calls)
    return Message(
        role=Role.USER,
        content=(
            f"{PREFIX} Waive stopped while these tool calls were running. Each may have "
            "finished, partly run or not run at all, and none will be repeated "
            f"automatically:\n{listed}\nCheck their effects (read the files, `git "
            "status`, the process list) before relying on them or running them again."
        ),
        hidden=True,
    )


def cut_off_message(limit: int) -> Message:
    """The model's reply hit the response limit before it did anything.

    The turn used to end right there. A thinking model asked for something large spends
    its whole reply planning, is cut off before its first tool call, and the user is
    left with a warning and nothing written -- while the model was never told why it
    stopped. A cut-off *tool call* already comes back as an error ("write the file in
    parts"); this is the same lesson for a reply that never reached a tool call.

    Sent to the model, unlike the ceiling notice: the whole point is that it reads it.
    """
    return Message(
        role=Role.USER,
        synthetic=True,
        content=(
            f"{PREFIX} Your last reply was cut off at the {limit:,}-token response "
            "limit (reasoning included) before you did anything. Don't plan the whole "
            "task in one reply: think briefly, then act. Make one tool call at a time, "
            "and write a large file in parts."
        ),
    )


def doom_message(text: str) -> Message:
    """A loop-hygiene reminder, stored so the transcript explains itself.

    The per-turn note below is deliberately *not* stored: it is a fresh snapshot of the
    task list and the round history every time, so it can be recomputed from the store
    whenever it is needed, and writing it each round would pile N copies of the same
    todo list into the history it is meant to summarise.

    A reminder is the opposite. It fires once, from in-memory chain state that no longer
    exists afterwards, so nothing can reconstruct it -- and without it the transcript
    shows a model abruptly changing approach for no visible reason.
    """
    return Message(
        role=Role.USER,
        # role='user' on the wire, flagged so nothing downstream mistakes it for
        # something the user typed. Same treatment as the compaction summary.
        synthetic=True,
        content=f"{PREFIX}\n{text}",
    )


def ceiling_notice(iterations: int) -> Message:
    """The stored record that a turn was cut off at its iteration ceiling.

    It was recorded nowhere. The loop composed an explanation, published it as the
    turn's text and moved on; the `turn` telemetry span carried
    `outcome="iteration_limit"` to whatever sink was configured, and on a machine with
    none that was the end of it. So "how often does the ceiling stop a turn that was
    still working?" could not be answered from 618 recorded turns -- it had to be
    fingerprinted from message shape, nineteen candidates, too few to conclude
    anything. A limit nobody can audit is a limit nobody can tune.

    **Hidden from the model**, which is the whole reason this is safe to add. The
    docstring at the top of this module records what happened when the budget WAS shown:
    warned it had ten rounds left, the model stopped working and spent them tidying up.
    That decision stands. This row exists for the transcript and for whoever asks the
    store how often the ceiling fires -- `hidden` keeps it out of `to_openai`, so the
    model's view is exactly what it was.
    """
    return Message(
        role=Role.USER,
        synthetic=True,
        hidden=True,
        content=(
            f"{PREFIX}\nThe previous turn was stopped after {iterations} iterations "
            "because it reached its ceiling, not because the work was done."
        ),
    )


def message(text: str) -> dict[str, Any]:
    """Wrap a note as the message to append."""
    return {"role": "user", "content": f"{PREFIX}\n{text}"}


def append(messages: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Add a note to a rendered message list, if there is one -- inside the last tool
    result when there is one, as a message of its own only when there is not.

    It was always a message of its own, and that message has the user's role. Ending a
    request on a user turn invites a reply to it, and mid-task a reply is a turn that
    ends: the model wrote "Adding the auto-start." and stopped, three times in one
    session. Replayed on the exact request that stopped, 8 samples each against the
    model it ran on: the note as a trailing user message kept working 4/8, no note 7/8,
    the note inside the last tool result 8/8. The prefix still says who is speaking.
    A tool result that is not plain text (an image) is left alone.
    """
    if not text:
        return messages
    last = messages[-1] if messages else None
    if last is not None and last.get("role") == "tool" and isinstance(last.get("content"), str):
        folded = {**last, "content": f"{last['content']}\n\n{PREFIX}\n{text}"}
        return [*messages[:-1], folded]
    return [*messages, message(text)]
