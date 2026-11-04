"""SSE parsing and streaming tool-call assembly.

This module is deliberately transport-free: it consumes an async iterable of decoded
*lines* and yields typed events. That is the seam the previous implementation of this
project lacked -- its fake endpoint yielded already-assembled chunk objects, so the
parser below was never exercised by a test and shipped three independent bugs.

Three rules encode those bugs as invariants:

1. Tool calls accumulate in a dict keyed by ``delta.tool_calls[*].index``, never by
   position in the delta array. A single chunk may carry several entries, and entries
   for different calls interleave across chunks.
2. ``arguments`` fragments are concatenated as *strings* and JSON-parsed exactly once,
   at the end.
3. Arguments that fail to parse become a tool call carrying an error, never ``{}``.
   Executing a tool with silently-emptied arguments is worse than failing: the model
   is never told it made a mistake, so it cannot correct itself.

Reasoning is read from ``delta.reasoning`` *and* ``delta.reasoning_content``. vLLM
0.27 emits the former; other builds and DeepSeek emit the latter. A parser reading only
``delta.content`` sees nothing at all during a reasoning model's thinking phase.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from typing import Any

from ramp.error.classifier import is_context_overflow
from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind
from ramp.util.log import get_logger

log = get_logger(__name__)

DONE_SENTINEL = "[DONE]"
_DATA_PREFIX = "data:"

# Some models emit their reasoning inline in content wrapped in these tags, when the
# server is run without a reasoning parser. Stripped so it does not pollute the answer.
THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"


def _detail(payload: dict[str, Any], block: str, key: str) -> int:
    """One number out of a usage sub-object, whatever the server put there.

    A provider that omits the block, sends it as null, or puts a string in it is
    reporting nothing, not an error: usage accounting must never fail a completion
    that already succeeded.
    """
    details = payload.get(block)
    if not isinstance(details, dict):
        return 0
    try:
        return int(details.get(key) or 0)
    except (TypeError, ValueError):
        return 0


@dataclass(slots=True)
class Usage:
    #: The whole prompt, cache hits included -- what the window has to hold.
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    #: Of the prompt, what was read from or written to a prompt cache. The native
    #: wires report these directly; the OpenAI dialect carries the read half inside
    #: `prompt_tokens_details`. The budget ignores them, the transcript shows them.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    #: Of the completion, what was spent thinking, when the provider says.
    reasoning_tokens: int = 0

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Usage:
        """Read an OpenAI-dialect usage block, details included.

        The details are why this reads more than three numbers. Every completion this
        machine recorded came through the OpenAI wire, and this parser took only the
        top-level counts, so `waive usage` showed `cache_read_tokens` as zero on all 356
        of them -- which reads as "prompt caching is doing nothing" when it means "ramp
        cannot see it". OpenRouter and OpenAI report reuse as
        `prompt_tokens_details.cached_tokens`, and vLLM and llama.cpp use the same
        shape where they report it at all.

        **Measured, because a zero here is easy to misread as a fact about the engine.**
        vLLM omits `prompt_tokens_details` altogether -- absent, not zero -- so every
        vLLM request on this machine records `cache_read_tokens=0`. Its prefix cache is
        working the whole time: `vllm:prefix_cache_hits_total` over `..._queries_total`
        came to 72.9%, and an identical 9,161-token prefix answered in 1.06s against
        3.11s cold. llama.cpp does report the field, which is why one model in the store
        shows caching and four show none. Read a zero as "not visible here", never as
        "not happening".
        """
        return cls(
            prompt_tokens=int(payload.get("prompt_tokens") or 0),
            completion_tokens=int(payload.get("completion_tokens") or 0),
            total_tokens=int(payload.get("total_tokens") or 0),
            cache_read_tokens=_detail(payload, "prompt_tokens_details", "cached_tokens"),
            reasoning_tokens=_detail(
                payload, "completion_tokens_details", "reasoning_tokens"
            ),
        )


@dataclass(slots=True)
class ToolCall:
    """One assembled tool call.

    ``error`` is set when ``raw_arguments`` could not be decoded. The agent loop turns
    such a call into a tool-result message describing the problem rather than executing
    it, so the model gets a chance to reissue it correctly.
    """

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    error: ToolError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(slots=True)
class Completion:
    """The fully assembled result of one provider turn."""

    text: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage | None = None
    model: str | None = None
    #: Provider-qualified ref of the endpoint that actually answered, stamped by
    #: `FallbackChain` -- the only party that knows. `model` above is what the server
    #: echoed; after a failover the two disagree, and a transcript that credits the
    #: requested primary hides which model wrote the reply.
    served_by: str | None = None
    #: What a wire needs back on the next request to continue this turn -- a signed
    #: thinking block, a thought signature -- keyed by wire. Stored beside the message
    #: (`message_provider_state`) and rendered by `Message.to_openai`.
    provider_state: dict[str, str] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


# --- streaming events -------------------------------------------------------------


@dataclass(slots=True)
class TextDelta:
    text: str


@dataclass(slots=True)
class ReasoningDelta:
    text: str


@dataclass(slots=True)
class ToolCallStarted:
    """Emitted when a call's name first becomes known, so the UI can show it early."""

    index: int
    id: str
    name: str


@dataclass(slots=True)
class CompletionDone:
    completion: Completion


StreamEvent = TextDelta | ReasoningDelta | ToolCallStarted | CompletionDone


# --- assembly ---------------------------------------------------------------------


@dataclass
class _PartialCall:
    index: int
    id: str = ""
    name: str = ""
    args: list[str] = field(default_factory=list)
    announced: bool = False

    @property
    def raw_arguments(self) -> str:
        return "".join(self.args)


class _ThinkTagStripper:
    """Splits ``<think>...</think>`` out of a content stream, incrementally.

    Operates across chunk boundaries: a tag may be split between two deltas, so any
    trailing partial-tag text is held back until it can be resolved.
    """

    def __init__(self, open_tag: str = THINK_OPEN, close_tag: str = THINK_CLOSE) -> None:
        self._buffer = ""
        self._inside = False
        self._open = open_tag
        self._close = close_tag

    def feed(self, text: str) -> tuple[str, str]:
        """Return ``(visible_text, reasoning_text)`` for this delta."""
        self._buffer += text
        visible: list[str] = []
        reasoning: list[str] = []

        while self._buffer:
            if self._inside:
                close = self._buffer.find(self._close)
                if close == -1:
                    keep = _partial_tag_suffix(self._buffer, self._close)
                    if keep:
                        reasoning.append(self._buffer[:-keep])
                        self._buffer = self._buffer[-keep:]
                    else:
                        reasoning.append(self._buffer)
                        self._buffer = ""
                    break
                reasoning.append(self._buffer[:close])
                self._buffer = self._buffer[close + len(self._close) :]
                self._inside = False
            else:
                open_at = self._buffer.find(self._open)
                if open_at == -1:
                    keep = _partial_tag_suffix(self._buffer, self._open)
                    if keep:
                        visible.append(self._buffer[:-keep])
                        self._buffer = self._buffer[-keep:]
                    else:
                        visible.append(self._buffer)
                        self._buffer = ""
                    break
                visible.append(self._buffer[:open_at])
                self._buffer = self._buffer[open_at + len(self._open) :]
                self._inside = True

        return "".join(visible), "".join(reasoning)

    def flush(self) -> tuple[str, str]:
        """Emit whatever is still held back at end of stream."""
        remainder, self._buffer = self._buffer, ""
        if not remainder:
            return "", ""
        return ("", remainder) if self._inside else (remainder, "")


def _partial_tag_suffix(text: str, tag: str) -> int:
    """Length of the trailing substring of ``text`` that could start ``tag``."""
    max_len = min(len(tag) - 1, len(text))
    for size in range(max_len, 0, -1):
        if text.endswith(tag[:size]):
            return size
    return 0


class CompletionAssembler:
    """Accumulates deltas into a single ``Completion``.

    One assembler serves exactly one attempt. Reusing one across a retry is what
    produced duplicated text and concatenated tool arguments in the previous
    implementation; ``RetryPolicy.execute`` taking a factory prevents that by
    construction, and this class holding no reset method keeps it that way.
    """

    def __init__(self, *, strip_think_tags: bool = True) -> None:
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._calls: dict[int, _PartialCall] = {}
        self._finish_reason: str | None = None
        self._usage: Usage | None = None
        self._model: str | None = None
        self._stripper = _ThinkTagStripper() if strip_think_tags else None
        self._saw_terminal = False

    @property
    def saw_terminal(self) -> bool:
        """Whether a finish_reason was observed; False means the stream was cut short."""
        return self._saw_terminal

    def feed_payload(self, payload: dict[str, Any]) -> list[StreamEvent]:
        """Consume one decoded ``data:`` payload, returning any events it produced."""
        events: list[StreamEvent] = []

        if isinstance(payload.get("error"), (dict, str)):
            raise _error_from_event(payload["error"])

        if isinstance(payload.get("model"), str):
            self._model = payload["model"]
        if isinstance(payload.get("usage"), dict):
            self._usage = Usage.from_payload(payload["usage"])

        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return events  # usage-only final chunk

        choice = choices[0]
        if not isinstance(choice, dict):
            return events

        finish = choice.get("finish_reason")
        if isinstance(finish, str):
            self._finish_reason = finish
            self._saw_terminal = True

        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return events

        # Reasoning: vLLM 0.27 uses "reasoning"; other builds use "reasoning_content".
        for key in ("reasoning", "reasoning_content"):
            value = delta.get(key)
            if isinstance(value, str) and value:
                self._reasoning.append(value)
                events.append(ReasoningDelta(value))

        content = delta.get("content")
        if isinstance(content, str) and content:
            if self._stripper is not None:
                visible, thought = self._stripper.feed(content)
            else:
                visible, thought = content, ""
            if thought:
                self._reasoning.append(thought)
                events.append(ReasoningDelta(thought))
            if visible:
                self._text.append(visible)
                events.append(TextDelta(visible))

        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            events.extend(self._feed_tool_calls(raw_calls))

        return events

    def _feed_tool_calls(self, raw_calls: Iterable[Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []

        for position, entry in enumerate(raw_calls):
            if not isinstance(entry, dict):
                continue

            # Key on the entry's own index. Falling back to array position keeps
            # servers that omit `index` working, but index wins whenever present.
            index = entry.get("index")
            if not isinstance(index, int):
                index = position

            call = self._calls.get(index)
            if call is None:
                call = _PartialCall(index=index)
                self._calls[index] = call

            entry_id = entry.get("id")
            if isinstance(entry_id, str) and entry_id:
                call.id = entry_id

            function = entry.get("function")
            if isinstance(function, dict):
                name = function.get("name")
                if isinstance(name, str) and name:
                    call.name = name
                args = function.get("arguments")
                if isinstance(args, str) and args:
                    call.args.append(args)

            if call.name and not call.announced:
                call.announced = True
                events.append(ToolCallStarted(index=index, id=call.id, name=call.name))

        return events

    def finish(self) -> Completion:
        """Assemble the final completion. Safe to call once."""
        if self._stripper is not None:
            visible, thought = self._stripper.flush()
            if visible:
                self._text.append(visible)
            if thought:
                self._reasoning.append(thought)

        truncated = self._finish_reason == "length"
        calls = [
            _finalise_call(call, truncated=truncated)
            for _, call in sorted(self._calls.items())
        ]
        text = "".join(self._text)
        if not calls:
            # The server's tool parser missed them: a template mismatch, or a vLLM
            # started without `--enable-auto-tool-choice`, hands the model's calls
            # back as text, and the turn ended with the call printed instead of run.
            text, calls = _calls_in_text(text)

        return Completion(
            text=text,
            reasoning="".join(self._reasoning),
            tool_calls=calls,
            finish_reason=self._finish_reason,
            usage=self._usage,
            model=self._model,
        )


_HERMES_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_MISTRAL_CALLS = re.compile(r"\[TOOL_CALLS\]\s*(\[.*\])", re.DOTALL)


def _calls_in_text(text: str) -> tuple[str, list[ToolCall]]:
    """Tool calls a model wrote into its text, in the two formats local models use:
    Hermes/Qwen `<tool_call>{"name": ..., "arguments": {...}}</tool_call>` and
    Mistral `[TOOL_CALLS][{...}]`. Returns the text with them removed and the calls.
    Only well-formed calls with a name count; anything else is left as text."""
    found: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []
    for match in _HERMES_CALL.finditer(text):
        try:
            payload = _loads_lenient(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            found.append(payload)
            spans.append(match.span())
    if not found:
        mistral = _MISTRAL_CALLS.search(text)
        if mistral is not None:
            try:
                payload = _loads_lenient(mistral.group(1))
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, list) and all(isinstance(p, dict) for p in payload):
                found = payload
                spans = [mistral.span()]
    calls: list[ToolCall] = []
    for index, item in enumerate(found):
        name = item.get("name")
        arguments = item.get("arguments", item.get("parameters", {}))
        if isinstance(arguments, str):
            try:
                arguments = _loads_lenient(arguments)
            except json.JSONDecodeError:
                arguments = None
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            return text, []
        calls.append(
            ToolCall(
                id=f"call_{index}_{uuid.uuid4().hex[:12]}",
                name=name,
                arguments=arguments,
                raw_arguments=json.dumps(arguments),
            )
        )
    if not calls:
        return text, []
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    log.info("recovered %d tool call(s) the server left in the text", len(calls))
    return text.strip(), calls


def _loads_lenient(raw: str) -> Any:
    """`json.loads`, then -- only if that fails -- once more after repairing the
    mistakes local models make most in tool arguments: a markdown fence around the
    object, a trailing comma, and raw newlines or tabs inside a string (a file body
    written without escaping). Each failed parse cost a whole round: the model was
    told its JSON was invalid and reissued the call. Anything the repair cannot fix
    raises the original error, so the cut-off detection below still sees it."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as first:
        repaired = _repair_json(raw)
        if repaired == raw:
            raise
        try:
            parsed = json.loads(repaired)
        except json.JSONDecodeError:
            raise first from None
        log.info("repaired tool-call JSON (%s)", first.msg)
        return parsed


def _repair_json(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rstrip()
        if text.endswith("```"):
            text = text[:-3]
    out: list[str] = []
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            elif ch in "\n\r\t":
                out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch])
                continue
            out.append(ch)
            continue
        if ch == '"':
            in_string = True
        elif ch == ",":
            rest = text[i + 1 :].lstrip()
            if rest[:1] in ("}", "]"):
                continue
        out.append(ch)
    return "".join(out)


def _finalise_call(partial: _PartialCall, *, truncated: bool) -> ToolCall:
    raw = partial.raw_arguments
    # A server that sends no id gets one unique to this call. `call_{index}` repeated
    # every turn, and orphan repair matches ids across the whole history, so a result
    # could be paired with a call from a different turn.
    call_id = partial.id or f"call_{partial.index}_{uuid.uuid4().hex[:12]}"

    if not partial.name:
        return ToolCall(
            id=call_id,
            name="",
            raw_arguments=raw,
            error=ToolError(
                ToolErrorKind.INVALID_ARGS,
                "the model emitted a tool call with no function name",
            ),
        )

    # A genuinely no-argument tool sends "" or nothing at all.
    if not raw.strip():
        return ToolCall(id=call_id, name=partial.name, arguments={}, raw_arguments=raw)

    try:
        parsed = _loads_lenient(raw)
    except json.JSONDecodeError as exc:
        # An unterminated string is itself evidence the payload was cut off, whatever
        # the server said its finish reason was. Seen live: an 8,356-character
        # `write_file` arrived clipped mid-expression with `finish_reason: stop`, so the
        # model was told only that its JSON was invalid and reissued the same oversized
        # call rather than splitting the file.
        cut_off = truncated or exc.msg.startswith("Unterminated")
        detail = (
            "your tool-call arguments were cut off before they finished; the payload is "
            "too large for one call. Write the file in parts, or make a smaller edit "
            "with `patch`"
            if cut_off
            else f"your tool-call arguments were not valid JSON ({exc.msg}); reissue the call"
        )
        log.warning("tool call %s has undecodable arguments: %r", partial.name, raw[:200])
        return ToolCall(
            id=call_id,
            name=partial.name,
            raw_arguments=raw,
            error=ToolError(
                ToolErrorKind.INVALID_ARGS,
                detail,
                source=exc,
                metadata={"raw_arguments": raw[:2000], "truncated": str(truncated)},
            ),
        )

    if not isinstance(parsed, dict):
        return ToolCall(
            id=call_id,
            name=partial.name,
            raw_arguments=raw,
            error=ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"tool arguments must be a JSON object, got {type(parsed).__name__}",
            ),
        )

    return ToolCall(id=call_id, name=partial.name, arguments=parsed, raw_arguments=raw)


def _error_from_event(payload: dict[str, Any] | str) -> LLMError:
    """Turn an in-stream error envelope into a structured error."""
    if isinstance(payload, str):
        return LLMError(LLMErrorKind.PROVIDER_ERROR, payload)
    message = payload.get("message") or payload.get("detail") or json.dumps(payload)[:300]
    kind = (
        LLMErrorKind.CONTEXT_OVERFLOW
        if is_context_overflow(str(message))
        else LLMErrorKind.PROVIDER_ERROR
    )
    return LLMError(kind, str(message))


# --- line-level SSE parsing --------------------------------------------------------


def iter_payloads(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    """Decode ``data:`` lines into payloads, skipping comments and junk.

    Synchronous counterpart of :func:`parse_sse`, used by tests over fixture files.
    """
    for line in lines:
        payload = _decode_line(line)
        if payload is _SKIP:
            continue
        if payload is _DONE:
            return
        yield payload  # type: ignore[misc]


class _Sentinel:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


_SKIP = _Sentinel("skip")
_DONE = _Sentinel("done")


def _decode_line(line: str) -> dict[str, Any] | _Sentinel:
    stripped = line.strip()
    if not stripped or stripped.startswith(":"):
        return _SKIP  # keep-alive or comment
    if not stripped.startswith(_DATA_PREFIX):
        return _SKIP  # event:/id:/retry: fields carry nothing we need
    body = stripped[len(_DATA_PREFIX) :].strip()
    if not body:
        return _SKIP
    if body == DONE_SENTINEL:
        return _DONE
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("skipping unparseable SSE data line: %r", body[:200])
        return _SKIP
    return payload if isinstance(payload, dict) else _SKIP


async def parse_sse(
    lines: AsyncIterator[str],
    *,
    strip_think_tags: bool = True,
    require_terminal: bool = True,
) -> AsyncIterator[StreamEvent]:
    """Parse an SSE line stream into events, ending with a single ``CompletionDone``.

    Raises ``LLMError`` if the stream ends without a ``finish_reason`` and
    ``require_terminal`` is set -- that is a mid-stream disconnect, and treating it as
    a normal end would hand the agent loop a silently truncated turn.
    """
    assembler = CompletionAssembler(strip_think_tags=strip_think_tags)
    done = False

    async for line in lines:
        payload = _decode_line(line)
        if payload is _SKIP:
            continue
        if payload is _DONE:
            done = True
            break
        for event in assembler.feed_payload(payload):  # type: ignore[arg-type]
            yield event

    if require_terminal and not assembler.saw_terminal:
        raise LLMError(
            LLMErrorKind.NETWORK,
            "stream ended without a finish_reason"
            + ("" if done else " or [DONE] sentinel")
            + " (connection dropped mid-response)",
        )

    yield CompletionDone(assembler.finish())


def assemble_from_lines(lines: Iterable[str], *, strip_think_tags: bool = True) -> Completion:
    """Synchronous convenience used by fixture tests."""
    assembler = CompletionAssembler(strip_think_tags=strip_think_tags)
    for payload in iter_payloads(lines):
        assembler.feed_payload(payload)
    return assembler.finish()
