"""Two-pass conversation compaction (ARCH.md §3).

When the context window fills, old messages must go. Dropping them loses the thread;
summarising them keeps it. Two passes because summarising synchronously at the moment
of overflow adds a multi-second stall to a turn the user is waiting on:

- **Pass 1** runs in the background during normal turns, summarising the conversation
  prefix once it is clearly settled.
- **Pass 2** runs at the threshold, summarising the recent tail and merging it with the
  cached prefix summary.

The previous implementation shipped this with ``summarizer=None`` wired at the
composition root, so ``compact()`` always took the trim branch and the summary was
always the empty string. Pass 1 had zero call sites. Here the summariser is required,
and ``compact`` refuses to silently degrade -- it either summarises or reports that it
could not.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from ramp.session.budget import Budget
from ramp.session.context import TokenUsage
from ramp.session.message import Message, Role
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class CompactionCall:
    """The envelope of the one request compaction makes.

    Recorded because a summariser that silently returned nothing did exactly that for a
    whole session, and nothing afterwards could say which model had been asked, with how
    much room, or whether it had been allowed to think -- the three facts that turned out
    to matter.
    """

    model: str = ""
    max_tokens: int | None = None
    thinking: bool | None = None


class CompactionTrigger(StrEnum):
    """Why automatic policy is asking for compaction."""

    #: The window is filling. A gentle trim buys room.
    PRESSURE = "pressure"
    #: The request does not fit as it stands. Trim harder.
    OVERFLOW = "overflow"

# Never compact away the most recent exchanges: the model needs immediate context.
KEEP_RECENT = 8
#: Floor on the tail an aggressive compaction may leave. Below this the model loses the
#: exchange it is answering and replies to a question nobody asked.
MIN_KEEP_RECENT = 4

#: New messages that must accumulate before the settled prefix is summarised again.
#:
#: The guard used to be "have these ids already been covered", which can never be true:
#: the candidate set is everything but the recent tail, and every iteration appends to it.
#: So a full-prefix completion was started on *every* iteration of *every* turn -- on the
#: mechanical model, competing for the same GPU as the turn the user is waiting on -- and
#: `run_turn`'s `finally` then cancelled most of them unfinished. Hundreds of discarded
#: completions in a long session.
PREFIX_GROWTH = 12

#: Pressure below which pre-summarising is pure waste: compaction is not close, and by the
#: time it is the summary will have been superseded several times over.
PREFIX_PRESSURE = 0.5
# Below this there is nothing worth summarising.
MIN_MESSAGES_TO_COMPACT = 12

SUMMARY_PROMPT = """\
Summarise this portion of a coding session so that work can continue without the \
original messages.

Preserve, in this order of priority:
1. The user's goal and any explicit constraints or preferences they stated.
2. Files examined or modified, with their paths, and what was changed in each.
3. Decisions made and the reasoning behind them.
4. Commands run and what their output showed -- especially failures.
5. What remains unfinished.

Omit conversational filler entirely. Write compact prose or a terse list. Do not \
invent anything that is not in the transcript. Do not address the user.
"""


Summarizer = Callable[[str], Awaitable[str]]


@dataclass(slots=True)
class CompactionOutcome:
    performed: bool
    messages_before: int = 0
    messages_after: int = 0
    hidden_ids: list[int] = field(default_factory=list)
    summary: str = ""
    reason: str = ""


class CompactionEngine:
    """Decides when to compact and produces the summary that replaces old messages."""

    def __init__(
        self,
        summarizer: Summarizer,
        *,
        threshold: float = 0.85,
        keep_recent: int = KEEP_RECENT,
    ) -> None:
        self.summarizer = summarizer
        self.threshold = threshold
        self.keep_recent = keep_recent
        #: Envelope of the most recent summarising request, for the durability record.
        self.last_call: CompactionCall | None = None
        self._prefix_summary: str = ""
        self._prefix_covers: set[int] = set()
        #: Message ids of the last prefix that failed. Without this, a failure leaves
        #: `_prefix_covers` untouched, so the very next turn re-queues byte-identical
        #: work and fails identically -- 273 attempts in 52 minutes, one every six
        #: seconds, against a real endpoint. A context overflow in particular can never
        #: succeed on retry: the input is the thing that does not fit.
        self._prefix_failed: set[int] = set()
        self._background: asyncio.Task[None] | None = None

    # --- pass 1: background prefix summarisation -----------------------------------

    def schedule_prefix_summary(
        self, messages: list[Message], usage: TokenUsage | Budget | None = None
    ) -> None:
        """Kick off background summarisation of the settled prefix, if worthwhile.

        Fire-and-forget by design: if it does not finish before compaction is needed,
        pass 2 simply summarises more itself. "Worthwhile" is the load-bearing word --
        see `PREFIX_GROWTH`.
        """
        if self._background is not None and not self._background.done():
            return
        if usage is not None and not usage.over(PREFIX_PRESSURE):
            return

        candidates = self._prefix_candidates(messages)
        if len(candidates) < MIN_MESSAGES_TO_COMPACT:
            return
        ids = {m.id for m in candidates if m.id is not None}
        if ids and ids <= self._prefix_covers:
            return
        if ids and ids == self._prefix_failed:
            return
        # Enough new material to be worth re-reading the whole prefix for.
        if self._prefix_covers and len(ids - self._prefix_covers) < PREFIX_GROWTH:
            return

        self._background = asyncio.create_task(
            self._summarise_prefix(candidates), name="compaction-prefix"
        )

    async def _summarise_prefix(self, messages: list[Message]) -> None:
        try:
            summary = await self.summarizer(render_transcript(messages))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._prefix_failed = {m.id for m in messages if m.id is not None}
            log.warning(
                "background prefix summarisation failed over %d messages: %s",
                len(messages), exc,
            )
            return

        self._prefix_failed = set()
        if summary.strip():
            self._prefix_summary = summary.strip()
            self._prefix_covers = {m.id for m in messages if m.id is not None}
            log.info("cached prefix summary covering %d messages", len(self._prefix_covers))

    def _prefix_candidates(self, messages: list[Message]) -> list[Message]:
        visible = [m for m in messages if not m.hidden]
        return visible[: max(0, len(visible) - self.keep_recent)]

    async def cancel_background(self) -> None:
        if self._background is not None and not self._background.done():
            self._background.cancel()
            await asyncio.gather(self._background, return_exceptions=True)

    # --- decision ------------------------------------------------------------------

    @staticmethod
    def trigger_for(usage: TokenUsage | Budget, threshold: float) -> CompactionTrigger:
        """Why compaction is being asked to run.

        The distinction is worth drawing because the responses differ. Pressure means
        the window is filling and a gentle trim buys room. Overflow means the request
        does not fit *now* -- the same gentle trim has already been shown insufficient,
        and repeating it produces the failure again.
        """
        if isinstance(usage, Budget) and not usage.fits():
            return CompactionTrigger.OVERFLOW
        return CompactionTrigger.PRESSURE

    def should_compact(self, usage: TokenUsage | Budget, messages: list[Message]) -> bool:
        """``Budget`` and ``TokenUsage`` both answer `over`; the loop now passes the
        former, which counts the tool schemas the latter never did."""
        if len([m for m in messages if not m.hidden]) < MIN_MESSAGES_TO_COMPACT:
            return False
        return usage.over(self.threshold)

    # --- pass 2: compact ------------------------------------------------------------

    async def compact(
        self,
        messages: list[Message],
        trigger: CompactionTrigger = CompactionTrigger.PRESSURE,
    ) -> CompactionOutcome:
        """Summarise everything but the recent tail, returning what to hide.

        The caller persists the summary and hides the covered messages; this function
        does not touch storage, which keeps it testable without a database.
        """
        visible = [m for m in messages if not m.hidden]
        if len(visible) < MIN_MESSAGES_TO_COMPACT:
            return CompactionOutcome(
                performed=False, reason="not enough history to be worth compacting"
            )

        # Confirmed overflow keeps less. The ordinary tail is sized for continuity, and
        # continuity is worth nothing in a request that cannot be sent -- when the
        # gentle trim has already failed to free enough, repeating it just reproduces
        # the failure.
        keep = self.keep_recent
        if trigger is CompactionTrigger.OVERFLOW:
            keep = max(MIN_KEEP_RECENT, self.keep_recent // 2)

        older = visible[: len(visible) - keep]
        if not older:
            return CompactionOutcome(performed=False, reason="nothing outside the kept tail")

        # Reuse the cached prefix summary when pass 1 got there first.
        covered = [m for m in older if m.id is not None and m.id in self._prefix_covers]
        uncovered = [m for m in older if m.id is None or m.id not in self._prefix_covers]

        try:
            if self._prefix_summary and covered:
                tail_summary = (
                    await self.summarizer(render_transcript(uncovered)) if uncovered else ""
                )
                summary = merge_summaries(self._prefix_summary, tail_summary)
            else:
                summary = await self.summarizer(render_transcript(older))
        except Exception as exc:
            log.error("compaction summarisation failed: %s", exc)
            return CompactionOutcome(
                performed=False, reason=f"could not summarise the conversation: {exc}"
            )

        if not summary.strip():
            return CompactionOutcome(
                performed=False, reason="the summariser returned nothing"
            )

        # The new summary supersedes the cached prefix.
        self._prefix_summary = ""
        self._prefix_covers = set()

        return CompactionOutcome(
            performed=True,
            messages_before=len(visible),
            messages_after=keep + 1,
            hidden_ids=[m.id for m in older if m.id is not None],
            summary=summary.strip(),
        )


def render_transcript(messages: list[Message]) -> str:
    """Flatten messages into text for the summariser."""
    lines: list[str] = []
    for message in messages:
        if message.role is Role.SYSTEM:
            continue
        prefix = message.role.value

        if message.tool_calls:
            calls = ", ".join(f"{c.name}({c.arguments[:200]})" for c in message.tool_calls)
            lines.append(f"{prefix} [called {calls}]")
        if message.content.strip():
            body = message.content
            # Tool output is the bulk of a transcript and the least useful verbatim.
            if message.role is Role.TOOL and len(body) > 1000:
                body = body[:1000] + f"\n[... {len(body) - 1000} more characters ...]"
            lines.append(f"{prefix}: {body}")

    return "\n\n".join(lines)


def merge_summaries(prefix: str, tail: str) -> str:
    if not tail.strip():
        return prefix
    return f"{prefix}\n\nContinuing:\n{tail}"


def summary_message(summary: str) -> Message:
    """The message that replaces the compacted history.

    Framed as a user-role note rather than a system message: a second system message
    mid-conversation confuses some local models, and it would break the frozen-prompt
    invariant that the real system message is the only one.
    """
    return Message(
        role=Role.USER,
        # role='user' on the wire, but flagged so nothing downstream mistakes it for
        # something the user typed.
        synthetic=True,
        content=(
            "[Earlier in this session, summarised to save context:]\n\n"
            f"{summary}\n\n"
            "[End of summary. Continue from here.]"
        ),
    )


def build_summarizer(complete: Callable[[list[dict[str, str]]], Awaitable[str]]) -> Summarizer:
    """Adapt a chat-completion callable into a summariser."""

    async def summarize(transcript: str) -> str:
        return await complete(
            [
                {"role": "system", "content": SUMMARY_PROMPT},
                {"role": "user", "content": transcript},
            ]
        )

    return summarize
