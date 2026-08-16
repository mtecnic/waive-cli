"""LLM provider abstraction and auto-discovery (ARCH.md §1)."""

from ramp.provider.cache import DiscoveryCache, DiscoveryResult
from ramp.provider.discovery import AutoDiscovery, normalise_address
from ramp.provider.endpoint import ChatRequest, Endpoint, ModelInfo
from ramp.provider.fallback import EndpointHealth, FallbackChain
from ramp.provider.registry import ProviderRegistry, ResolvedModel
from ramp.provider.stream import (
    Completion,
    CompletionDone,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallStarted,
    Usage,
)

__all__ = [
    "AutoDiscovery",
    "ChatRequest",
    "Completion",
    "CompletionDone",
    "DiscoveryCache",
    "DiscoveryResult",
    "Endpoint",
    "EndpointHealth",
    "FallbackChain",
    "ModelInfo",
    "ProviderRegistry",
    "ReasoningDelta",
    "ResolvedModel",
    "StreamEvent",
    "TextDelta",
    "ToolCall",
    "ToolCallStarted",
    "Usage",
    "normalise_address",
]
