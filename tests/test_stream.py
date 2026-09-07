"""Stream parser tests, driven by recorded SSE bytes.

Every fixture in tests/fixtures/sse/ is real vLLM output or a mutation of it. The
tests run the actual parser over the actual wire format -- the thing the previous
implementation of this project never did, and the reason it shipped three independent
streaming bugs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.stream import (
    CompletionDone,
    ReasoningDelta,
    TextDelta,
    ToolCallStarted,
    assemble_from_lines,
    parse_sse,
)

FIXTURES = Path(__file__).parent / "fixtures" / "sse"


def load(name: str) -> list[str]:
    return (FIXTURES / f"{name}.sse").read_text(encoding="utf-8").splitlines()


async def aiter(lines: list[str]) -> AsyncIterator[str]:
    for line in lines:
        yield line


class TestRecordedRealTraffic:
    """Fixtures captured verbatim from vLLM 0.27.1 running Qwen3.8-27B."""

    def test_text_only(self) -> None:
        result = assemble_from_lines(load("text_only"))
        assert "hello world" in result.text.lower()
        assert result.tool_calls == []
        assert result.finish_reason == "stop"
        assert not result.truncated

    def test_single_tool_call(self) -> None:
        result = assemble_from_lines(load("single_tool_call"))
        assert result.finish_reason == "tool_calls"
        assert len(result.tool_calls) == 1

        call = result.tool_calls[0]
        assert call.ok, call.error
        assert call.name == "read_file"
        assert call.arguments == {"path": "/etc/hostname"}
        assert call.id.startswith("chatcmpl-tool-")

    def test_parallel_tool_calls_both_survive(self) -> None:
        """The exact case a `first = tool_calls[0]` parser silently drops."""
        result = assemble_from_lines(load("parallel_tool_calls"))

        assert len(result.tool_calls) == 2, "both parallel calls must be assembled"
        names = [c.name for c in result.tool_calls]
        assert names == ["read_file", "list_dir"]
        assert all(c.ok for c in result.tool_calls)
        assert result.tool_calls[0].arguments == {"path": "/etc/hostname"}
        assert result.tool_calls[1].arguments == {"path": "/tmp"}

        ids = {c.id for c in result.tool_calls}
        assert len(ids) == 2, "distinct calls must not collide on id"

    def test_fragmented_arguments_are_concatenated_in_order(self) -> None:
        """Arguments arrive as {"path": " / /etc/ / hostname / "} across four chunks."""
        result = assemble_from_lines(load("parallel_tool_calls"))
        assert result.tool_calls[0].raw_arguments == '{"path": "/etc/hostname"}'

    def test_reasoning_is_captured_and_kept_out_of_text(self) -> None:
        """delta.reasoning, not delta.reasoning_content -- a content-only parser sees nothing."""
        result = assemble_from_lines(load("reasoning_then_text"))
        assert result.reasoning.strip(), "reasoning stream must be captured"
        assert "391" in (result.text + result.reasoning)
        assert result.reasoning not in result.text

    def test_truncation_during_reasoning_sets_finish_length(self) -> None:
        result = assemble_from_lines(load("truncated_by_max_tokens"))
        assert result.finish_reason == "length"
        assert result.truncated


class TestAdversarial:
    def test_truncated_tool_args_error_rather_than_empty_dict(self) -> None:
        """The single most dangerous bug class: executing a tool with silently emptied args."""
        result = assemble_from_lines(load("truncated_tool_args"))

        assert result.truncated
        assert len(result.tool_calls) == 1
        call = result.tool_calls[0]

        assert not call.ok, "truncated arguments must not parse as valid"
        assert call.arguments == {}
        assert call.error is not None
        assert "cut off" in call.error.detail
        assert call.raw_arguments == '{"path": "/very/long/'

    def test_malformed_args_tell_the_model_to_reissue(self) -> None:
        result = assemble_from_lines(load("malformed_tool_args"))
        call = result.tool_calls[0]

        assert not call.ok
        assert call.error is not None
        assert "not valid JSON" in call.error.detail
        assert "reissue" in call.error.detail
        assert not result.truncated, "this one completed; it is malformed, not cut off"

    def test_two_calls_in_one_chunk_both_survive(self) -> None:
        """A single delta array carrying both calls -- index, not array position, is the key."""
        result = assemble_from_lines(load("two_calls_one_chunk"))

        assert len(result.tool_calls) == 2
        assert [c.name for c in result.tool_calls] == ["read_file", "list_dir"]
        assert result.tool_calls[1].arguments == {"path": "/tmp"}

    def test_empty_args_is_a_valid_no_argument_call(self) -> None:
        result = assemble_from_lines(load("empty_tool_args"))
        call = result.tool_calls[0]

        assert call.ok, "a no-argument tool is legitimate"
        assert call.arguments == {}
        assert call.name == "list_todos"

    def test_reasoning_text_and_tool_in_one_turn(self) -> None:
        result = assemble_from_lines(load("reasoning_text_and_tool"))

        assert result.reasoning == "The user wants the hostname."
        assert result.text == "Let me check that file."
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].arguments == {"path": "/etc/hostname"}

    def test_unparseable_line_is_skipped_not_fatal(self) -> None:
        result = assemble_from_lines(load("unparseable_line"))
        assert result.text == "before after", "surrounding stream must still parse"
        assert result.finish_reason == "stop"

    def test_late_tool_name_still_assembles(self) -> None:
        """id, then args, then name, then more args -- all legal per the delta protocol."""
        result = assemble_from_lines(load("late_tool_name"))
        call = result.tool_calls[0]

        assert call.ok, call.error
        assert call.name == "read_file"
        assert call.arguments == {"path": "/etc/hostname"}

    def test_usage_arrives_in_final_chunk_with_empty_choices(self) -> None:
        result = assemble_from_lines(load("usage_final_chunk"))

        assert result.usage is not None
        assert result.usage.prompt_tokens == 377
        assert result.usage.total_tokens == 463
        assert result.text == "hi"

    async def test_error_event_raises_structured_error(self) -> None:
        with pytest.raises(LLMError) as caught:
            async for _ in parse_sse(aiter(load("error_event"))):
                pass
        assert "engine died" in caught.value.detail

    async def test_mid_stream_disconnect_is_an_error_not_a_silent_truncation(self) -> None:
        """No finish_reason and no [DONE] means the connection dropped."""
        with pytest.raises(LLMError) as caught:
            async for _ in parse_sse(aiter(load("mid_stream_disconnect"))):
                pass

        assert caught.value.kind is LLMErrorKind.NETWORK
        assert caught.value.is_retryable

    async def test_disconnect_can_be_tolerated_when_asked(self) -> None:
        events = [
            e
            async for e in parse_sse(
                aiter(load("mid_stream_disconnect")), require_terminal=False
            )
        ]
        done = events[-1]
        assert isinstance(done, CompletionDone)
        assert done.completion.tool_calls[0].error is not None


class TestStreamingEvents:
    async def test_events_arrive_in_order_with_one_terminal(self) -> None:
        events = [e async for e in parse_sse(aiter(load("reasoning_text_and_tool")))]

        assert isinstance(events[-1], CompletionDone)
        assert sum(isinstance(e, CompletionDone) for e in events) == 1

        kinds = [type(e).__name__ for e in events]
        assert kinds.index("ReasoningDelta") < kinds.index("TextDelta")
        assert kinds.index("TextDelta") < kinds.index("ToolCallStarted")

    async def test_tool_call_announced_once_when_name_first_known(self) -> None:
        events = [e async for e in parse_sse(aiter(load("parallel_tool_calls")))]
        started = [e for e in events if isinstance(e, ToolCallStarted)]

        assert len(started) == 2, "one announcement per call, not per argument fragment"
        assert [s.name for s in started] == ["read_file", "list_dir"]
        assert [s.index for s in started] == [0, 1]

    async def test_deltas_reconstruct_the_final_text(self) -> None:
        events = [e async for e in parse_sse(aiter(load("text_only")))]
        streamed = "".join(e.text for e in events if isinstance(e, TextDelta))
        final = next(e for e in events if isinstance(e, CompletionDone)).completion

        assert streamed == final.text, "incremental render must match the assembled result"

    async def test_reasoning_deltas_reconstruct_final_reasoning(self) -> None:
        events = [e async for e in parse_sse(aiter(load("reasoning_then_text")))]
        streamed = "".join(e.text for e in events if isinstance(e, ReasoningDelta))
        final = next(e for e in events if isinstance(e, CompletionDone)).completion

        assert streamed == final.reasoning


class TestThinkTagStripping:
    """Models served without a reasoning parser emit <think> inline in content."""

    def _lines(self, *contents: str) -> list[str]:
        import json

        out = []
        for content in contents:
            out.append(
                "data: "
                + json.dumps(
                    {"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}
                )
            )
        out.append(
            "data: " + '{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}'
        )
        out.append("data: [DONE]")
        return out

    def test_think_block_moves_to_reasoning(self) -> None:
        result = assemble_from_lines(self._lines("<think>hmm</think>answer"))
        assert result.reasoning == "hmm"
        assert result.text == "answer"

    def test_tag_split_across_chunk_boundary(self) -> None:
        """The tag itself is fragmented, which is the normal case when streaming tokens."""
        result = assemble_from_lines(self._lines("<thi", "nk>hm", "m</thin", "k>done"))
        assert result.reasoning == "hmm"
        assert result.text == "done"

    def test_unclosed_think_block_is_all_reasoning(self) -> None:
        result = assemble_from_lines(self._lines("<think>still going"))
        assert result.reasoning == "still going"
        assert result.text == ""

    def test_content_without_tags_is_untouched(self) -> None:
        result = assemble_from_lines(self._lines("plain < text > here"))
        assert result.text == "plain < text > here"
        assert result.reasoning == ""

    def test_stripping_can_be_disabled(self) -> None:
        result = assemble_from_lines(
            self._lines("<think>hmm</think>answer"), strip_think_tags=False
        )
        assert result.text == "<think>hmm</think>answer"
        assert result.reasoning == ""


class TestMalformedInput:
    def test_tool_call_without_a_name_is_rejected(self) -> None:
        lines = [
            'data: {"choices":[{"index":0,"delta":{"tool_calls":'
            '[{"index":0,"id":"x","function":{"arguments":"{}"}}]},"finish_reason":null}]}',
            'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
            "data: [DONE]",
        ]
        call = assemble_from_lines(lines).tool_calls[0]
        assert not call.ok
        assert call.error is not None
        assert "no function name" in call.error.detail

    def test_non_object_arguments_are_rejected(self) -> None:
        lines = [
            'data: {"choices":[{"index":0,"delta":{"tool_calls":'
            '[{"index":0,"id":"x","function":{"name":"f","arguments":"[1,2]"}}]},'
            '"finish_reason":null}]}',
            'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
            "data: [DONE]",
        ]
        call = assemble_from_lines(lines).tool_calls[0]
        assert not call.ok
        assert call.error is not None
        assert "must be a JSON object" in call.error.detail

    def test_comments_and_blank_lines_ignored(self) -> None:
        lines = [
            ": keep-alive",
            "",
            "event: message",
            'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        assert assemble_from_lines(lines).text == "ok"

    def test_missing_index_falls_back_to_array_position(self) -> None:
        """Some servers omit index entirely when there is only one call."""
        lines = [
            'data: {"choices":[{"index":0,"delta":{"tool_calls":'
            '[{"id":"x","function":{"name":"f","arguments":"{\\"a\\":1}"}}]},'
            '"finish_reason":null}]}',
            'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
            "data: [DONE]",
        ]
        call = assemble_from_lines(lines).tool_calls[0]
        assert call.ok
        assert call.arguments == {"a": 1}


class TestInStreamErrorsShareTheMarkers:
    """The error envelope path used to test `"context" in message`; it now uses the
    same predicate as the HTTP path, so the two cannot disagree."""

    def test_an_in_stream_overflow_is_classified(self) -> None:
        from ramp.provider.stream import _error_from_event

        err = _error_from_event({"message": "the request exceeds the available context size"})
        assert err.kind is LLMErrorKind.CONTEXT_OVERFLOW

    def test_an_in_stream_rate_limit_is_not_overflow(self) -> None:
        from ramp.provider.stream import _error_from_event

        err = _error_from_event({"message": "rate limit: too many tokens this minute"})
        assert err.kind is LLMErrorKind.PROVIDER_ERROR
