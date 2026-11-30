"""Map raw exceptions and HTTP responses onto structured error kinds.

This is the only place that knows about httpx types or status codes. Everything
downstream reasons about ``LLMErrorKind`` / ``ToolErrorKind``.

`OVERFLOW_PATTERNS` is the union of pi's (github.com/earendil-works/pi, MIT) and
opencode's (github.com/anomalyco/opencode, MIT) lists, plus ramp's own.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind

# How providers phrase a context-length problem. None of them use a distinct status
# code, and the phrasings diverge enough that a short substring list missed most of
# them. The union of pi's and opencode's lists plus the ones ramp had, as regexes so
# the numbers in "maximum context length is 65536 tokens" do not matter. Checked
# case-insensitively, exclusions first: a Bedrock-style "Too many tokens, please wait"
# is throttling, not overflow, and retrying it is right where compacting is wrong.
OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"prompt is too long",                                            # Anthropic
        r"request[_ ]too[_ ]large|request entity too large",              # 413 bodies
        r"input is too long for requested model",                         # Bedrock
        r"exceeds the context window",                                    # OpenAI
        r"exceeds (?:the )?(?:model'?s )?maximum context length",         # OpenAI-compatible
        r"input token count.*exceeds the maximum",                        # Gemini
        r"tokens in request more than max tokens allowed",
        r"maximum prompt length is \d+",                                  # xAI
        r"reduce the length of the messages",                             # Groq, vLLM
        r"maximum context length is [\d,]+ tokens",                       # OpenRouter, vLLM
        r"exceeds (?:the )?maximum allowed input length",
        r"input \(\d+ tokens\) is longer than the model'?s context length",  # Together
        r"exceeds the limit of \d+",                                      # Copilot
        r"exceeds the available context size",                            # llama.cpp
        r"greater than the context length",                               # LM Studio
        r"context window exceeds limit",                                  # MiniMax
        r"exceeded model token limit",                                    # Kimi
        r"too large for model with \d+ maximum context length",           # Mistral
        r"prompt has [\d,]+ tokens?, but the configured context size",    # DeepSeek
        r"model_context_window_exceeded",                                 # z.ai
        r"prompt too long; exceeded (?:max )?context length",             # Ollama
        r"range of input length should be",                               # DashScope
        r"context length is only \d+ tokens",
        r"input length.*exceeds.*context length",                         # vLLM
        r"context[_ ]length[_ ]exceeded|too many tokens|token limit exceeded",
        r"tokens \+ .*max_new_tokens.* must be <=",                        # TGI
        # ramp's original substrings, kept
        r"max_model_len|longer than the maximum|exceeds? the maximum|maximum allowed|decrease the|maximum context|context length",
    )
)

NON_OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (r"^(?:throttling ?error|service ?unavailable)\b", r"rate limit", r"too many requests")
)


#: Statuses that mean "this request, as sent, will not pass" -- retrying it cannot help.
REFUSED_AS_SENT = frozenset({400, 404, 405, 422})


def is_context_overflow(message: str) -> bool:
    """Whether an error message means the prompt did not fit. One predicate for the
    HTTP path and the in-stream error envelope, so the two cannot disagree."""
    text = message or ""
    if any(p.search(text) for p in NON_OVERFLOW_PATTERNS):
        return False
    return any(p.search(text) for p in OVERFLOW_PATTERNS)


#: The window a refusal names, in the phrasings that state it. vLLM, SGLang and
#: OpenRouter say "maximum context length is N tokens"; Mistral "model with N maximum
#: context length"; Together "the model's context length (N)".
_WINDOW_STATED = (
    re.compile(r"maximum context length is ([\d,]+) tokens", re.IGNORECASE),
    re.compile(r"model with ([\d,]+) maximum context length", re.IGNORECASE),
    re.compile(r"context length (?:is only |of |\()([\d,]+)", re.IGNORECASE),
)
#: The prompt size a refusal states. vLLM splits what was asked for: "(96120 in the
#: messages, 4000 in the completion)"; tensorfold says "the rendered prompt has 31 tokens".
_PROMPT_STATED = (
    re.compile(r"\(([\d,]+) in the messages", re.IGNORECASE),
    re.compile(r"rendered prompt has ([\d,]+) tokens", re.IGNORECASE),
)


def stated_window(message: str) -> int | None:
    """The context window an overflow refusal states, when it states one."""
    for pattern in _WINDOW_STATED:
        match = pattern.search(message or "")
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def stated_prompt(message: str) -> int | None:
    """The prompt size an overflow refusal states, when it states one."""
    for pattern in _PROMPT_STATED:
        match = pattern.search(message or "")
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def _retry_after(headers: Mapping[str, str] | None) -> float | None:
    """Seconds the server asked us to wait, from `retry-after-ms` or `Retry-After`
    (seconds or an HTTP date). Garbage is None; a past date is 0."""
    if not headers:
        return None
    lowered = {k.lower(): v for k, v in headers.items()}
    if (ms := lowered.get("retry-after-ms")) is not None:
        try:
            return max(0.0, float(ms) / 1000.0)
        except ValueError:
            pass
    raw = lowered.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def classify_status(
    status_code: int,
    body: str,
    provider: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> LLMError:
    """Classify a non-2xx HTTP response from a chat-completions endpoint.

    ``headers`` carries `Retry-After` into the error, where the retry policy and the
    endpoint's cooldown honour it instead of guessing.
    """
    wait = _retry_after(headers)
    message = _extract_message(body)

    if status_code == 429:
        return LLMError(LLMErrorKind.RATE_LIMIT, message, provider, status_code, retry_after=wait)
    if status_code in (401, 403):
        return LLMError(LLMErrorKind.AUTH, message, provider, status_code)
    if status_code in (400, 413) and (is_context_overflow(message) or (status_code == 413 and not body.strip())):
        return LLMError(LLMErrorKind.CONTEXT_OVERFLOW, message, provider, status_code)
    if status_code >= 500:
        return LLMError(LLMErrorKind.PROVIDER_ERROR, message, provider, status_code, retry_after=wait)

    return LLMError(
        LLMErrorKind.PROVIDER_ERROR,
        f"HTTP {status_code}: {message}",
        provider,
        status_code,
        retry_after=wait,
        # The request is wrong, not the moment: the same body is refused the same way
        # on every attempt. Failover still applies -- another box may serve the model.
        retryable=False if status_code in REFUSED_AS_SENT else None,
    )


def classify_exception(exc: BaseException, provider: str | None = None) -> LLMError:
    """Classify a transport-level or runtime exception raised while streaming."""
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, asyncio.CancelledError):
        return LLMError(LLMErrorKind.CANCELLED, "request cancelled", provider, source=exc)
    if isinstance(exc, httpx.TimeoutException):
        return LLMError(LLMErrorKind.TIMEOUT, str(exc) or "request timed out", provider, source=exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status(
            exc.response.status_code, _safe_text(exc.response), provider, exc.response.headers
        )
    if isinstance(exc, httpx.TransportError):
        # Covers ConnectError, ReadError, RemoteProtocolError (mid-stream disconnect).
        return LLMError(
            LLMErrorKind.NETWORK, str(exc) or exc.__class__.__name__, provider, source=exc
        )
    if isinstance(exc, json.JSONDecodeError):
        return LLMError(
            LLMErrorKind.MALFORMED_RESPONSE, f"unparseable response: {exc}", provider, source=exc
        )
    return LLMError(
        LLMErrorKind.PROVIDER_ERROR, (str(exc) and f"{exc.__class__.__name__}: {exc}") or exc.__class__.__name__, provider, source=exc
    )


def classify_tool_exception(exc: BaseException) -> ToolError:
    """Wrap an unstructured exception escaping a tool into a ToolError.

    Tools are expected to raise ToolError themselves; this is the backstop so that a
    stray exception becomes a message the model can act on instead of killing the turn.
    """
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, asyncio.CancelledError):
        return ToolError(ToolErrorKind.CANCELLED, "tool execution was cancelled", source=exc)
    if isinstance(exc, FileNotFoundError):
        return ToolError(ToolErrorKind.NOT_FOUND, f"no such file: {exc.filename or exc}", source=exc)
    if isinstance(exc, IsADirectoryError):
        return ToolError(
            ToolErrorKind.INVALID_ARGS, f"path is a directory: {exc.filename or exc}", source=exc
        )
    if isinstance(exc, PermissionError):
        return ToolError(
            ToolErrorKind.PERMISSION_DENIED,
            f"permission denied: {exc.filename or exc}",
            source=exc,
        )
    if isinstance(exc, TimeoutError):
        return ToolError(ToolErrorKind.TIMEOUT, str(exc) or "operation timed out", source=exc)
    if isinstance(exc, NotImplementedError):
        return ToolError(ToolErrorKind.NOT_IMPLEMENTED, str(exc) or "not implemented", source=exc)
    # `str(exc) or name`: an exception with an empty message ("ProcessLookupError: ")
    # told the model nothing -- the siblings above already carry this fallback.
    detail = f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__
    return ToolError(ToolErrorKind.EXECUTION_ERROR, detail, source=exc)


def _extract_message(body: str) -> str:
    """Pull a human message out of an OpenAI-style error envelope, else return the body."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return body.strip()[:500]

    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"][:500]
        if isinstance(err, str):
            return err[:500]
        for key in ("message", "detail"):
            if isinstance(payload.get(key), str):
                return payload[key][:500]
    return body.strip()[:500]


def _safe_text(response: httpx.Response) -> str:
    try:
        return response.text
    except Exception:  # pragma: no cover - streaming response not read
        return ""
