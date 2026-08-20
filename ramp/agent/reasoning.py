"""How often the model should think, and when it should not.

Measured on one 50-iteration turn: 38.1 minutes in the model, 0.2 minutes running tools.
Round trips are the whole cost. And 438,795 characters of reasoning were generated and
then discarded -- `Message.to_openai` drops reasoning by design and never sends it back
-- which is roughly 110k tokens, about 31 of those 38 minutes. Meanwhile 59% of
iterations are pure tool calls with no prose at all: the model deliberated, then said
nothing and read a file.

**Depth is not controllable on this endpoint, frequency is.** Measured against
192.168.86.24:8000 with a prompt chosen to induce long reasoning, three samples each:

    baseline         [6083, 4840, 4815]   median 4840
    reasoning_effort=low    [5051, 5001, 5312]   median 5051
    reasoning_effort=high   [5238, 5157, 5947]   median 5238
    enable_thinking=False   [0, 0, 0]            median 0

low and high differ by 4% while the baseline alone spreads 26% -- vLLM accepts
`reasoning_effort` and ignores it. `enable_thinking` is absolute and reliable. So these
levels grade *how often* thinking runs, and every one of them does something real. A knob
that silently does nothing is worse than no knob; this codebase has already turned up
three of those.

None of this is ever told to the model. It is a request parameter, not an instruction --
the last thing put in its context about its own limits made it stop working and start
tidying up.
"""

from __future__ import annotations

from enum import StrEnum


class Reasoning(StrEnum):
    #: Never think. Fastest, and blind.
    OFF = "off"
    #: Think only when the request arrives.
    LOW = "low"
    #: Think when the request arrives and when something has gone wrong. The default.
    HYBRID = "hybrid"
    #: Think on every request. What ramp did before any of this existed.
    HIGH = "high"


class Step(StrEnum):
    """Why this request is being made -- the signal the mode reasons about."""

    #: The first sample of a user's turn. It has to understand the request.
    OPENING = "opening"
    #: A follow-up after tool calls that all succeeded. Usually "read the next file".
    ROUTINE = "routine"
    #: A follow-up after a tool returned an error, or a check failed.
    RECOVERING = "recovering"


def wants_thinking(mode: Reasoning, step: Step) -> bool:
    """Whether this particular request should carry reasoning."""
    if mode is Reasoning.OFF:
        return False
    if mode is Reasoning.HIGH:
        return True
    if mode is Reasoning.LOW:
        # Only understanding the request. Everything after it is executed, not pondered.
        return step is Step.OPENING
    # HYBRID: the two moments where being wrong is expensive -- understanding the
    # request, and working out why something just failed.
    return step is not Step.ROUTINE


def thinking_kwargs(enabled: bool) -> dict[str, object]:
    """The wire form. Empty when thinking is on, since that is the model's default."""
    return {} if enabled else {"chat_template_kwargs": {"enable_thinking": False}}
