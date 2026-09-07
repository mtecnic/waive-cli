"""Provider dialects behind one seam. See `base.py`."""

from __future__ import annotations

from ramp.provider.wire.anthropic import AnthropicWire
from ramp.provider.wire.base import Auth, Wire
from ramp.provider.wire.bedrock import BedrockWire
from ramp.provider.wire.gemini import GeminiWire
from ramp.provider.wire.openai import OpenAIWire

#: By the config `api:` value. One stateless instance each.
WIRES: dict[str, Wire] = {
    "openai": OpenAIWire(),
    "anthropic": AnthropicWire(),
    "gemini": GeminiWire(),
    "bedrock": BedrockWire(),
}


def wire_for(api: str) -> Wire:
    try:
        return WIRES[api]
    except KeyError:
        known = ", ".join(sorted(WIRES))
        raise ValueError(f"unknown provider api {api!r} (known: {known})") from None


__all__ = ["WIRES", "Auth", "Wire", "wire_for"]
