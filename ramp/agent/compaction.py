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
from pathlib import Path

from ramp.session.budget import Budget
from ramp.session.context import TokenUsage, estimate_tokens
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

#: How long compaction waits for a pass-1 summary already in flight. About what one
#: rolling update takes on the mechanical role; past it, starting over is no slower.
BACKGROUND_WAIT = 30.0

SUMMARY_PROMPT = """\
Summarise this portion of a coding session so that work can continue without the \
original messages.

Your reply MUST begin with the marker `**Goal:**` followed by the user's goal. A \
reply that does not begin with it will be discarded.

Preserve, in this order of priority:
1. The user's goal and any explicit constraints or preferences they stated.
2. Files examined or modified, with their paths, and what was changed in each.
3. Any scratch-directory paths, verbatim: notes and results parked there are the only \
copy, and a path you paraphrase cannot be opened.
4. Decisions made and the reasoning behind them.
5. Commands run and what their output showed -- especially failures.
6. What remains unfinished.

Omit conversational filler entirely. Write compact prose or a terse list. Do not \
invent anything that is not in the transcript. Do not address the user.
"""

UPDATE_PROMPT = """\
Below is the summary of a coding session so far, followed by newer messages. Produce \
ONE updated summary that covers both -- fold the new material into the old summary, \
keeping the same priorities (goal, files touched, scratch paths verbatim, decisions, \
command results, what remains). Drop nothing that is still relevant; drop everything that is superseded.

Your reply MUST begin with the marker `**Goal:**`. A reply that does not begin with \
it will be discarded.
"""

#: Restated AFTER the transcript. Five real compactions produced first-person
#: continuation sentences instead of summaries -- the model read hundreds of messages
#: and simply carried on. That is a recency failure, so the instruction is repeated at
#: the position with the most recency.
TRANSCRIPT_TRAILER = "\n\n[End of transcript. Write the summary now, beginning with **Goal:**]"

SUMMARY_RETRY_NUDGE = (
    "\n\n[Your previous reply was not a summary. Reply ONLY with the summary, "
    "beginning with **Goal:**]"
)

#: The structural marker every acceptable summary starts with (within the window,
#: so a "Here is the summary:" preamble does not fail an otherwise good reply).
SUMMARY_MARKER = "**Goal:**"
SUMMARY_MARKER_WINDOW = 100

#: The plausibility floor: a summary of N messages under 4 chars each is not a
#: summary. Capped so very long sessions do not demand essays -- the two good
#: real-world summaries ran 8-10 chars/message; the five bad ones ran 0.2.
SUMMARY_MIN_CHARS_PER_MESSAGE = 4
SUMMARY_FLOOR_CAP = 600


class SummaryRejected(Exception):
    """The summariser's reply failed validation twice; the reason is the message."""


def validate_summary(summary: str, messages_covered: int) -> str | None:
    """Why this is not an acceptable summary, or None when it is.

    The acceptance test used to be `if summary.strip()` -- and five real compactions
    replaced 237-388 messages with a 64-103 character first-person sentence ("Let me
    verify the final state of the code and run the full gate."), one of them nine
    minutes before a user wrote that they wanted to quit. The checks here are the
    smallest pair that rejects all five and passes both genuine summaries with 4x
    margin: the structural marker the prompt demands, and a length floor scaled to
    what the summary claims to cover.
    """
    text = summary.strip()
    if SUMMARY_MARKER not in text[:SUMMARY_MARKER_WINDOW]:
        return f"missing the {SUMMARY_MARKER} marker (got {text[:60]!r})"
    floor = min(SUMMARY_FLOOR_CAP, SUMMARY_MIN_CHARS_PER_MESSAGE * max(1, messages_covered))
    if len(text) < floor:
        return f"{len(text)} chars for {messages_covered} messages (floor {floor})"
    return None


#: (instructions, payload) -> summary text. The instructions vary (full vs update);
#: the payload always ends with TRANSCRIPT_TRAILER by the time it is sent.
Summarizer = Callable[[str, str], Awaitable[str]]


#: Reasons compaction did nothing because there was nothing to do. Distinguished from
#: a failure because the user is told about failures, and a warning that fires when
#: everything is fine teaches them to ignore the ones that matter: measured on a
#: two-step session, "could not compact history" was printed twice, in yellow, for a
#: conversation far too short to need compacting.
BENIGN_OUTCOMES = frozenset({
    "not enough history to be worth compacting",
    "nothing outside the kept tail",
})


@dataclass(slots=True)
class CompactionOutcome:
    performed: bool
    messages_before: int = 0
    messages_after: int = 0
    hidden_ids: list[int] = field(default_factory=list)
    summary: str = ""
    reason: str = ""

    @property
    def benign(self) -> bool:
        """Nothing to compact, as opposed to compaction failing. Only the second is
        worth telling the user about."""
        return not self.performed and self.reason in BENIGN_OUTCOMES


class CompactionEngine:
    """Decides when to compact and produces the summary that replaces old messages."""

    def __init__(
        self,
        summarizer: Summarizer,
        *,
        threshold: float = 0.85,
        keep_recent: int = KEEP_RECENT,
        input_limit: Callable[[], Awaitable[int | None]] | None = None,
    ) -> None:
        self.summarizer = summarizer
        self.threshold = threshold
        self.keep_recent = keep_recent
        #: Tokens of transcript the summariser can take in one request, asked fresh each
        #: time because its window is measured and can change. None: no limit known.
        self.input_limit = input_limit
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

    async def _summarise(
        self, messages: list[Message], covered: int, start: str = ""
    ) -> str:
        """A summary of ``messages``, folded onto ``start`` when there is one, in pieces
        the summariser can take.

        The whole-transcript path sent everything older than the kept tail in one
        request. That was safe while the main window was capped at 65,536; measured,
        main can run a 262,144-token window while the summariser is still a 65,536-token
        box, and one request of main's history would not fit. The rolling update already
        bounds its input -- one summary plus some news -- so a transcript too big for
        the summariser goes through it piece by piece: a summary of the first piece,
        then each later piece folded in. Nothing is cut; it costs more calls only when
        it would otherwise have failed.
        """
        limit = await self.input_limit() if self.input_limit is not None else None
        summary = start
        done = 0
        for piece in _pieces(messages, limit, summary_room=estimate_tokens(start) or SUMMARY_ROOM):
            done += len(piece)
            share = covered if done == len(messages) else max(1, covered * done // max(1, len(messages)))
            if summary:
                summary = await self._checked_summary(
                    UPDATE_PROMPT, render_update(summary, piece), covered=share
                )
            else:
                summary = await self._checked_summary(
                    SUMMARY_PROMPT, render_transcript(piece), covered=share
                )
        return summary

    async def _checked_summary(
        self, instructions: str, payload: str, covered: int
    ) -> str:
        """One validated summariser call, with a single nudged retry.

        At temperature 0 an unmodified retry is deterministic, so the retry input
        must change: the nudge is appended to the payload. Two rejections raise
        `SummaryRejected` -- the caller decides what that costs (a skipped cache
        update, or a compaction that reports itself unperformed).
        """
        summary = await self.summarizer(instructions, payload + TRANSCRIPT_TRAILER)
        reason = validate_summary(summary, covered)
        if reason is None:
            return summary.strip()
        log.warning("summary rejected (%s); retrying with nudge", reason)
        summary = await self.summarizer(
            instructions, payload + TRANSCRIPT_TRAILER + SUMMARY_RETRY_NUDGE
        )
        reason = validate_summary(summary, covered)
        if reason is None:
            return summary.strip()
        raise SummaryRejected(reason)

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
        # A real growth gate, measured against everything already covered OR already
        # failed. The old guard compared equality against the failed set -- defeated
        # by the ~2 messages every iteration appends, so a failing summariser was
        # retried per-iteration, which is the 273-attempt storm the comment above
        # exists to prevent. Failure now blocks retries until genuinely new material
        # accumulates, exactly like success does.
        known = self._prefix_covers | self._prefix_failed
        if known and len(ids - known) < PREFIX_GROWTH:
            return

        self._background = asyncio.create_task(
            self._summarise_prefix(candidates), name="compaction-prefix"
        )

    async def _summarise_prefix(self, messages: list[Message]) -> None:
        """Summarise the prefix -- incrementally when a validated cache exists.

        The whole-prefix version re-read everything every `PREFIX_GROWTH` messages:
        ten full completions in eleven minutes on a live session, nine of them
        immediately superseded, cost growing with session length. The rolling update
        summarises only the delta against the cached summary -- bounded input (one
        summary + ~12 messages), bounded output, one completion per fire, forever.
        A rejected or failed update keeps the previous validated cache: the old
        summary is still good, and the failure gate blocks retries until growth.
        """
        ids = {m.id for m in messages if m.id is not None}
        try:
            if self._prefix_summary:
                delta = [
                    m for m in messages if m.id is None or m.id not in self._prefix_covers
                ]
                summary = await self._summarise(delta, len(ids), start=self._prefix_summary)
            else:
                summary = await self._summarise(messages, len(messages))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._prefix_failed = ids
            log.warning(
                "background prefix summarisation failed over %d messages: %s",
                len(messages), exc,
            )
            return

        self._prefix_failed = set()
        self._prefix_summary = summary
        self._prefix_covers = ids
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

        # A pass 1 still running is a summary of most of `older`, partly paid for.
        # Ignored, it lands after this one and is thrown away, and this pass summarises
        # everything itself; waited for, it leaves only the tail it did not cover.
        # `asyncio.wait` neither cancels it on timeout nor turns its cancellation into
        # this coroutine's (invariant 13).
        if self._background is not None and not self._background.done():
            await asyncio.wait({self._background}, timeout=BACKGROUND_WAIT)

        # Reuse the cached prefix summary when pass 1 got there first: one UPDATE
        # call folds the uncovered tail into it (zero calls when there is no tail --
        # the cache was validated when it was made). The old path merged an
        # UNVALIDATED cache with a "Continuing:" seam; five real compactions shipped
        # a first-person sentence through that seam as the entire session history.
        covered = [m for m in older if m.id is not None and m.id in self._prefix_covers]
        uncovered = [m for m in older if m.id is None or m.id not in self._prefix_covers]

        try:
            if self._prefix_summary and covered:
                if uncovered:
                    summary = await self._summarise(
                        uncovered, len(older), start=self._prefix_summary
                    )
                else:
                    summary = self._prefix_summary
            else:
                summary = await self._summarise(older, len(older))
        except SummaryRejected as first_reason:
            # The cache (or the wholesale attempt) produced garbage. Drop the cache
            # and try once from the raw messages; if that is garbage too, report an
            # honest non-performance -- the loop records it, and trim_to_fit relieves
            # the pressure losslessly-labelled instead of a poisoned summary.
            self._prefix_summary = ""
            self._prefix_covers = set()
            try:
                summary = await self._summarise(older, len(older))
            except SummaryRejected as second_reason:
                log.error("compaction summary rejected twice: %s", second_reason)
                return CompactionOutcome(
                    performed=False,
                    reason=f"summary rejected: {first_reason}; retry: {second_reason}",
                )
            except Exception as exc:
                log.error("compaction summarisation failed: %s", exc)
                return CompactionOutcome(
                    performed=False, reason=f"could not summarise the conversation: {exc}"
                )
        except Exception as exc:
            log.error("compaction summarisation failed: %s", exc)
            return CompactionOutcome(
                performed=False, reason=f"could not summarise the conversation: {exc}"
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


#: Room set aside in each piece for the running summary it is folded onto, before the
#: first summary exists to measure.
SUMMARY_ROOM = 4_000


def _pieces(
    messages: list[Message], limit: int | None, *, summary_room: int
) -> list[list[Message]]:
    """``messages`` split, in order, into runs whose rendered transcript fits ``limit``
    tokens alongside a summary of ``summary_room``. One run when there is no limit or
    it all fits; a single message bigger than the room is a run of its own -- passing
    it on beats dropping it, and a summariser that refuses it says so."""
    if not limit or not messages:
        return [messages]
    room = max(1, limit - summary_room)
    pieces: list[list[Message]] = [[]]
    used = 0
    for message in messages:
        cost = estimate_tokens(render_transcript([message]))
        if pieces[-1] and used + cost > room:
            pieces.append([])
            used = 0
        pieces[-1].append(message)
        used += cost
    return pieces


def render_update(summary: str, delta: list[Message]) -> str:
    """The payload for a rolling summary update: the old summary, then the news."""
    return (
        "Summary of the session so far:\n\n"
        f"{summary}\n\n"
        "Newer messages to fold in:\n\n"
        f"{render_transcript(delta)}"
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


#: Said where the cost of a summary lands, after it. Not before: told a limit was near,
#: the model stopped working and tidied up, so nothing ever says one is coming.
SCRATCH_REMINDER = (
    "[Waive, not the user] File contents read before this point were dropped by the "
    "summary, and re-reading costs a step each time. Your scratch directory, {scratch}, "
    "survives every summary: keep working notes there -- what each file holds and where, "
    "decisions, what is left -- and read them back instead of re-reading the files."
)


def summary_message(summary: str, scratch: Path | None = None) -> Message:
    """The message that replaces the compacted history.

    Framed as a user-role note rather than a system message: a second system message
    mid-conversation confuses some local models, and it would break the frozen-prompt
    invariant that the real system message is the only one.

    With ``scratch``, it also says where notes survive. A long turn in a real session
    re-read files 103 times, and 98 of those followed a summary that had dropped the
    earlier read -- 19 summaries in 80 minutes -- while nothing in its scratch
    directory was a note. The system prompt says to keep notes there; a sentence that
    arrives at the moment the loss happens is the one that is read when it matters.
    """
    reminder = f"\n\n{SCRATCH_REMINDER.format(scratch=scratch)}" if scratch is not None else ""
    return Message(
        role=Role.USER,
        # role='user' on the wire, but flagged so nothing downstream mistakes it for
        # something the user typed.
        synthetic=True,
        content=(
            "[Earlier in this session, summarised to save context:]\n\n"
            f"{summary}{reminder}\n\n"
            "[End of summary. Continue from here.]"
        ),
    )


def build_summarizer(complete: Callable[[list[dict[str, str]]], Awaitable[str]]) -> Summarizer:
    """Adapt a chat-completion callable into a summariser.

    The engine picks the instructions per call (full summary vs rolling update), so
    the adapter takes both halves instead of baking one prompt in.
    """

    async def summarize(instructions: str, payload: str) -> str:
        return await complete(
            [
                {"role": "system", "content": instructions},
                {"role": "user", "content": payload},
            ]
        )

    return summarize
