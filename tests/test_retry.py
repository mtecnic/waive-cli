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
