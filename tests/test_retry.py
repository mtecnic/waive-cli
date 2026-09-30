"""Retryable errors are now retried.

`error/retry.py` was written, tested and imported by nothing. `RATE_LIMIT`, `NETWORK` and
`TIMEOUT` were classified as retryable, logged as retryable, and then ended the turn --
which on a single-endpoint machine, the ordinary local setup, is every transient hiccup.
"""

from __future__ import annotations

import pytest

from ramp.error.retry import RetryPolicy
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import ChatRequest, Endpoint
from ramp.provider.fallback import FallbackChain
from ramp.provider.stream import Completion, CompletionDone, TextDelta


class Flaky(Endpoint):
    """Fails `failures` times with `kind`, then succeeds."""

    def __init__(self, name: str, failures: int, kind: LLMErrorKind) -> None:
        super().__init__(name, f"http://{name}.invalid")
        self.failures = failures
        self.kind = kind
        self.attempts = 0

    async def stream_chat(self, request: ChatRequest):  # type: ignore[no-untyped-def]
        self.attempts += 1
        if self.attempts <= self.failures:
            raise LLMError(self.kind, f"{self.name} is having a moment", self.name)
        yield TextDelta("ok")
        yield CompletionDone(Completion(text="ok"))


def instant() -> RetryPolicy:
    """Same policy, no waiting -- the delays are RetryPolicy's own tested behaviour."""
    return RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0, jitter=False)


async def drain(chain: FallbackChain) -> str:
    text = ""
    async for event in chain.stream(ChatRequest(model="m", messages=[])):
        if isinstance(event, TextDelta):
            text += event.text
    return text


class TestASingleEndpointGetsAnotherChance:
    async def test_a_transient_failure_no_longer_ends_the_turn(self) -> None:
        endpoint = Flaky("solo", failures=2, kind=LLMErrorKind.RATE_LIMIT)
        chain = FallbackChain([endpoint], retry=instant())

        assert await drain(chain) == "ok"
        assert endpoint.attempts == 3

    async def test_a_terminal_failure_is_not_retried(self) -> None:
        """Retrying something that cannot succeed just delays the error."""
        endpoint = Flaky("solo", failures=99, kind=LLMErrorKind.AUTH)
        chain = FallbackChain([endpoint], retry=instant())

        with pytest.raises(LLMError):
            await drain(chain)
        assert endpoint.attempts == 1, "an auth failure is not worth a second attempt"

    async def test_attempts_are_bounded(self) -> None:
        endpoint = Flaky("solo", failures=99, kind=LLMErrorKind.NETWORK)
        chain = FallbackChain([endpoint], retry=instant())

        with pytest.raises(LLMError):
            await drain(chain)
        assert endpoint.attempts == 3

    async def test_one_attempt_disables_retrying(self) -> None:
        endpoint = Flaky("solo", failures=1, kind=LLMErrorKind.NETWORK)
        chain = FallbackChain(
            [endpoint], retry=RetryPolicy(max_attempts=1, base_delay=0.0)
        )

        with pytest.raises(LLMError):
            await drain(chain)
        assert endpoint.attempts == 1


class TestFailoverStillComesFirst:
    async def test_a_healthy_second_endpoint_is_used_before_any_waiting(self) -> None:
        """Trying the next box costs nothing; making the caller wait costs a second."""
        first = Flaky("first", failures=99, kind=LLMErrorKind.RATE_LIMIT)
        second = Flaky("second", failures=0, kind=LLMErrorKind.RATE_LIMIT)
        chain = FallbackChain([first, second], retry=instant())

        assert await drain(chain) == "ok"
        assert first.attempts == 1, "no retry while another endpoint is untried"
        assert second.attempts == 1

    async def test_the_whole_chain_is_retried_only_after_all_of_it_failed(self) -> None:
        first = Flaky("first", failures=2, kind=LLMErrorKind.NETWORK)
        second = Flaky("second", failures=2, kind=LLMErrorKind.NETWORK)
        chain = FallbackChain([first, second], retry=instant())

        assert await drain(chain) == "ok"
        assert first.attempts == 3 and second.attempts == 2, (
            "each pass tries first then second; the third pass succeeds on first"
        )


class TestOutputIsNeverSpliced:
    async def test_a_failure_after_output_is_not_retried(self) -> None:
        """The bug RetryPolicy's factory signature exists to prevent: a second attempt
        appending to the first one's partial text."""

        class BreaksMidStream(Endpoint):
            def __init__(self) -> None:
                super().__init__("mid", "http://mid.invalid")
                self.attempts = 0

            async def stream_chat(self, request):  # type: ignore[no-untyped-def]
                self.attempts += 1
                yield TextDelta("half a sentence")
                raise LLMError(LLMErrorKind.NETWORK, "dropped", "mid")

        endpoint = BreaksMidStream()
        chain = FallbackChain([endpoint], retry=instant())

        text = ""
        with pytest.raises(LLMError):
            async for event in chain.stream(ChatRequest(model="m", messages=[])):
                if isinstance(event, TextDelta):
                    text += event.text

        assert endpoint.attempts == 1
        assert text == "half a sentence", "the delivered text must not be duplicated"


class TestTheServerSaysHowLong:
    """`Retry-After` is honoured instead of the policy's own backoff, and an
    endpoint's cooldown takes the server's number too."""

    @staticmethod
    def endpoint(*bodies):  # type: ignore[no-untyped-def]
        import httpx

        from tests.scripted import ScriptedProvider

        provider = ScriptedProvider(*bodies)
        client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
        return Endpoint("lan", "http://lan.invalid", client=client), provider

    async def test_retry_after_is_honoured_instead_of_backoff(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from ramp.provider import fallback as fb
        from tests.scripted import refusal, text_turn

        slept: list[float] = []

        async def record(delay: float) -> None:
            slept.append(delay)

        monkeypatch.setattr(fb, "_sleep", record)
        ep, provider = self.endpoint(refusal(429, "slow", **{"Retry-After": "0"}), text_turn("ok"))
        chain = FallbackChain([ep], retry=RetryPolicy(max_attempts=3, base_delay=5.0, jitter=False))
        assert await drain(chain) == "ok"
        assert slept == [0.0] and provider.turns == 2

    async def test_retry_after_ms_is_honoured(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from ramp.provider import fallback as fb
        from tests.scripted import refusal, text_turn

        slept: list[float] = []

        async def record(delay: float) -> None:
            slept.append(delay)

        monkeypatch.setattr(fb, "_sleep", record)
        ep, _ = self.endpoint(refusal(503, "busy", **{"retry-after-ms": "250"}), text_turn("ok"))
        chain = FallbackChain([ep], retry=RetryPolicy(max_attempts=2, base_delay=5.0, jitter=False))
        assert await drain(chain) == "ok"
        assert slept == [0.25]

    async def test_a_delay_past_the_cap_is_refused_without_waiting(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from ramp.provider import fallback as fb
        from tests.scripted import refusal, text_turn

        slept: list[float] = []

        async def record(delay: float) -> None:
            slept.append(delay)

        monkeypatch.setattr(fb, "_sleep", record)
        ep, provider = self.endpoint(refusal(429, "later", **{"Retry-After": "120"}), text_turn("ok"))
        chain = FallbackChain([ep], retry=RetryPolicy(max_attempts=3, base_delay=0.0, jitter=False, max_server_delay=60.0))
        with pytest.raises(LLMError, match="120s"):
            await drain(chain)
        assert slept == [] and provider.turns == 1

    def test_health_cooldown_takes_the_servers_number(self) -> None:
        from ramp.provider.fallback import EndpointHealth

        health = EndpointHealth()
        health.record_failure(LLMError(LLMErrorKind.RATE_LIMIT, "x", retry_after=7.0), now=100.0)
        assert health.cooldown_until == 107.0
        guessed = EndpointHealth()
        guessed.record_failure(LLMError(LLMErrorKind.RATE_LIMIT, "x"), now=100.0)
        assert guessed.cooldown_until > 107.0

    def test_a_combined_error_keeps_the_longest_retry_after(self) -> None:
        from ramp.provider.fallback import _combined_error

        combined = _combined_error([
            ("a", LLMError(LLMErrorKind.RATE_LIMIT, "x", retry_after=3.0)),
            ("b", LLMError(LLMErrorKind.RATE_LIMIT, "y", retry_after=5.0)),
        ])
        assert combined.retry_after == 5.0


class TestARequestRefusedAsSentIsNotRetried:
    """A 400 or 404 that is not an overflow is the same request refused the same way on
    every attempt. It was a retryable provider error, so a vLLM started without its
    tool-calling flags answered three times, with backoff, before anyone saw why."""

    async def test_a_400_is_tried_once_and_says_why(self) -> None:
        import httpx

        calls: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            return httpx.Response(400, json={"error": {"message": (
                '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'
            )}})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        endpoint = Endpoint("lan", "http://gpubox:8000", client=client)
        with pytest.raises(LLMError) as raised:
            await drain(FallbackChain([endpoint], retry=instant()))
        await endpoint.aclose()
        assert len(calls) == 1
        assert "--enable-auto-tool-choice" in str(raised.value)

    def test_the_classification(self) -> None:
        from ramp.error.classifier import classify_status

        for status in (400, 404, 405, 422):
            error = classify_status(status, '{"error": {"message": "no"}}')
            assert not error.is_retryable and error.should_failover, status
        assert classify_status(500, "boom").is_retryable
        assert classify_status(408, "slow").is_retryable
        overflow = classify_status(400, "maximum context length is 65536 tokens")
        assert overflow.kind is LLMErrorKind.CONTEXT_OVERFLOW
