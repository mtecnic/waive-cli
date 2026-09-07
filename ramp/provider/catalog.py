"""Context windows the hosted listings do not report.

vLLM and llama.cpp say what they serve; Anthropic's `/v1/models` and Bedrock's listing
say only the name, and a window guessed wrong is either compaction too early or a hard
overflow mid-task. These figures are the providers' published limits, matched by model
id pattern, dated, and overridable per provider with `context_window`. Gemini's listing
carries `inputTokenLimit`, so it needs nothing here.

Measured 2026-09-07 from the published model pages; re-check before trusting a new
family. A model no pattern matches falls through to the registry's conservative
default, which is the safe direction.
"""

from __future__ import annotations

import re

#: (id pattern, context window, max output) -- first match wins, so specific first.
_ANTHROPIC: list[tuple[str, int, int]] = [
    (r"claude-(opus|sonnet|haiku|fable|mythos)-5", 200_000, 64_000),
    (r"claude-opus-4", 200_000, 32_000),
    (r"claude-sonnet-4", 200_000, 64_000),
    (r"claude-haiku-4", 200_000, 64_000),
    (r"claude-3-7-sonnet", 200_000, 64_000),
    (r"claude-3-5-haiku", 200_000, 8_192),
    (r"claude-3-5-sonnet", 200_000, 8_192),
    (r"claude-3-(opus|haiku|sonnet)", 200_000, 4_096),
    (r"claude", 200_000, 8_192),
]

_BEDROCK: list[tuple[str, int, int]] = [
    (r"anthropic\.claude-(opus|sonnet|haiku|fable|mythos)-5", 200_000, 64_000),
    (r"anthropic\.claude-opus-4", 200_000, 32_000),
    (r"anthropic\.claude-(sonnet|haiku)-4", 200_000, 64_000),
    (r"anthropic\.claude-3-7", 200_000, 64_000),
    (r"anthropic\.claude", 200_000, 8_192),
    (r"amazon\.nova-micro", 128_000, 5_000),
    (r"amazon\.nova-(lite|pro)", 300_000, 5_000),
    (r"amazon\.nova-premier", 1_000_000, 10_000),
    (r"amazon\.nova-2", 1_000_000, 10_000),
    (r"meta\.llama3-[123]", 128_000, 4_096),
    (r"meta\.llama4", 1_000_000, 8_192),
    (r"mistral\.mistral-large", 128_000, 8_192),
    (r"mistral\.", 32_000, 8_192),
    (r"deepseek\.", 128_000, 8_192),
    (r"openai\.gpt-oss", 128_000, 8_192),
    (r"cohere\.command-r", 128_000, 4_096),
]

_TABLES = {"anthropic": _ANTHROPIC, "bedrock": _BEDROCK}


def _lookup(api: str, model_id: str) -> tuple[int, int] | None:
    for pattern, window, output in _TABLES.get(api, ()):
        if re.search(pattern, model_id):
            return window, output
    return None


def context_window_for(api: str, model_id: str) -> int | None:
    found = _lookup(api, model_id)
    return found[0] if found else None


def max_output_for(api: str, model_id: str) -> int | None:
    found = _lookup(api, model_id)
    return found[1] if found else None
