"""How often the model should think, and when it should not.

Measured on one 50-iteration turn: 38.1 minutes in the model, 0.2 minutes running tools.
Round trips are the whole cost. And 438,795 characters of reasoning were generated and
then discarded -- `Message.to_openai` drops reasoning by design and never sends it back
-- which is roughly 110k tokens, about 31 of those 38 minutes. Meanwhile 59% of
iterations are pure tool calls with no prose at all: the model deliberated, then said
nothing and read a file.

**Both depth and frequency are controllable, and they are separate dials.**

Depth is `reasoning_effort`, and it only works *inside* `chat_template_kwargs` -- it is a
variable handed to the Jinja chat template, not a sampling parameter. An earlier
measurement here concluded it was inert and said so in this docstring; that test put it
at the top level of the request body and read the difference through temperature noise.
At temperature 0 with a fixed seed, against the primary vLLM box, every setting produces a
distinct output:

    baseline                            9,425 chars of reasoning
    chat_template_kwargs low            3,433
    chat_template_kwargs medium         5,284
    chat_template_kwargs high           9,216   (so `high` is the model's default)
    top-level reasoning_effort=low      6,561   (a different, weaker path)
    chat_template_kwargs enable_thinking=False  0

Confirmed on a second prompt: low 2,225, medium 2,574, high 11,112. `low` is not a nudge
-- it removes roughly three quarters of the reasoning.

Frequency is `enable_thinking`, which is absolute: off means no reasoning at all, on every
request that carries it.

So `Reasoning` grades *how often* to think and `Effort` grades *how hard*, and they
compose. A knob that silently does nothing is worse than no knob -- which is exactly what
this docstring described for as long as the measurement behind it was wrong.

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


class Effort(StrEnum):
    """How hard to think, when thinking at all.

    Sent as `chat_template_kwargs.reasoning_effort`. `DEFAULT` sends nothing, which the
    measurement above shows is the same as `HIGH` on Qwen3.8 -- but saying nothing keeps
    ramp out of the way of a model whose template spells the levels differently.
    """

    DEFAULT = "default"
    LOW = "low"
    MEDIUM = "medium"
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


def thinking_kwargs(
    enabled: bool, effort: Effort = Effort.DEFAULT
) -> dict[str, object]:
    """The wire form: one `chat_template_kwargs` block carrying both dials.

    Both keys live under `chat_template_kwargs` because both are template variables. A
    top-level `reasoning_effort` reaches a different path and has a weaker, different
    effect -- measured, not assumed -- so it is never sent there.

    Empty when thinking is on at default effort, since that is what the model does
    already and an empty `extra` keeps the request byte-identical to what it was.
    """
    kwargs: dict[str, object] = {}
    if not enabled:
        # Absolute, and nothing else matters once it is set: effort grades reasoning that
        # is not going to happen.
        kwargs["enable_thinking"] = False
    elif effort is not Effort.DEFAULT:
        kwargs["reasoning_effort"] = effort.value
    return {"chat_template_kwargs": kwargs} if kwargs else {}
