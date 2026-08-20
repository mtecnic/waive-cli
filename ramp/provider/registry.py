"""Provider registry -- resolves model references to endpoints (ARCH.md §1).

Holds the configured endpoints, owns their HTTP clients, and turns a
``provider/model`` reference into a request against the right server with the right
fallback chain behind it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from ramp.config.schema import Config, ProviderConfig
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.cache import DiscoveryResult
from ramp.provider.discovery import AutoDiscovery
from ramp.provider.endpoint import ChatRequest, Endpoint, ModelInfo
from ramp.provider.fallback import FallbackChain
from ramp.provider.stream import Completion, StreamEvent
from ramp.util.log import get_logger

log = get_logger(__name__)

# Used when an endpoint reports no context window and none is configured. Deliberately
# conservative: under-estimating triggers compaction early, which is recoverable, while
# over-estimating produces a hard context-overflow error mid-task.
FALLBACK_CONTEXT_WINDOW = 8192


@dataclass(slots=True)
class ResolvedModel:
    """A model reference resolved to a concrete endpoint and context window."""

    provider: str
    model_id: str
    endpoint: Endpoint
    context_window: int
    context_window_measured: bool

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model_id}"


class ProviderRegistry:
    """Manages endpoints and resolves model references against them."""

    def __init__(self, config: Config, cache_root: Path) -> None:
        self.config = config
        self._endpoints: dict[str, Endpoint] = {}
        self._discovery = AutoDiscovery(cache_root, config.discovery)
        self._discovered: dict[str, DiscoveryResult] = {}

        for provider in config.providers:
            self.add(provider)

    # --- endpoint management -------------------------------------------------------

    def add(self, provider: ProviderConfig) -> Endpoint:
        endpoint = Endpoint(
            name=provider.name,
            url=provider.url,
            api_key=provider.api_key,
            timeout=float(provider.timeout),
        )
        self._endpoints[provider.name] = endpoint
        return endpoint

    def remove(self, name: str) -> None:
        self._endpoints.pop(name, None)
        self._discovered.pop(name, None)

    def get(self, name: str) -> Endpoint | None:
        return self._endpoints.get(name)

    @property
    def names(self) -> list[str]:
        return list(self._endpoints)

    async def aclose(self) -> None:
        for endpoint in self._endpoints.values():
            await endpoint.aclose()
        await self._discovery.aclose()

    # --- discovery -----------------------------------------------------------------

    async def discover_all(self, *, force: bool = False) -> dict[str, DiscoveryResult]:
        """Probe every configured provider, recording model lists and context windows."""
        for name, endpoint in self._endpoints.items():
            result = await self._discovery.discover(endpoint.url, force=force)
            self._discovered[name] = result
            if result.healthy:
                log.info(
                    "discovered %s at %s: %d model(s)", name, endpoint.url, len(result.models)
                )
            else:
                log.warning("provider %s at %s is down: %s", name, endpoint.url, result.error)
        return dict(self._discovered)

    def discovery_for(self, name: str) -> DiscoveryResult | None:
        return self._discovered.get(name)

    async def models_for(self, name: str) -> list[ModelInfo]:
        result = self._discovered.get(name)
        if result is None:
            endpoint = self._endpoints.get(name)
            if endpoint is None:
                return []
            result = await self._discovery.discover(endpoint.url)
            self._discovered[name] = result
        return result.models

    # --- model resolution ----------------------------------------------------------

    async def resolve(self, ref: str | None = None) -> ResolvedModel:
        """Resolve a ``provider/model`` reference into a concrete target.

        With no reference, falls back to the configured default and then to the sole
        configured provider's first model -- which makes a single-endpoint setup work
        with no model configuration at all.
        """
        ref = ref or self.config.model.default
        if ref is None:
            return await self._resolve_implicit()

        provider_name, model_name = self.config.resolve_model_ref(ref)
        endpoint = self._endpoints.get(provider_name)
        if endpoint is None:
            known = ", ".join(self.names) or "none configured"
            raise LLMError(
                LLMErrorKind.PROVIDER_ERROR,
                f"unknown provider {provider_name!r} (known: {known})",
            )

        return await self._resolve_on(endpoint, provider_name, model_name)

    async def _resolve_implicit(self) -> ResolvedModel:
        if not self._endpoints:
            raise LLMError(
                LLMErrorKind.PROVIDER_ERROR,
                "no providers configured -- run 'ramp discover <host:port>' or set model.default",
            )
        name, endpoint = next(iter(self._endpoints.items()))
        models = await self.models_for(name)
        if not models:
            raise LLMError(
                LLMErrorKind.PROVIDER_ERROR, f"provider {name!r} reported no models"
            )
        return await self._resolve_on(endpoint, name, models[0].id)

    async def _resolve_on(
        self, endpoint: Endpoint, provider_name: str, model_name: str
    ) -> ResolvedModel:
        result = self._discovered.get(provider_name)
        if result is None:
            result = await self._discovery.discover(endpoint.url)
            self._discovered[provider_name] = result

        info = result.find_model(model_name) if result.healthy else None
        configured = self.config.provider_by_name(provider_name)

        if info is not None:
            model_id = info.id
            window = info.context_window
        else:
            # Not in the listing: still try it. A server may serve a model it does not
            # advertise, and refusing outright would be worse than a clean 400 later.
            model_id = model_name
            window = None
            if result.healthy:
                log.warning(
                    "model %r not listed by %s (has: %s)",
                    model_name,
                    provider_name,
                    ", ".join(result.model_ids()) or "none",
                )

        override = configured.context_window if configured else None
        measured = window is not None
        context_window = override or window or FALLBACK_CONTEXT_WINDOW
        if not measured and override is None:
            log.warning(
                "no context window reported for %s/%s; assuming %d",
                provider_name,
                model_id,
                FALLBACK_CONTEXT_WINDOW,
            )

        return ResolvedModel(
            provider=provider_name,
            model_id=model_id,
            endpoint=endpoint,
            context_window=context_window,
            context_window_measured=measured or override is not None,
        )

    # --- chat ----------------------------------------------------------------------

    def chain_for(self, primary: ResolvedModel) -> FallbackChain:
        """Build the fallback chain: the resolved endpoint first, then configured others.

        Each endpoint is paired with the model *it* serves. Keeping only the provider
        half of a configured ref -- which is what this did -- meant a failover asked the
        second box for the first box's model id, so `fallback_chain: [lan2/qwen3.6-27b]`
        requested a model lan2 does not have. The old test asserted endpoint order only,
        which is why it stayed quiet.
        """
        ordered = [primary.endpoint]
        models = {primary.endpoint.name: primary.model_id}
        for ref in self.config.model.fallback_chain:
            try:
                provider_name, model_id = self.config.resolve_model_ref(ref)
            except ValueError:
                continue
            endpoint = self._endpoints.get(provider_name)
            if endpoint is not None and endpoint.name != primary.endpoint.name:
                ordered.append(endpoint)
                if model_id:
                    models[endpoint.name] = model_id
        return FallbackChain(ordered, models)

    async def stream(
        self, request: ChatRequest, resolved: ResolvedModel | None = None
    ) -> AsyncIterator[StreamEvent]:
        """Stream a turn through the fallback chain for ``request.model``."""
        target = resolved or await self.resolve(request.model)
        request.model = target.model_id
        async for event in self.chain_for(target).stream(request):
            yield event

    async def complete(
        self, request: ChatRequest, resolved: ResolvedModel | None = None
    ) -> Completion:
        target = resolved or await self.resolve(request.model)
        request.model = target.model_id
        return await self.chain_for(target).complete(request)

    async def count_tokens(self, text: str, resolved: ResolvedModel) -> int | None:
        """Exact count from the serving endpoint, or None if it does not support it."""
        return await resolved.endpoint.count_tokens(text, resolved.model_id)
