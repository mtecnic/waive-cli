"""Behavioural tests for error classification and retry.

The retry test is the important one: it pins the contract that made the previous
attempt's retry path corrupt streams -- a retried attempt must be built fresh, never
reuse accumulated state from the failed one.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from ramp.error.classifier import classify_exception, classify_status, classify_tool_exception
from ramp.error.retry import RetryPolicy
from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind


class TestClassifyStatus:
    def test_429_is_rate_limit_and_retryable(self) -> None:
        err = classify_status(429, '{"error": {"message": "slow down"}}', "lan")
        assert err.kind is LLMErrorKind.RATE_LIMIT
        assert err.is_retryable
        assert err.should_failover
        assert err.detail == "slow down"

    def test_401_is_auth_and_not_retryable(self) -> None:
        err = classify_status(401, "nope")
        assert err.kind is LLMErrorKind.AUTH
        assert not err.is_retryable
        assert err.should_failover, "a bad key on one endpoint should try the next"

    def test_500_is_provider_error_and_retryable(self) -> None:
        assert classify_status(500, "boom").kind is LLMErrorKind.PROVIDER_ERROR
        assert classify_status(503, "boom").is_retryable

    @pytest.mark.parametrize(
        "body",
        [
            '{"error":{"message":"This model\'s maximum context length is 4096 tokens"}}',
            '{"error":{"message":"Requested tokens exceed the maximum allowed"}}',
            '{"object":"error","message":"the input is longer than the maximum length"}',
        ],
    )
    def test_400_context_overflow_is_detected_across_provider_phrasings(self, body: str) -> None:
        """vLLM, llama.cpp and OpenAI all word this differently and all use HTTP 400."""
        err = classify_status(400, body)
        assert err.kind is LLMErrorKind.CONTEXT_OVERFLOW
        assert not err.is_retryable, "retrying an oversized prompt just fails again"
        assert not err.should_failover, "another endpoint will not have more room"

    def test_400_without_overflow_marker_is_a_plain_provider_error(self) -> None:
        err = classify_status(400, '{"error":{"message":"bad tool schema"}}')
        assert err.kind is LLMErrorKind.PROVIDER_ERROR

    def test_non_json_body_survives(self) -> None:
        err = classify_status(500, "<html>502 Bad Gateway</html>")
        assert "502" in err.detail


class TestClassifyException:
    def test_timeout(self) -> None:
        err = classify_exception(httpx.ReadTimeout("timed out"), "lan")
        assert err.kind is LLMErrorKind.TIMEOUT
        assert err.is_retryable

    def test_mid_stream_disconnect_is_network(self) -> None:
        """RemoteProtocolError is what a killed vLLM process looks like mid-stream."""
        err = classify_exception(httpx.RemoteProtocolError("peer closed connection"))
        assert err.kind is LLMErrorKind.NETWORK
        assert err.is_retryable

    def test_connect_error_is_network(self) -> None:
        assert classify_exception(httpx.ConnectError("refused")).kind is LLMErrorKind.NETWORK

    def test_cancellation_is_not_retryable(self) -> None:
        err = classify_exception(asyncio.CancelledError())
        assert err.kind is LLMErrorKind.CANCELLED
        assert not err.is_retryable

    def test_json_decode_error_is_malformed_response(self) -> None:
        try:
            json.loads("{oops")
        except json.JSONDecodeError as exc:
            err = classify_exception(exc)
        assert err.kind is LLMErrorKind.MALFORMED_RESPONSE

    def test_existing_llm_error_passes_through_unchanged(self) -> None:
        original = LLMError(LLMErrorKind.AUTH, "bad key")
        assert classify_exception(original) is original


class TestClassifyToolException:
    def test_file_not_found_maps_to_not_found(self) -> None:
        err = classify_tool_exception(FileNotFoundError(2, "No such file", "/nope"))
        assert err.kind is ToolErrorKind.NOT_FOUND
        assert "/nope" in err.detail

    def test_permission_error_maps_to_permission_denied(self) -> None:
        err = classify_tool_exception(PermissionError(13, "Denied", "/etc/shadow"))
        assert err.kind is ToolErrorKind.PERMISSION_DENIED

    def test_unknown_exception_becomes_execution_error_not_a_crash(self) -> None:
        err = classify_tool_exception(ValueError("weird"))
        assert err.kind is ToolErrorKind.EXECUTION_ERROR
        assert "ValueError" in err.detail

    def test_existing_tool_error_passes_through(self) -> None:
        original = ToolError(ToolErrorKind.INVALID_ARGS, "bad path")
        assert classify_tool_exception(original) is original

    def test_model_facing_text_includes_kind(self) -> None:
        err = ToolError(ToolErrorKind.NOT_FOUND, "no such file: /x")
        assert err.to_model_text() == "[not_found] no such file: /x"


class TestRetryPolicy:
    async def test_succeeds_without_retrying(self) -> None:
        calls = 0

        async def attempt() -> str:
            nonlocal calls
            calls += 1
            return "ok"

        assert await RetryPolicy().execute(attempt) == "ok"
        assert calls == 1

    async def test_retries_then_succeeds(self) -> None:
        calls = 0

        async def attempt() -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise LLMError(LLMErrorKind.NETWORK, "flaky")
            return "ok"

        policy = RetryPolicy(max_attempts=3, base_delay=0.0, jitter=False)
        assert await policy.execute(attempt) == "ok"
        assert calls == 3

    async def test_non_retryable_raises_immediately(self) -> None:
        calls = 0

        async def attempt() -> str:
            nonlocal calls
            calls += 1
            raise LLMError(LLMErrorKind.AUTH, "bad key")

        with pytest.raises(LLMError):
            await RetryPolicy(max_attempts=5, base_delay=0.0).execute(attempt)
        assert calls == 1, "auth failures must not be retried"

    async def test_exhausts_and_reraises_last_error(self) -> None:
        async def attempt() -> str:
            raise LLMError(LLMErrorKind.TIMEOUT, "still slow")

        with pytest.raises(LLMError) as caught:
            await RetryPolicy(max_attempts=2, base_delay=0.0, jitter=False).execute(attempt)
        assert caught.value.kind is LLMErrorKind.TIMEOUT

    async def test_each_attempt_gets_fresh_state(self) -> None:
        """The contract that prevents the previous implementation's stream corruption.

        execute() takes a factory, so a retried attempt cannot append to the buffer
        the failed attempt was filling.
        """
        buffers: list[list[str]] = []
        attempts = 0

        async def factory() -> str:
            nonlocal attempts
            attempts += 1
            buffer: list[str] = []
            buffers.append(buffer)
            buffer.append("chunk")
            if attempts < 2:
                raise LLMError(LLMErrorKind.NETWORK, "dropped")
            return "".join(buffer)

        result = await RetryPolicy(max_attempts=3, base_delay=0.0, jitter=False).execute(factory)

        assert result == "chunk", "the retry must not carry the first attempt's output"
        assert len(buffers) == 2
        assert all(b == ["chunk"] for b in buffers)

    def test_backoff_grows_and_is_capped(self) -> None:
        policy = RetryPolicy(base_delay=1.0, max_delay=10.0, jitter=False)
        assert policy.delay_for(0) == 1.0
        assert policy.delay_for(1) == 2.0
        assert policy.delay_for(2) == 4.0
        assert policy.delay_for(10) == 10.0




class TestTheGateThatWouldHaveCaughtThis:
    """`deadcode.py` finds symbols nothing *references*, which is not the same as nothing
    *calling* them. `RetryPolicy` was imported and re-exported, so it read as live while
    `execute` was invoked from nowhere; `Escalator` was constructed at four sites and
    `ask` was never called; `prune_inbox` was documented as running and was not."""

    def test_the_package_has_no_wired_but_uncalled_methods(self) -> None:
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [sys.executable, str(root / "scripts" / "uncalled.py")],
            capture_output=True, text=True, cwd=root, check=False,
        )
        assert result.returncode == 0, result.stdout

    def test_an_uncalled_method_is_reported(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from uncalled import _methods, _used

        (tmp_path / "a.py").write_text(
            "class Thing:\n"
            "    def wired_but_never_called(self):\n"
            "        return 1\n"
            "    def used(self):\n"
            "        return 2\n",
            encoding="utf-8",
        )
        (tmp_path / "b.py").write_text(
            "def caller(t):\n    return t.used()\n", encoding="utf-8"
        )
        paths = [tmp_path / "a.py", tmp_path / "b.py"]
        defined, used = _methods(paths), _used(paths)

        assert "wired_but_never_called" in defined
        assert "wired_but_never_called" not in used
        assert "used" in used

    def test_a_framework_dispatched_name_is_not_reported(self) -> None:
        """Textual names `action_undo` in a BINDINGS tuple and finds `on_resize` by
        event type, so neither appears in call position anywhere."""
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from uncalled import _interesting

        assert not _interesting("action_undo")
        assert not _interesting("on_resize")
        assert not _interesting("watch_highlighted")
        assert _interesting("prune_inbox")

    def test_every_allowed_entry_states_a_reason(self) -> None:
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from uncalled import ALLOWED

        assert all(reason.strip() for reason in ALLOWED.values())
