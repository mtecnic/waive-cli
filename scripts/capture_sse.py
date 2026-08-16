#!/usr/bin/env python3
"""Record raw SSE responses from a live endpoint into test fixtures.

The parser's tests replay these bytes. Recording real traffic rather than writing
fixtures by hand is the whole point: the previous implementation of this project was
tested against hand-built chunk objects that sat *above* the parser, so the parser
itself was never exercised and shipped three independent bugs.

Usage:
    uv run python scripts/capture_sse.py [--base URL] [--model ID]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sse"

READ_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a text file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}
LIST_TOOL = {
    "type": "function",
    "function": {
        "name": "list_dir",
        "description": "List a directory",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}

SCENARIOS: dict[str, dict[str, Any]] = {
    "text_only": {
        "messages": [{"role": "user", "content": "Say exactly: hello world. Nothing else."}],
        "max_tokens": 60,
    },
    "single_tool_call": {
        "messages": [{"role": "user", "content": "Read the file /etc/hostname. Use your tools."}],
        "tools": [READ_TOOL],
        "tool_choice": "auto",
        "max_tokens": 300,
    },
    "parallel_tool_calls": {
        "messages": [
            {"role": "user", "content": "Read /etc/hostname and list /tmp. Use your tools."}
        ],
        "tools": [READ_TOOL, LIST_TOOL],
        "tool_choice": "auto",
        "max_tokens": 400,
    },
    "truncated_by_max_tokens": {
        # finish_reason: "length" mid tool-call -- the truncation case the parser must
        # detect instead of silently emitting an empty argument object.
        "messages": [
            {"role": "user", "content": "Read the file /very/long/path/to/some/file.txt"}
        ],
        "tools": [READ_TOOL],
        "tool_choice": "required",
        "max_tokens": 6,
    },
    "reasoning_then_text": {
        "messages": [{"role": "user", "content": "What is 17*23? Think first, then answer."}],
        "max_tokens": 400,
    },
}


async def capture(base: str, model: str, name: str, payload: dict[str, Any]) -> None:
    body = {"model": model, "stream": True, "temperature": 0, **payload}
    out = FIXTURES / f"{name}.sse"

    async with httpx.AsyncClient(timeout=120.0) as client, client.stream(
        "POST", f"{base}/v1/chat/completions", json=body
    ) as response:
        if response.status_code != 200:
            text = (await response.aread()).decode("utf-8", "replace")
            print(f"  {name}: HTTP {response.status_code} {text[:200]}")
            return
        lines = [line async for line in response.aiter_lines()]

    # Store the wire form verbatim, including blank separator lines.
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    data_lines = [ln for ln in lines if ln.startswith("data:")]
    print(f"  {name}: {len(data_lines)} data lines -> {out.relative_to(FIXTURES.parent.parent)}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://192.168.86.24:8000")
    parser.add_argument("--model", default=None)
    args = parser.parse_args()

    FIXTURES.mkdir(parents=True, exist_ok=True)

    model = args.model
    if model is None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{args.base}/v1/models")
            model = resp.json()["data"][0]["id"]

    print(f"capturing from {args.base} model={model}")
    (FIXTURES / "SOURCE.txt").write_text(
        f"endpoint: {args.base}\nmodel: {model}\n", encoding="utf-8"
    )

    for name, payload in SCENARIOS.items():
        try:
            await capture(args.base, model, name, payload)
        except Exception as exc:
            print(f"  {name}: FAILED {exc.__class__.__name__}: {exc}")

    # Also record the model listing, which carries max_model_len.
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{args.base}/v1/models")
        (FIXTURES.parent / "models_response.json").write_text(
            json.dumps(resp.json(), indent=2), encoding="utf-8"
        )
    print("  models_response.json")


if __name__ == "__main__":
    asyncio.run(main())
