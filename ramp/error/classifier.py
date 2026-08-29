"""Map raw exceptions and HTTP responses onto structured error kinds.

This is the only place that knows about httpx types or status codes. Everything
downstream reasons about ``LLMErrorKind`` / ``ToolErrorKind``.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind

# Substrings that providers use to signal a context-length problem. Checked
# case-insensitively against the response body; vLLM, llama.cpp and OpenAI all
# phrase this differently and none of them use a distinct status code.
_CONTEXT_OVERFLOW_MARKERS = (
    "context length",
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "reduce the length",
    "longer than the maximum",
    "exceed the maximum",  # also matches "exceeds the maximum"
    "maximum allowed",
    "max_model_len",
    "decrease the",
)


def classify_status(status_code: int, body: str, provider: str | None = None) -> LLMError:
    """Classify a non-2xx HTTP response from a chat-completions endpoint."""
    lowered = body.lower()

    if status_code == 429:
        return LLMError(LLMErrorKind.RATE_LIMIT, _extract_message(body), provider, status_code)
    if status_code in (401, 403):
        return LLMError(LLMErrorKind.AUTH, _extract_message(body), provider, status_code)
    if status_code == 400 and any(m in lowered for m in _CONTEXT_OVERFLOW_MARKERS):
        return LLMError(
            LLMErrorKind.CONTEXT_OVERFLOW, _extract_message(body), provider, status_code
        )
    if status_code >= 500:
        return LLMError(LLMErrorKind.PROVIDER_ERROR, _extract_message(body), provider, status_code)

    return LLMError(
        LLMErrorKind.PROVIDER_ERROR,
        f"HTTP {status_code}: {_extract_message(body)}",
        provider,
        status_code,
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
        return classify_status(exc.response.status_code, _safe_text(exc.response), provider)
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
