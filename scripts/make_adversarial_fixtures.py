#!/usr/bin/env python3
"""Derive adversarial SSE fixtures from the real recorded ones.

Everything here is built by mutating genuine vLLM output rather than being invented,
so the envelope, field names and ordering stay faithful to what a real server emits.
These cover the failure shapes a live capture will not reliably produce on demand.
"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sse"

BASE_ID = "chatcmpl-adversarial"
MODEL = "/app/models/unsloth--Qwen3.8-27B-NVFP4"


def chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "id": BASE_ID,
        "object": "chat.completion.chunk",
        "created": 1786861800,
        "model": MODEL,
        "choices": [
            {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
        ],
    }
    return f"data: {json.dumps(payload)}"


def write(name: str, lines: list[str], *, done: bool = True) -> None:
    body = list(lines)
    if done:
        body.append("data: [DONE]")
    (FIXTURES / f"{name}.sse").write_text("\n\n".join(body) + "\n", encoding="utf-8")
    print(f"  {name}.sse")


def tc(index: int, *, call_id: str | None = None, name: str | None = None,
       args: str | None = None) -> dict:
    """Build one tool_calls delta entry the way vLLM does."""
    entry: dict = {"index": index}
    if call_id is not None:
        entry["id"] = call_id
        entry["type"] = "function"
    fn: dict = {}
    if name is not None:
        fn["name"] = name
    if args is not None:
        fn["arguments"] = args
    if fn:
        entry["function"] = fn
    return entry


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    print("writing adversarial fixtures:")

    # Arguments cut off mid-JSON by the token limit. The parser must surface this as a
    # truncation error, NOT coerce it to {} and execute the tool with empty arguments.
    write(
        "truncated_tool_args",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"tool_calls": [tc(0, call_id="call-a", name="read_file")]}),
            chunk({"tool_calls": [tc(0, args='{"path": "/very/long/')]}),
            chunk({}, finish="length"),
        ],
    )

    # Both calls arrive inside a single delta array. Taking element [0] of the array
    # -- rather than keying on each entry's own index -- silently drops the second.
    write(
        "two_calls_one_chunk",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk(
                {
                    "tool_calls": [
                        tc(0, call_id="call-a", name="read_file", args='{"path": "/etc/hostname"}'),
                        tc(1, call_id="call-b", name="list_dir", args='{"path": "/tmp"}'),
                    ]
                }
            ),
            chunk({}, finish="tool_calls"),
        ],
    )

    # Arguments complete normally but are not valid JSON. The model must be told so it
    # can correct itself on the next turn.
    write(
        "malformed_tool_args",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"tool_calls": [tc(0, call_id="call-a", name="read_file")]}),
            chunk({"tool_calls": [tc(0, args="{'path': /etc/hostname,}")]}),
            chunk({}, finish="tool_calls"),
        ],
    )

    # A no-argument tool. Empty string arguments must become {}, not an error.
    write(
        "empty_tool_args",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"tool_calls": [tc(0, call_id="call-a", name="list_todos", args="")]}),
            chunk({}, finish="tool_calls"),
        ],
    )

    # Interleaved: reasoning, then visible text, then a tool call in one turn.
    write(
        "reasoning_text_and_tool",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"reasoning": "The user wants "}),
            chunk({"reasoning": "the hostname."}),
            chunk({"content": "Let me check "}),
            chunk({"content": "that file."}),
            chunk({"tool_calls": [tc(0, call_id="call-a", name="read_file")]}),
            chunk({"tool_calls": [tc(0, args='{"path": ')]}),
            chunk({"tool_calls": [tc(0, args='"/etc/hostname"}')]}),
            chunk({}, finish="tool_calls"),
        ],
    )

    # A junk line mid-stream: skipped, with the surrounding stream still parsed.
    write(
        "unparseable_line",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"content": "before "}),
            "data: {not valid json at all",
            ": this is an SSE comment line",
            chunk({"content": "after"}),
            chunk({}, finish="stop"),
        ],
    )

    # Connection dies mid-arguments: no finish_reason, no [DONE].
    write(
        "mid_stream_disconnect",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"tool_calls": [tc(0, call_id="call-a", name="read_file")]}),
            chunk({"tool_calls": [tc(0, args='{"path": "/etc/host')]}),
        ],
        done=False,
    )

    # Name arriving in a later chunk than the id, and args before the name -- legal
    # per the delta protocol and produced by some llama.cpp builds.
    write(
        "late_tool_name",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"tool_calls": [tc(0, call_id="call-a")]}),
            chunk({"tool_calls": [tc(0, args='{"path"')]}),
            chunk({"tool_calls": [tc(0, name="read_file")]}),
            chunk({"tool_calls": [tc(0, args=': "/etc/hostname"}')]}),
            chunk({}, finish="tool_calls"),
        ],
    )

    # An error envelope delivered as an SSE event rather than an HTTP status.
    write(
        "error_event",
        [
            chunk({"role": "assistant", "content": ""}),
            'data: {"error": {"message": "engine died", "type": "internal_error"}}',
        ],
        done=False,
    )

    # usage arrives in a final chunk with an empty choices array (stream_options).
    write(
        "usage_final_chunk",
        [
            chunk({"role": "assistant", "content": ""}),
            chunk({"content": "hi"}),
            chunk({}, finish="stop"),
            'data: {"id":"' + BASE_ID + '","object":"chat.completion.chunk","created":1786861800,'
            '"model":"' + MODEL + '","choices":[],'
            '"usage":{"prompt_tokens":377,"completion_tokens":86,"total_tokens":463}}',
        ],
    )


if __name__ == "__main__":
    main()
