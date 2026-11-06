"""What a request will actually cost, in one place.

Every send site used to answer "does this fit?" for itself, and most of them did not ask
at all. That produced a live session logging 273 identical context overflows in 52
minutes -- 61,537 prompt tokens plus 4,000 requested output against a 65,536 window, one
token over, forever, because the summariser was never budgeted against its own model.

The deeper problem was an accounting one. `count_context` measured the system prompt and
the messages. A request also carries:

* **the tool schemas** -- ~3,400 tokens, measured per session against the live tool
  set, on every single request. That is 5.2% of a 65,536 window, invisible to a
  threshold computed without them.
* **the per-turn note**, appended after measurement at the send site.
* **image parts**, which become `image_url` content only at the moment of sending.
* **the response**, which has to fit in the same window as the prompt.

So this module counts all of it and subtracts what the answer needs, and every site that
builds a `ChatRequest` goes through it. A `Budget` is deliberately a plain value: build
it, ask it, and if the answer is no, the caller decides between compacting, trimming and
refusing. It never sends anything itself.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ramp.session.context import (
    TokenCounter,
    TokenUsage,
    estimate_tokens,
    message_text,
)
from ramp.session.message import Message, Role
from ramp.util.log import get_logger

log = get_logger(__name__)

#: Room for the chat template's own scaffolding -- role markers, tool-call wrappers, the
#: generation prompt. Small, fixed, and the difference between "fits" and a 400 when a
#: request lands exactly on the boundary. The failure this module exists to prevent
#: overshot by exactly one token, so rounding down is not good enough.
TEMPLATE_OVERHEAD = 512

#: The least useful response worth leaving room for. Below this the model cannot finish a
#: thought, let alone a tool call with arguments, so a request that leaves less than this
#: is not worth sending -- compact instead.
MIN_RESPONSE = 2048

#: Floor, share and cap for a derived response ceiling.
#:
#: Measured over 5,949 recorded tool calls: the largest `write_file` payload was 38,762
#: characters of arguments, about 12,113 tokens, and the largest stored reasoning was
#: 86,066 characters, about 26,896. Those two come out of the *same* completion budget, so
#: a substantial file written with reasoning on can legitimately want tens of thousands of
#: tokens in one response.
#:
#: A fixed number cannot serve both a 65,536-token box and a 262,144-token one, so this is
#: a share of the window. The asymmetry is deliberate: a ceiling set too high costs some
#: conversation capacity, while one set too low truncates a tool call mid-JSON -- which
#: this repo has already had once, and which the model cannot recover from because the
#: malformed arguments are replayed on every later request.
RESPONSE_FLOOR = 16384
RESPONSE_SHARE = 4
RESPONSE_CAP = 65536


def response_ceiling(window: int, max_output: int | None = None) -> int:
    """How many tokens one response may use, derived from the window.

    A quarter of it, never above `RESPONSE_CAP` nor the model's own output limit, so
    three quarters of any window is always left for the conversation.

    `RESPONSE_FLOOR` used to be a floor here, and on a small window that inverted the
    promise above: an 8,192-token window reserved 16,384 for the answer, capacity came
    out at zero, and every request was trimmed to its last four messages -- the user's
    task was gone two tool rounds in. Every server that does not report its window
    (Ollama, LM Studio, OpenAI) got exactly that, through the 8,192 fallback. The window
    now wins; `MIN_RESPONSE` is the only floor, and a window whose quarter falls below
    `RESPONSE_FLOOR` is announced instead (`small_window`), because the measured reason
    for the floor -- a large `write_file` cut off mid-JSON -- is still true there.
    """
    if window <= 0:
        ceiling = RESPONSE_FLOOR
    else:
        ceiling = min(max(MIN_RESPONSE, window // RESPONSE_SHARE), RESPONSE_CAP)
    if max_output:
        ceiling = min(ceiling, max_output)
    return ceiling


#: The most one request asks for, however much is free. A 1M-token hosted window with an
#: empty conversation would otherwise ask for nearly all of it.
RESPONSE_ROOM_CAP = 131_072


def response_room(
    budget: Budget, max_output: int | None = None, configured: int = 0
) -> int:
    """How many tokens to ask for: the room this request actually leaves, never less
    than the reserve.

    The reserve (`response_ceiling`) is what compaction keeps free, so it is the floor
    every request can count on. It used to be the ceiling as well: a reply on a
    65,536-token window got 16,384 tokens, reasoning included, with three quarters of
    the window empty -- and a thinking model asked for something large spent all of it
    planning and was cut off before it wrote a line. What is free is free; asking for
    it costs nothing on a server that allocates as it generates.

    The margin covers a count that came out low: 2% of the window plus the template
    overhead when the count is the server's own, 5% when it is an estimate. A server
    that still refuses is handled by the overflow recovery like any other refusal.
    ``configured`` is `model.max_response_tokens`, the user's hard ceiling, and wins.
    """
    if configured > 0:
        return configured
    share = 50 if budget.measured else 20
    margin = budget.window // share + TEMPLATE_OVERHEAD
    room = budget.window - budget.used - margin
    room = min(room, RESPONSE_ROOM_CAP)
    floor = budget.reserve
    if max_output:
        room = min(room, max_output)
        floor = min(floor, max_output)
    return max(room, floor)


def small_window(window: int) -> bool:
    """Whether a derived ceiling here is below what a large tool call has needed."""
    return 0 < window // RESPONSE_SHARE < RESPONSE_FLOOR


@dataclass(slots=True)
class Budget:
    """The token cost of one request, itemised, against the window it must fit in.

    ``measured`` reports whether the counts came from the endpoint's ``/tokenize`` or
    from an estimate, so the UI can show a `~` rather than implying a precision it does
    not have.
    """

    window: int
    reserve: int = MIN_RESPONSE
    overhead: int = TEMPLATE_OVERHEAD
    measured: bool = False
    #: Itemised so a diagnosis says *what* filled the window, not just that it is full.
    parts: dict[str, int] = field(default_factory=dict)

    @property
    def used(self) -> int:
        return sum(self.parts.values()) + self.overhead

    @property
    def capacity(self) -> int:
        """Tokens available to the prompt once the response is set aside."""
        return max(0, self.window - self.reserve)

    @property
    def remaining(self) -> int:
        return self.capacity - self.used

    @property
    def fraction(self) -> float:
        return self.used / self.capacity if self.capacity > 0 else 1.0

    def fits(self) -> bool:
        return self.remaining >= 0

    def over(self, threshold: float) -> bool:
        return self.fraction >= threshold

    def usage(self) -> TokenUsage:
        """The shape the status bar and headless renderer already consume."""
        return TokenUsage(used=self.used, window=self.window, measured=self.measured)

    def assume_over(self, shortfall: int) -> Budget:
        """A copy that is over by ``shortfall`` tokens, whatever the count said.

        For the request the server refused: the local count said it fit and the
        server said it did not, so the count is wrong by an unknown amount -- an
        estimate in place of a measurement, a `/tokenize` that disagrees with the
        chat template, a `context_window_cap` set above the truth. The refusal is the
        measurement that counts, and `trim_to_fit` needs a budget that reflects it.
        """
        window = max(self.reserve, self.used + self.reserve - max(1, shortfall))
        return replace(self, window=window)

    def describe(self) -> str:
        items = ", ".join(f"{k} {v:,}" for k, v in sorted(self.parts.items()) if v)
        marker = "" if self.measured else "~"
        return (
            f"{marker}{self.used:,}/{self.capacity:,} ({self.fraction:.0%}) "
            f"[{items}; reserve {self.reserve:,}]"
        )


#: Exact schema costs, keyed by the serialised payload. The tool set is fixed for a
#: session -- the system prompt is frozen and the tools nearly always with it -- so this
#: is counted once and reused, rather than either paying a `/tokenize` round-trip every
#: turn or living with an estimate. "Nearly": a background MCP connect that lands after
#: the first request adds its tools mid-session, measured live on 2026-09-11. Keying by
#: payload rather than by session is what makes that harmless here -- the new array is a
#: new key and gets its own exact count. Measured against the real payload, estimating overshot the
#: exact count by 42%, which is slack taken directly out of the conversation.
#:
#: Keyed by payload, not by endpoint: rotated subagents may count against different
#: boxes, and the shared entry is correct while a role chain serves one model family
#: (same tokenizer). If heterogeneous models ever join a chain, this is the trade to
#: revisit -- deliberate, not an oversight.
_SCHEMA_CACHE: dict[str, int] = {}


def _schema_payload(tools: Sequence[dict[str, Any]] | None) -> str:
    return json.dumps(list(tools or []), separators=(",", ":"), sort_keys=True)


async def schema_tokens(
    tools: Sequence[dict[str, Any]] | None, counter: TokenCounter | None = None
) -> int:
    """Cost of the tool schemas, exact where the endpoint can tell us."""
    if not tools:
        return 0
    payload = _schema_payload(tools)
    cached = _SCHEMA_CACHE.get(payload)
    if cached is not None:
        return cached

    exact = await counter(payload) if counter is not None else None
    cost = exact if exact is not None else estimate_tokens(payload)
    if exact is not None:
        _SCHEMA_CACHE[payload] = exact
    return cost


def schema_digest(tools: Sequence[dict[str, Any]] | None) -> str:
    """Short stable identity for a tool set.

    The offered set is not constant within a session: `registry.available()` filters on
    service-probe TTLs and live permission policy, so the tools shown at one request can
    differ from the next with nothing recording it. A digest makes the change visible
    without storing the payload, which is large, repeats every turn, and would land in
    the full-text index if it lived in a message.
    """
    if not tools:
        return "none"
    return hashlib.sha256(_schema_payload(tools).encode()).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class Anchor:
    """The provider's own count of a prefix of this conversation.

    `usage.prompt_tokens` is the only authoritative size of what was sent, and it is
    already recorded per completion. Holding on to it means a later measurement counts
    the tail that arrived since instead of re-posting a quarter-million-token
    transcript to `/tokenize` on every iteration -- which is what this did, once per
    turn, for the length of a session.

    `covers` is how many visible messages the count included and `fingerprint` pins
    what they were. Anything that rewrites history -- compaction, a trim, a stub --
    changes the fingerprint and the anchor is dropped rather than trusted: an anchor
    that has quietly stopped describing the transcript would under-count, and
    under-counting the window is how a session ends up one token over, forever.
    """

    tokens: int
    covers: int
    fingerprint: str


def fingerprint(messages: Sequence[Message], count: int) -> str:
    """Identify the first `count` visible messages cheaply but not loosely.

    Ids and lengths, not content: a rewritten message keeps its id and almost never
    its length, and hashing megabytes on every iteration is the cost this exists to
    avoid.
    """
    visible = [m for m in messages if not m.hidden][:count]
    parts = [f"{m.id}:{len(message_text(m))}" for m in visible]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


async def measure(
    *,
    window: int,
    messages: Sequence[Message],
    system: str = "",
    tools: Sequence[dict[str, Any]] | None = None,
    note: str = "",
    reserve: int = MIN_RESPONSE,
    counter: TokenCounter | None = None,
    anchor: Anchor | None = None,
) -> Budget:
    """Cost this request, preferring the endpoint's own tokeniser.

    The conversation is counted in a single call rather than per message: one round-trip
    instead of N, and it captures the template's framing between turns. With an
    `anchor` the call covers only what arrived after the provider's own last count.
    """
    budget = Budget(window=window, reserve=reserve)

    visible = [m for m in messages if not m.hidden]
    if (
        anchor is not None
        and anchor.covers <= len(visible)
        and fingerprint(messages, anchor.covers) == anchor.fingerprint
    ):
        tail = _render(visible[anchor.covers :], "")
        added: int | None = await counter(tail) if counter and tail else None
        budget.measured = added is not None or not tail
        budget.parts["conversation"] = anchor.tokens + (
            added if added is not None else estimate_tokens(tail)
        )
        budget.parts["tools"] = await schema_tokens(tools, counter)
        if note:
            budget.parts["note"] = estimate_tokens(note)
        return budget

    body = _render(messages, system)
    counted: int | None = None
    if counter is not None:
        counted = await counter(body)
    budget.measured = counted is not None
    budget.parts["conversation"] = (
        counted if counted is not None else estimate_tokens(body)
    )
    budget.parts["tools"] = await schema_tokens(tools, counter)
    if note:
        budget.parts["note"] = estimate_tokens(note)
    return budget


def _render(messages: Sequence[Message], system: str) -> str:
    chunks: list[str] = []
    if system:
        chunks.append(system)
    for message in messages:
        if message.hidden:
            continue
        chunks.append(f"{message.role.value}: {message_text(message)}")
    return "\n".join(chunks)


def trim_to_fit(
    messages: Sequence[Message], budget: Budget, *, keep_recent: int = 4
) -> tuple[list[Message], list[Message]]:
    """Drop the oldest messages until the request fits, returning what to keep.

    The last resort, after compaction has been tried and either failed or not been
    enough. Sending a request known not to fit is strictly worse: it costs a round-trip
    to be told what was already known, and the loop treats the resulting error as a step
    that needs recovering from.

    Never touches the most recent ``keep_recent`` messages -- the current exchange is the
    one the model is answering, and trimming it produces a reply to a question nobody
    asked.
    """
    visible = [m for m in messages if not m.hidden]
    if budget.fits() or len(visible) <= keep_recent:
        return list(messages), []

    # Proportional first cut rather than one-at-a-time: the conversation is the only part
    # that can shrink, so the share to drop is known up front.
    conversation = budget.parts.get("conversation", 0)
    if conversation <= 0:
        return list(messages), []

    droppable = visible[:-keep_recent] if keep_recent else list(visible)
    weights = [max(1, estimate_tokens(message_text(m))) for m in droppable]
    need = -budget.remaining
    dropped, freed = 0, 0
    for weight in weights:
        if freed >= need:
            break
        freed += weight
        dropped += 1

    if dropped == 0:
        return list(messages), []

    removed_messages = droppable[:dropped]
    removed = {id(m) for m in removed_messages}
    kept = [m for m in messages if id(m) not in removed]
    log.warning(
        "trimmed %d message(s) (~%d tokens) so the request would fit: %s",
        dropped, freed, budget.describe(),
    )
    return kept, removed_messages


_OVERFLOW_NUMBERS: tuple[re.Pattern[str], ...] = (
    # vLLM / OpenAI: "maximum context length is 65536 tokens. However, you requested 66000 tokens"
    re.compile(r"maximum context length is ([\d,]+) tokens.*?requested ([\d,]+) tokens", re.I | re.S),
    # vLLM: "Input length (66000) exceeds model's maximum context length (65536)"
    re.compile(r"input length \(([\d,]+)\) exceeds.*?\(([\d,]+)\)", re.I | re.S),
)


def overflow_shortfall(detail: str, used: int) -> int:
    """How far over the request was, from the server's own numbers when it gave
    them, else a tenth of what was counted. Never less than one token."""
    for pattern in _OVERFLOW_NUMBERS:
        match = pattern.search(detail or "")
        if not match:
            continue
        a, b = (int(g.replace(",", "")) for g in match.groups())
        maximum, requested = (a, b) if "maximum" in pattern.pattern[:20] else (b, a)
        return max(1, requested - maximum + TEMPLATE_OVERHEAD)
    return max(1, used // 10)


def trim_notice(count: int) -> Message:
    """The stored marker that replaces trimmed history.

    A trim used to be silent AND ephemeral: the same rows were re-dropped on every
    iteration (history is refetched each round) while the model was never told
    anything had gone. Now the drop is persisted -- rows hidden, this marker stored --
    so it is paid once and admitted to.
    """
    plural = "" if count == 1 else "s"
    return Message(
        role=Role.USER,
        synthetic=True,
        content=(
            f"[{count} earlier message{plural} were dropped to fit the context "
            "window; their content is no longer available.]"
        ),
    )
