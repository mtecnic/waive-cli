"""Auto-discovery of OpenAI-compatible endpoints (ARCH.md §1).

Give it an address and it finds the server and its models. No manual model
registration, and no hardcoded context windows -- ``max_model_len`` comes from the
server, because every downstream compaction decision depends on it being real.

The probe ladder for one address:
  1. TCP/HTTP reachability, short timeout
  2. GET /v1/models          (OpenAI standard)
  3. GET /api/tags           (Ollama legacy fallback)
  4. cache the result with a TTL

**Scanning a network is a different problem and is staged.** Probing every port on every
address over HTTP is thousands of requests with a two-second timeout each. Almost all of
them are answering a question a TCP handshake already answered for free: a closed port
refuses in under a millisecond. So `scan` runs

  0. seeds      -- neighbour table, cache, configured providers  (ramp.provider.hosts)
  1. TCP connect on every host x port                            measured 260 in 0.37s
  2. HTTP /v1/models on the survivors only                       measured  12 in 0.20s
  3. a timed 16-token completion per model, optional             roughly 1s per model

Stages 0-2 took 0.57s across this /24. Stage 3 is what makes "the strongest model" an
observation: `max_model_len` is advertised, decode speed is not, and an AWQ-INT4 and an
NVFP4 quantisation of the same 27B are not comparable from their names.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import httpx

from ramp.config.schema import DiscoveryConfig
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.cache import DiscoveryCache, DiscoveryResult
from ramp.provider.endpoint import ChatRequest, Endpoint, ModelInfo
from ramp.provider.hosts import neighbours, seeds
from ramp.util.log import get_logger
from ramp.util.url import normalise_address

log = get_logger(__name__)

# A closed port refuses immediately; this bound only covers a host that drops SYNs. Long
# enough for a busy LAN box, short enough that a full sweep stays under a second.
TCP_TIMEOUT = 0.4
# Sockets in flight during stage 1. High because each one is idle almost all of its life,
# bounded because some consumer routers respond to a few thousand at once by dropping
# traffic -- which looks exactly like "nothing is there".
TCP_CONCURRENCY = 256
# Enough decoded tokens to time, few enough to stay under a second per model.
BENCH_TOKENS = 16
BENCH_PROMPT = "Reply with the numbers one through twenty, separated by spaces."

# The prefill bench: a ~3k-token prompt, almost no decode. Prefill is measured
# separately because decode speed cannot predict it -- measured 2026-09-01 on this
# LAN, the AWQ box decodes within 10% of the NVFP4 boxes and prefills 3-4x slower,
# and prefill is what a subagent's big-prompt/short-answer workload actually pays.
# Deterministic filler, repeated: the content is irrelevant, only its token count.
# `prefill_prompt()` prepends a per-call nonce because vLLM's prefix cache otherwise
# turns every scan after the first into a warm-cache measurement -- observed live:
# the slow box "prefilled" 5x faster the second time the same bytes arrived.
PREFILL_PROMPT = (
    "The quick brown fox jumps over the lazy dog near the riverbank at dawn. " * 300
    + "Reply with the single word OK."
)
PREFILL_MAX_TOKENS = 8


def prefill_prompt() -> str:
    return f"[bench {time.time_ns()}] {PREFILL_PROMPT}"


async def tcp_probe(
    host: str, port: int, *, timeout: float = TCP_TIMEOUT
) -> float | None:
    """Milliseconds to complete a TCP handshake, or None if nothing is listening.

    This is also the only honest latency figure available before a model is loaded.
    `latency_ms` times a /v1/models round-trip, which is dominated by how long the model
    list is -- the reference implementation reports that number as though it said
    something about the server, and it does not.
    """
    started = time.monotonic()
    writer = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (TimeoutError, OSError):
        return None
    finally:
        if writer is not None:
            writer.close()
            # A refused close is nothing to report: the handshake already succeeded.
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    return round((time.monotonic() - started) * 1000, 1)


@dataclass(slots=True)
class ScanReport:
    """What one scan found, and how much of the network it looked at.

    The counts are here because "nothing found" is ambiguous otherwise: a scan of one
    host and a scan of 254 print the same empty result, and only one of them is worth
    repeating with --deep.
    """

    endpoints: list[DiscoveryResult] = field(default_factory=list)
    hosts_probed: int = 0
    ports_probed: int = 0
    prescanned: bool = True
    warnings: list[str] = field(default_factory=list)

    def __iter__(self) -> Iterator[DiscoveryResult]:
        return iter(self.endpoints)

    def __len__(self) -> int:
        return len(self.endpoints)

    @property
    def healthy(self) -> list[DiscoveryResult]:
        return [r for r in self.endpoints if r.healthy]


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
        #: Called with each result a background revalidation brings back (`stale_ok`).
        self.on_refresh: Callable[[DiscoveryResult], None] | None = None
        self._revalidating: dict[str, asyncio.Task[None]] = {}

    async def aclose(self) -> None:
        for task in self._revalidating.values():
            task.cancel()
        await asyncio.gather(*self._revalidating.values(), return_exceptions=True)
        self._revalidating.clear()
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
        self, address: str, *, force: bool = False, use_cache: bool = True,
        stale_ok: bool = False,
    ) -> DiscoveryResult:
        """Probe one address, consulting the cache unless told otherwise.

        ``stale_ok``: a cached answer past its TTL is returned at once, if it said the
        box was healthy, and the box is re-probed in the background (`on_refresh` gets
        the fresh result). A session opening against boxes it has seen before then
        never waits on a probe; one that said "down" is still probed in line, because
        trusting it would route around a box that may be back.
        """
        url = normalise_address(address)

        if use_cache and not force:
            cached = self.cache.load(url)
            if cached is not None and cached.is_fresh(self.config.ttl_seconds):
                log.debug("discovery cache hit for %s (age %.0fs)", url, cached.age_seconds())
                return cached
            if stale_ok and cached is not None and cached.healthy:
                self._revalidate(url)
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
        except LLMError as exc:
            log.debug("discovery failed for %s: %s", url, exc)
            return DiscoveryResult(
                address=url,
                healthy=False,
                discovered_at=time.time(),
                error=str(exc)[:300],
                # A 401 is a running server that wants credentials. Requiring a 200 --
                # which is what the implementation this replaces does -- reports it as
                # not-a-server, and sends the operator hunting for a machine that is
                # fine and needs one config line.
                auth_required=exc.kind is LLMErrorKind.AUTH,
            )
        except httpx.HTTPError as exc:
            log.debug("discovery failed for %s: %s", url, exc)
            return DiscoveryResult(
                address=url,
                healthy=False,
                discovered_at=time.time(),
                error=str(exc)[:300],
            )

        latency = (time.monotonic() - started) * 1000
        if not models:
            # It answered, but there is nothing here to talk to. Counting it as an
            # endpoint is the reference implementation's most common false positive:
            # `{"data": []}` is truthy, so a catch-all reverse proxy or a dashboard that
            # returns JSON on every path is reported as an LLM server, and then shows up
            # in a picker with no models under it.
            return DiscoveryResult(
                address=url,
                healthy=False,
                server=_guess_server(models),
                discovered_at=time.time(),
                error="answered /v1/models but serves none",
            )
        server = _guess_server(models)
        if server is None and not any(m.context_window for m in models):
            window = await tgi_window(client, url)
            if window:
                server = "tgi"
                for model in models:
                    model.context_window = window
        reading = await measure_kv_pool(client, url, server)
        return DiscoveryResult(
            address=url,
            healthy=True,
            models=models,
            server=server,
            discovered_at=time.time(),
            latency_ms=round(latency, 1),
            kv_pool_tokens=reading.tokens,
            kv_pool_shared=reading.shared,
            kv_pool_note=reading.note,
        )

    async def refresh(self, address: str) -> DiscoveryResult:
        return await self.discover(address, force=True)

    def _revalidate(self, url: str) -> None:
        """Re-probe ``url`` in the background, once at a time per address."""
        if url in self._revalidating and not self._revalidating[url].done():
            return

        async def run() -> None:
            result = await self._probe(url)
            self.cache.store(result)
            if self.on_refresh is not None:
                self.on_refresh(result)

        task = asyncio.create_task(run(), name=f"revalidate-{url}")
        self._revalidating[url] = task
        task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def discover_many(
        self, addresses: list[str], *, force: bool = False, stale_ok: bool = False
    ) -> list[DiscoveryResult]:
        """Probe several addresses concurrently, preserving input order."""
        tasks = [self.discover(a, force=force, stale_ok=stale_ok) for a in addresses]
        return list(await asyncio.gather(*tasks))

    async def scan(
        self,
        hosts: list[str] | None = None,
        ports: list[int] | None = None,
        *,
        healthy_only: bool = True,
        deep: bool = False,
        force: bool = False,
        prescan: bool | None = None,
        bench: bool = False,
        progress: Callable[[str, int, int], None] | None = None,
    ) -> ScanReport:
        """Find every OpenAI-compatible endpoint reachable from here.

        With no ``hosts``, the seed list comes from the kernel: loopback plus everything
        in the neighbour table, which is every host this machine has exchanged a packet
        with. ``deep`` adds the full range of each non-virtual interface.
        """
        warnings: list[str] = []
        if hosts is None:
            hosts, warnings = seeds(deep=deep, force=force)
            # A configured list adds to what the kernel knows; it does not replace it.
            hosts = [*hosts, *(h for h in self.config.scan_hosts if h not in hosts)]
        ports = ports or self.config.scan_ports

        # Stage 1. Skipped when the HTTP client was injected: a MockTransport or a proxy
        # means TCP reachability from this process says nothing about whether the probe
        # will succeed.
        if prescan is None:
            prescan = self._owns_client
        if prescan:
            live = await self._prescan(hosts, ports, progress)
        else:
            live = [(host, port, None) for host in hosts for port in ports]

        # Stage 2. Only survivors, and each keeps the connect time stage 1 measured.
        results = await self._probe_live(live, progress)

        found = [r for r in results if r.healthy or (r.auth_required and not healthy_only)]
        if not healthy_only:
            found = results

        if bench:
            await self.bench(found, progress=progress)

        for result in found:
            if result.healthy:
                self.cache.store(result)
        return ScanReport(
            endpoints=sorted(found, key=lambda r: r.address),
            hosts_probed=len(hosts),
            ports_probed=len(ports),
            prescanned=prescan,
            warnings=warnings,
        )

    async def _prescan(
        self,
        hosts: list[str],
        ports: list[int],
        progress: Callable[[str, int, int], None] | None,
    ) -> list[tuple[str, int, float | None]]:
        """Every host x port that completed a TCP handshake, with its connect time."""
        semaphore = asyncio.Semaphore(TCP_CONCURRENCY)
        combos = [(host, port) for host in hosts for port in ports]
        known_live = set(neighbours())
        done = 0

        async def probe(host: str, port: int) -> tuple[str, int, float | None]:
            nonlocal done
            async with semaphore:
                connect_ms = await tcp_probe(host, port)
                # One retry, but only for a host the kernel says exists. A single
                # dropped SYN otherwise loses a server permanently, with no way to tell
                # a slow host from an absent one -- and retrying every address in a
                # sweep would double the scan to find nothing.
                if connect_ms is None and host in known_live:
                    connect_ms = await tcp_probe(host, port)
            done += 1
            if progress is not None:
                progress("tcp", done, len(combos))
            return host, port, connect_ms

        settled = await asyncio.gather(*(probe(h, p) for h, p in combos))
        return [entry for entry in settled if entry[2] is not None]

    async def _probe_live(
        self,
        live: list[tuple[str, int, float | None]],
        progress: Callable[[str, int, int], None] | None,
    ) -> list[DiscoveryResult]:
        semaphore = asyncio.Semaphore(32)
        done = 0

        async def probe(host: str, port: int, connect_ms: float | None) -> DiscoveryResult:
            nonlocal done
            async with semaphore:
                # Scans are noisy by nature; never let a stale cache hide a dead port.
                result = await self.discover(
                    f"http://{host}:{port}", force=True, use_cache=False
                )
            result.connect_ms = connect_ms
            done += 1
            if progress is not None:
                progress("http", done, len(live))
            return result

        return list(await asyncio.gather(*(probe(*entry) for entry in live)))

    async def bench(
        self,
        results: Sequence[DiscoveryResult],
        *,
        progress: Callable[[str, int, int], None] | None = None,
    ) -> None:
        """Time a short completion per model, recording tokens/sec in place.

        Thinking is disabled: a reasoning model asked for sixteen tokens spends all of
        them reasoning and returns nothing, which would time the wrong thing entirely --
        the same trap that made compaction silently return empty summaries.
        """
        targets = [(r, m) for r in results if r.healthy for m in r.models]
        for done, (result, model) in enumerate(targets, start=1):
            endpoint = Endpoint(
                name=result.address,
                url=result.address,
                timeout=max(self.config.probe_timeout, 30.0),
                client=self._get_client(self.config.probe_timeout),
            )
            request = ChatRequest(
                model=model.id,
                messages=[{"role": "user", "content": BENCH_PROMPT}],
                max_tokens=BENCH_TOKENS,
                temperature=0.0,
                extra={"chat_template_kwargs": {"enable_thinking": False}},
            )
            started = time.monotonic()
            try:
                completion = await endpoint.complete_nonstreaming(
                    request, timeout=endpoint.timeout
                )
            except (LLMError, httpx.HTTPError) as exc:
                log.debug("bench failed for %s on %s: %s", model.id, result.address, exc)
            else:
                elapsed = time.monotonic() - started
                emitted = completion.usage.completion_tokens if completion.usage else 0
                emitted = emitted or BENCH_TOKENS
                if elapsed > 0:
                    result.tokens_per_sec[model.id] = round(emitted / elapsed, 1)

            prefill_request = ChatRequest(
                model=model.id,
                messages=[{"role": "user", "content": prefill_prompt()}],
                max_tokens=PREFILL_MAX_TOKENS,
                temperature=0.0,
                extra={"chat_template_kwargs": {"enable_thinking": False}},
            )
            started = time.monotonic()
            try:
                # The endpoint's own timeout, not the shared probe client's 2s: a
                # cold ~5k-token prefill on a slow box takes seconds, and timing out
                # on it is how the slow box escaped measurement entirely.
                completion = await endpoint.complete_nonstreaming(
                    prefill_request, timeout=endpoint.timeout
                )
            except (LLMError, httpx.HTTPError) as exc:
                log.debug(
                    "prefill bench failed for %s on %s: %s", model.id, result.address, exc
                )
            else:
                elapsed = time.monotonic() - started
                # The prompt token count comes from the server or not at all: a guessed
                # count would grade endpoints against different rulers. The <=8 decoded
                # tokens inside `elapsed` are noise against ~3k of prefill.
                prompt_tokens = completion.usage.prompt_tokens if completion.usage else 0
                if prompt_tokens and elapsed > 0:
                    result.prefill_tok_per_sec[model.id] = round(prompt_tokens / elapsed, 1)
            if progress is not None:
                progress("bench", done, len(targets))


#: `owned_by` as each server spells itself. Cheaper and more reliable than inferring
#: from the shape of the payload, and it is already in the response we parse.
_OWNERS = {
    "vllm": "vllm", "llamacpp": "llama.cpp", "llama.cpp": "llama.cpp", "tensorfold": "tensorfold",
}


#: One `vllm:cache_config_info` line's label set.
_VLLM_CACHE_INFO = re.compile(r"^vllm:cache_config_info\{([^}]*)\}", re.M)
_METRIC_LABEL = re.compile(r'(\w+)="([^"]*)"')


class PoolReading(NamedTuple):
    """What a server says about the KV cache its requests share.

    ``note`` is why there is no number when there is none -- "`/metrics` returned 404"
    -- so the window notice can name the cause instead of only the fallback.
    """

    tokens: int | None
    shared: bool = True
    note: str = ""


def _vllm_pool(metrics: str) -> PoolReading:
    """The pool from vLLM's `/metrics` text.

    `kv_cache_size_tokens` where the version has it. Every version recorded so far also
    labels `num_gpu_blocks` and `block_size` on the same line, and their product is the
    pool to within a block (1,331 x 1,600 = 2,129,600 against 2,129,742 on the recorded
    0.28 box) -- so a version without the first label still says the answer.
    """
    match = _VLLM_CACHE_INFO.search(metrics)
    if not match:
        return PoolReading(None, True, "`/metrics` has no vllm:cache_config_info")
    labels = dict(_METRIC_LABEL.findall(match.group(1)))
    with contextlib.suppress(ValueError):
        if labels.get("kv_cache_size_tokens"):
            return PoolReading(int(labels["kv_cache_size_tokens"]))
        if labels.get("num_gpu_blocks") and labels.get("block_size"):
            return PoolReading(int(labels["num_gpu_blocks"]) * int(labels["block_size"]))
    return PoolReading(None, True, "vllm:cache_config_info carries no cache size")


async def measure_kv_pool(
    client: httpx.AsyncClient, url: str, server: str | None
) -> PoolReading:
    """How many tokens of KV cache the server really has, and whether requests share it.

    The advertised window is what one request may ask for, not what the GPU can hold
    once other requests are running. ramp used to stand in a flat 65,536 cap for that
    unknown -- safe, and on a box whose cache holds 2,129,742 tokens (eight full
    262,144-token requests at once, measured) it threw three quarters of the window
    away and summarised a long turn every four minutes. Never raises: a server that
    does not answer is a server that did not say, and the caller keeps its fallback.

    - vLLM: `vllm:cache_config_info` on `/metrics` (`_vllm_pool`), one pool shared by
      every running request.
    - llama.cpp: `/slots` gives each slot's context. Slots that each report the whole
      `n_ctx` share one unified pool; slots whose contexts add up to `n_ctx` are split,
      each its own.
    - tensorfold: nothing to read; its pool is its window (`registry._ceiling`).
    - Anything else: SGLang's `/server_info` is read for `max_total_num_tokens`, its KV
      pool, when it is there -- the field is not in SGLang's documented response, so
      its absence is ordinary and costs one 404.
    """
    if server == "tensorfold":
        # Its pool *is* its window: preallocated at load, shared by every request, each
        # reserving prompt plus `max_tokens`. `_ceiling` divides the window itself, so
        # there is nothing to ask -- and no endpoint to ask it of.
        return PoolReading(None, True, "")
    try:
        if server == "vllm":
            response = await client.get(f"{url}/metrics")
            if response.status_code != 200:
                return PoolReading(None, True, f"`/metrics` returned {response.status_code}")
            return _vllm_pool(response.text)
        if server == "llama.cpp":
            props = (await client.get(f"{url}/props")).json()
            total = int((props.get("default_generation_settings") or {}).get("n_ctx") or 0)
            slots_response = await client.get(f"{url}/slots")
            slots = slots_response.json() if slots_response.status_code == 200 else None
            if not total:
                return PoolReading(None, True, "`/props` reports no n_ctx")
            if not isinstance(slots, list) or not slots:
                # `/slots` can be switched off; one slot is unambiguous without it.
                if props.get("total_slots") == 1:
                    return PoolReading(total)
                return PoolReading(None, True, "`/slots` is off and there is more than one slot")
            per_slot = [int(s.get("n_ctx") or 0) for s in slots if isinstance(s, dict)]
            if per_slot and all(n == total for n in per_slot):
                return PoolReading(total)
            return PoolReading(max(per_slot), False) if per_slot else PoolReading(None)
        response = await client.get(f"{url}/server_info")
        if response.status_code == 200:
            info = response.json()
            tokens = info.get("max_total_num_tokens") if isinstance(info, dict) else None
            if isinstance(tokens, int) and tokens > 0:
                return PoolReading(tokens)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
        log.debug("could not read KV capacity from %s: %s", url, exc)
        return PoolReading(None, True, f"could not read the cache size ({type(exc).__name__})")
    return PoolReading(None, True, "the server reports no cache size")


async def tgi_window(client: httpx.AsyncClient, url: str) -> int | None:
    """Text Generation Inference's per-request window: `max_total_tokens` on `/info`,
    which its OpenAPI schema lists as required. Used only when `/v1/models` named none."""
    try:
        response = await client.get(f"{url}/info")
        if response.status_code != 200:
            return None
        info = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("no /info on %s: %s", url, exc)
        return None
    total = info.get("max_total_tokens") if isinstance(info, dict) else None
    return total if isinstance(total, int) and total > 0 else None


def _guess_server(models: Sequence[ModelInfo]) -> str | None:
    """Best-effort server identification from the model list.

    `owned_by` first, because servers say their own name there: vLLM writes "vllm" and
    llama.cpp writes "llamacpp". Collapsing everything that is not Ollama into
    "openai-compatible" -- which is what this did -- loses the one distinction that
    changes how a payload should be read, since llama.cpp reports its context window in
    a different place.
    """
    if not models:
        return None
    for model in models:
        named = _OWNERS.get((model.owned_by or "").lower())
        if named:
            return named
    if any(m.digest for m in models):
        return "ollama"
    if any(m.context_window for m in models):
        return "openai-compatible"
    return None
