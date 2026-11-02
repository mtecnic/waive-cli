"""Fallback chains with cooldown tracking (ARCH.md §1).

One rule dominates this module's design: **failover may only happen before the first
event of a turn has been yielded.** Once tokens have reached the caller, switching
endpoints would splice two different responses together. The previous implementation
of this project continued to the next endpoint mid-stream after partial output had
already been emitted, producing exactly that corruption.

``FallbackChain.stream`` therefore buffers only until the first event arrives, then
commits to whichever endpoint produced it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from ramp import telemetry
from ramp.error.retry import RetryPolicy
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import ChatRequest, Endpoint
from ramp.provider.stream import Completion, CompletionDone, StreamEvent
from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_COOLDOWN = 60.0
RATE_LIMIT_COOLDOWN = 120.0


@dataclass(slots=True)
class EndpointHealth:
    """Rolling health for one endpoint in the chain."""

    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_error: str | None = None
    total_failures: int = 0
    total_successes: int = 0

    def in_cooldown(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) < self.cooldown_until

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_error = None
        self.total_successes += 1

    def record_failure(self, error: LLMError, now: float | None = None) -> None:
        now = now if now is not None else time.monotonic()
        self.consecutive_failures += 1
        self.total_failures += 1
        self.last_error = str(error)

        if error.retry_after is not None:
            # The server said how long. Its number beats the guessed cooldown.
            self.cooldown_until = now + min(error.retry_after, 600.0)
            return
        base = RATE_LIMIT_COOLDOWN if error.kind is LLMErrorKind.RATE_LIMIT else DEFAULT_COOLDOWN
        # Back off further the longer an endpoint keeps failing, capped at 10 minutes.
        multiplier = min(2 ** (self.consecutive_failures - 1), 10)
        self.cooldown_until = now + min(base * multiplier, 600.0)


class FallbackChain:
    """Tries endpoints in order, skipping those in cooldown."""

    def __init__(
        self,
        endpoints: list[Endpoint],
        models: dict[str, str] | None = None,
        health: dict[str, EndpointHealth] | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        """``models`` maps endpoint name to the model id that endpoint actually serves.

        Without it every endpoint in the chain was sent the *primary's* model id, because
        `chain_for` kept only the provider half of each configured ref. A machine
        configured `fallback_chain: [lan2/qwen3.6-27b]` asked lan2 for the 27B that only
        lan serves. Endpoints absent from the map keep the request's own model, which is
        the old behaviour and what every test that predates this expects.

        ``health`` is shared, and passing it is the difference between cooldown working
        and cooldown being decoration. `ProviderRegistry.chain_for` builds a fresh chain
        for *every request*, so a per-chain health map was discarded before the endpoint
        it had just marked down could ever be skipped -- the backoff multiplier, the
        rate-limit cooldown and the recorded failure counts all reset between one
        request and the next. Owned by the registry, it survives, and a role that fails
        over stays failed over until the cooldown expires.
        """
        if not endpoints:
            raise ValueError("a fallback chain needs at least one endpoint")
        self._endpoints = list(endpoints)
        self._models = dict(models or {})
        #: How many times the whole chain is tried before giving up. See `stream`.
        self.retry = retry or RetryPolicy()
        self._health: dict[str, EndpointHealth] = (
            health if health is not None else {e.name: EndpointHealth() for e in endpoints}
        )

    def _aim(self, request: ChatRequest, endpoint: Endpoint) -> None:
        """Point the request at whatever model this endpoint serves."""
        model = self._models.get(endpoint.name)
        if model is not None:
            request.model = model

    @property
    def endpoints(self) -> list[Endpoint]:
        return list(self._endpoints)

    def health_for(self, name: str) -> EndpointHealth:
        return self._health.setdefault(name, EndpointHealth())

    def available(self, now: float | None = None) -> list[Endpoint]:
        """Endpoints not currently in cooldown, in configured order."""
        return [e for e in self._endpoints if not self.health_for(e.name).in_cooldown(now)]

    def _candidates(self) -> list[Endpoint]:
        """Available endpoints, or all of them if everything is cooling down.

        Refusing to try anything because every endpoint is in cooldown would turn a
        transient outage into a hard failure, so cooldown is advisory once exhausted.
        """
        available = self.available()
        if available:
            return available
        log.warning("all endpoints are in cooldown; retrying the full chain anyway")
        return list(self._endpoints)

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        """Stream a turn, failing over only before the first event is emitted.

        Failover is the first answer; retrying is the second. Trying the next endpoint
        costs nothing and usually works, so a rate-limited primary must not make the
        caller wait. Only when *every* endpoint has refused, and at least one refused for
        a reason that might pass, is it worth backing off and going round again.

        On a single-endpoint machine -- the ordinary local setup -- that second pass is
        the only retry there is. Without it `RATE_LIMIT`, `NETWORK` and `TIMEOUT` were
        classified as retryable, logged as retryable, and then ended the turn, because
        `RetryPolicy` was written, tested and called from nowhere.

        Retrying is safe for the same reason failover is: it happens only when nothing
        has been yielded. Once `served` is set the error is raised and never retried --
        splicing a second attempt onto delivered output is the bug `RetryPolicy`'s
        factory signature exists to prevent.
        """
        errors: list[tuple[str, LLMError]] = []

        for attempt in range(max(1, self.retry.max_attempts)):
            if attempt:
                delay = self._delay_after(errors, attempt - 1)
                log.warning(
                    "every endpoint failed; retrying the chain in %.1fs (attempt %d of %d)%s",
                    delay, attempt + 1, self.retry.max_attempts,
                    " as the server asked" if _told(errors) is not None else "",
                )
                await _sleep(delay)

            errors = []
            served = [False]
            async for event in self._attempt(request, errors, served):
                yield event
            if served[0]:
                return
            if not any(exc.is_retryable for _, exc in errors):
                break

        raise _combined_error(errors)

    def _delay_after(self, errors: list[tuple[str, LLMError]], attempt: int) -> float:
        """The server's number when it gave one -- verbatim, capped by the policy,
        which raises past the cap -- else the policy's own backoff."""
        told = _told(errors)
        if told is not None:
            delay = self.retry.server_delay(told)
            if delay is not None:
                return delay
        return self.retry.delay_for(attempt)

    async def _attempt(
        self,
        request: ChatRequest,
        errors: list[tuple[str, LLMError]],
        served: list[bool],
    ) -> AsyncIterator[StreamEvent]:
        """One pass over the chain, recording failures instead of raising them.

        Sets ``served[0]`` when an endpoint completed, so the caller can tell "nothing
        worked" from "it worked and produced no events".
        """
        for endpoint in self._candidates():
            health = self.health_for(endpoint.name)
            committed = False
            self._aim(request, endpoint)

            async with telemetry.span(
                "provider.request",
                session=request.session_id,
                endpoint=endpoint.name,
                model=request.model,
            ) as span:
                try:
                    async for event in endpoint.stream_chat(request):
                        committed = True
                        if isinstance(event, CompletionDone):
                            # Success is a finished answer, not a first token: crediting
                            # the first token reset the failure count of an endpoint that
                            # kept dying mid-stream, so its cooldown never grew.
                            health.record_success()
                            _note_completion(span, event.completion)
                            # `_aim` has already pointed `request.model` at what this
                            # endpoint serves, so the pair is the true provenance even
                            # after a failover; the caller's resolved ref is only who it
                            # *asked*. Short name, because that is what refs carry --
                            # vLLM ids are filesystem paths.
                            event.completion.served_by = (
                                f"{endpoint.name}/{request.model.rsplit('/', 1)[-1]}"
                            )
                        yield event
                    served[0] = True
                    return

                except LLMError as exc:
                    if committed:
                        # Output already reached the caller. Failing over now would splice
                        # two responses; surface the error and let the loop retry cleanly.
                        health.record_failure(exc)
                        span.fail(exc.kind.value)
                        span.set(after_output=True)
                        log.warning(
                            "%s failed mid-stream after emitting output; not failing over: %s",
                            endpoint.name,
                            exc,
                        )
                        raise

                    health.record_failure(exc)
                    errors.append((endpoint.name, exc))
                    span.fail(exc.kind.value)
                    span.set(failover=exc.should_failover)
                    log.warning("%s failed before any output (%s); trying next", endpoint.name, exc)

                    if not exc.should_failover:
                        raise

    async def complete(self, request: ChatRequest):  # type: ignore[no-untyped-def]
        """Non-streaming variant with the same failover semantics."""
        async for event in self.stream(request):
            if isinstance(event, CompletionDone):
                return event.completion
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "chain produced no completion")


#: Seam for tests: recorded, never slept, so a retry test reads no clock.
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _told(errors: list[tuple[str, LLMError]]) -> LLMError | None:
    """The error carrying the longest server-requested wait, if any did."""
    with_wait = [e for _, e in errors if e.retry_after is not None]
    if not with_wait:
        return None
    return max(with_wait, key=lambda e: e.retry_after or 0.0)


def _combined_error(errors: list[tuple[str, LLMError]]) -> LLMError:
    if not errors:
        return LLMError(LLMErrorKind.PROVIDER_ERROR, "no endpoints were available")
    if len(errors) == 1:
        return errors[0][1]

    summary = "; ".join(f"{name}: {err.detail}" for name, err in errors)
    # Retryable only if every endpoint failed for a retryable reason.
    kind = (
        errors[-1][1].kind
        if all(e.is_retryable for _, e in errors)
        else LLMErrorKind.PROVIDER_ERROR
    )
    told = _told(errors)
    return LLMError(
        kind,
        f"all {len(errors)} endpoints failed -- {summary}",
        retry_after=told.retry_after if told else None,
    )


def _note_completion(span: telemetry.Span, completion: Completion) -> None:
    usage = completion.usage
    span.set(
        finish_reason=completion.finish_reason,
        prompt_tokens=usage.prompt_tokens if usage else 0,
        completion_tokens=usage.completion_tokens if usage else 0,
        cache_read_tokens=usage.cache_read_tokens if usage else 0,
        cache_write_tokens=usage.cache_write_tokens if usage else 0,
    )
