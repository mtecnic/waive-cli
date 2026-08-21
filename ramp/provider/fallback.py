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

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import ChatRequest, Endpoint
from ramp.provider.stream import StreamEvent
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
        """Stream a turn, failing over only before the first event is emitted."""
        errors: list[tuple[str, LLMError]] = []

        for endpoint in self._candidates():
            health = self.health_for(endpoint.name)
            committed = False
            self._aim(request, endpoint)

            try:
                async for event in endpoint.stream_chat(request):
                    if not committed:
                        committed = True
                        health.record_success()
                    yield event
                return

            except LLMError as exc:
                if committed:
                    # Output already reached the caller. Failing over now would splice
                    # two responses; surface the error and let the loop retry cleanly.
                    health.record_failure(exc)
                    log.warning(
                        "%s failed mid-stream after emitting output; not failing over: %s",
                        endpoint.name,
                        exc,
                    )
                    raise

                health.record_failure(exc)
                errors.append((endpoint.name, exc))
                log.warning("%s failed before any output (%s); trying next", endpoint.name, exc)

                if not exc.should_failover:
                    raise

        raise _combined_error(errors)

    async def complete(self, request: ChatRequest):  # type: ignore[no-untyped-def]
        """Non-streaming variant with the same failover semantics."""
        from ramp.provider.stream import CompletionDone

        async for event in self.stream(request):
            if isinstance(event, CompletionDone):
                return event.completion
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "chain produced no completion")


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
    return LLMError(kind, f"all {len(errors)} endpoints failed -- {summary}")
