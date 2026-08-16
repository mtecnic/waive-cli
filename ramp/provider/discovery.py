"""Auto-discovery of OpenAI-compatible endpoints (ARCH.md §1).

Give it an address and it finds the server and its models. No manual model
registration, and no hardcoded context windows -- ``max_model_len`` comes from the
server, because every downstream compaction decision depends on it being real.

The probe ladder:
  1. TCP/HTTP reachability, short timeout
  2. GET /v1/models          (OpenAI standard)
  3. GET /api/tags           (Ollama legacy fallback)
  4. cache the result with a TTL
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from pathlib import Path

import httpx

from ramp.config.schema import DiscoveryConfig
from ramp.error.types import LLMError
from ramp.provider.cache import DiscoveryCache, DiscoveryResult
from ramp.provider.endpoint import Endpoint, ModelInfo
from ramp.util.log import get_logger

log = get_logger(__name__)


def normalise_address(address: str) -> str:
    """Turn ``host:port`` or a bare host into a URL."""
    address = address.strip().rstrip("/")
    if not address.startswith(("http://", "https://")):
        address = f"http://{address}"
    return address


class AutoDiscovery:
    """Probes addresses and remembers what it found."""

    def __init__(
        self,
        cache_root: Path,
        config: DiscoveryConfig | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config or DiscoveryConfig()
        self.cache = DiscoveryCache(cache_root)
        self._client = client
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _get_client(self, timeout: float) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=min(timeout, 2.0))
            )
        return self._client

    async def discover(
        self, address: str, *, force: bool = False, use_cache: bool = True
    ) -> DiscoveryResult:
        """Probe one address, consulting the cache unless told otherwise."""
        url = normalise_address(address)

        if use_cache and not force:
            cached = self.cache.load(url)
            if cached is not None and cached.is_fresh(self.config.ttl_seconds):
                log.debug("discovery cache hit for %s (age %.0fs)", url, cached.age_seconds())
                return cached

        result = await self._probe(url)
        if use_cache:
            self.cache.store(result)
        return result

    async def _probe(self, url: str) -> DiscoveryResult:
        started = time.monotonic()
        client = self._get_client(self.config.probe_timeout)
        endpoint = Endpoint(name=url, url=url, timeout=self.config.probe_timeout, client=client)

        try:
            models = await endpoint.list_models()
        except (LLMError, httpx.HTTPError) as exc:
            log.debug("discovery failed for %s: %s", url, exc)
            return DiscoveryResult(
                address=url,
                healthy=False,
                discovered_at=time.time(),
                error=str(exc)[:300],
            )

        latency = (time.monotonic() - started) * 1000
        return DiscoveryResult(
            address=url,
            healthy=True,
            models=models,
            server=_guess_server(models),
            discovered_at=time.time(),
            latency_ms=round(latency, 1),
        )

    async def refresh(self, address: str) -> DiscoveryResult:
        return await self.discover(address, force=True)

    async def discover_many(
        self, addresses: list[str], *, force: bool = False
    ) -> list[DiscoveryResult]:
        """Probe several addresses concurrently, preserving input order."""
        tasks = [self.discover(a, force=force) for a in addresses]
        return list(await asyncio.gather(*tasks))

    async def scan(
        self,
        hosts: list[str] | None = None,
        ports: list[int] | None = None,
        *,
        healthy_only: bool = True,
    ) -> list[DiscoveryResult]:
        """Probe the usual local LLM ports across the given hosts.

        Concurrency is bounded so a wide scan does not open hundreds of sockets at
        once, which some routers respond to by dropping traffic.
        """
        hosts = hosts or self.config.scan_hosts
        ports = ports or self.config.scan_ports
        addresses = [f"http://{host}:{port}" for host in hosts for port in ports]

        semaphore = asyncio.Semaphore(32)

        async def probe(address: str) -> DiscoveryResult:
            async with semaphore:
                # Scans are noisy by nature; never let a stale cache hide a dead port.
                return await self.discover(address, force=True, use_cache=False)

        results = await asyncio.gather(*(probe(a) for a in addresses))
        found = [r for r in results if r.healthy] if healthy_only else list(results)

        for result in found:
            if result.healthy:
                self.cache.store(result)
        return found


def _guess_server(models: Sequence[ModelInfo]) -> str | None:
    """Best-effort server identification from the shape of the model list."""
    if not models:
        return None
    if any(m.owned_by == "vllm" for m in models):
        return "vllm"
    if any(m.digest for m in models):
        return "ollama"
    if any(m.context_window for m in models):
        return "openai-compatible"
    return None
