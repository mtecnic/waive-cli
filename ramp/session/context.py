"""Context window accounting (ARCH.md §4).

The compaction threshold is only meaningful if the numbers are real. The previous
implementation estimated tokens as ``len(text) // 4`` and hardcoded the window to
32000, so "compact at 85%" meant "compact at 85% of a guess of a guess".

Here counts come from the serving endpoint's ``/tokenize`` where available, and the
window from ``max_model_len``. When neither is available the estimate is used, and
``TokenUsage.measured`` records that it was an estimate so the UI can say so instead
of implying precision it does not have.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from ramp.session.message import Message

# Rough bytes-per-token for the fallback estimate. Deliberately pessimistic (low
# divisor -> higher count) so an unmeasured session compacts early rather than
# overflowing.
ESTIMATE_CHARS_PER_TOKEN = 3.2

# Per-message framing overhead in the chat template (role markers, separators).
MESSAGE_OVERHEAD_TOKENS = 4


class TokenCounter(Protocol):
    """Something that can count tokens exactly. Returns None if it cannot."""

    async def __call__(self, text: str) -> int | None: ...


@dataclass(frozen=True, slots=True)
class TokenUsage:
    used: int
    window: int
    measured: bool

    @property
    def fraction(self) -> float:
        return self.used / self.window if self.window > 0 else 0.0

    @property
    def remaining(self) -> int:
        return max(0, self.window - self.used)

    def over(self, threshold: float) -> bool:
        return self.fraction >= threshold

    def describe(self) -> str:
        marker = "" if self.measured else "~"
        return f"{marker}{self.used:,}/{self.window:,} ({self.fraction:.0%})"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, int(len(text) / ESTIMATE_CHARS_PER_TOKEN))


def message_text(message: Message) -> str:
    """Everything in a message that will occupy context.

    Tool-call arguments count: a call carrying a large JSON payload consumes just as
    much window as prose, and omitting it is how context accounting drifts.
    """
    parts = [message.content]
    for call in message.tool_calls:
        parts.append(call.name)
        parts.append(call.arguments)
    return "\n".join(p for p in parts if p)


def estimate_messages(messages: list[Message], system: str = "") -> int:
    total = estimate_tokens(system)
    for message in messages:
        if message.hidden:
            continue
        total += estimate_tokens(message_text(message)) + MESSAGE_OVERHEAD_TOKENS
    return total


async def count_context(
    messages: list[Message],
    system: str,
    window: int,
    counter: TokenCounter | None = None,
) -> TokenUsage:
    """Measure context use, preferring an exact count.

    The whole rendered conversation is counted in one call rather than per message:
    it is one round-trip instead of N, and it captures the chat template's framing.
    """
    if counter is not None:
        rendered = _render_for_counting(messages, system)
        exact = await counter(rendered)
        if exact is not None:
            return TokenUsage(used=exact, window=window, measured=True)

    return TokenUsage(
        used=estimate_messages(messages, system), window=window, measured=False
    )


def _render_for_counting(messages: list[Message], system: str) -> str:
    """Flatten a conversation into the text whose tokens we want counted."""
    chunks: list[str] = []
    if system:
        chunks.append(system)
    for message in messages:
        if message.hidden:
            continue
        chunks.append(f"{message.role.value}: {message_text(message)}")
    return "\n\n".join(chunks)


def usage_from_completion_tokens(
    prompt_tokens: int, window: int
) -> TokenUsage:
    """Build usage from a provider's reported prompt_tokens.

    This is the most accurate source available -- it is what the server actually
    tokenized -- so the loop prefers it once a turn has completed.
    """
    return TokenUsage(used=prompt_tokens, window=window, measured=True)


def tool_result_size(payload: Any) -> int:
    """Approximate tokens a tool result will occupy once serialized."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return estimate_tokens(text)
