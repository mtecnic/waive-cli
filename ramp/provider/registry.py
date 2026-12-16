"""Provider registry -- resolves model references to endpoints (ARCH.md §1).

Holds the configured endpoints, owns their HTTP clients, and turns a
``provider/model`` reference into a request against the right server with the right
fallback chain behind it.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from ramp.config.schema import Config, ProviderConfig
from ramp.config.secrets import resolve_api_key
from ramp.error.retry import RetryPolicy
from ramp.error.types import ConfigError, LLMError, LLMErrorKind
from ramp.provider.cache import DiscoveryCache, DiscoveryResult
from ramp.provider.discovery import AutoDiscovery, normalise_address
from ramp.provider.endpoint import ChatRequest, Endpoint, ModelInfo
from ramp.provider.fallback import EndpointHealth, FallbackChain
from ramp.provider.gcloud import ADCRefresher
from ramp.provider.hosts import is_local_address
from ramp.provider.stream import Completion, StreamEvent
from ramp.provider.wire import Auth, wire_for
from ramp.provider.wire.bedrock import bedrock_auth
from ramp.util.log import get_logger

log = get_logger(__name__)

# Used when an endpoint reports no context window and none is configured. Deliberately
# conservative: under-estimating triggers compaction early, which is recoverable, while
# over-estimating produces a hard context-overflow error mid-task.
FALLBACK_CONTEXT_WINDOW = 8192

#: Servers whose KV cache always holds one request of the full advertised window, so an
#: unread pool is still known to be at least that -- and why, for the window notice.
_WHOLE_WINDOW_FITS = {
    "vllm": "vLLM guarantees one {window}-token request fits its KV cache",
    "tensorfold": "tensorfold's KV pool is its {window}-token window",
}

#: The window ramp stays within on a local box whose KV cache it cannot measure. It was
#: the cap for every local box; now only the unmeasurable ones. See `_ceiling`.
UNMEASURED_CAP = 65_536


@dataclass(slots=True)
class ResolvedModel:
    """A model reference resolved to a concrete endpoint and context window."""

    provider: str
    model_id: str
    endpoint: Endpoint
    context_window: int
    context_window_measured: bool
    #: The largest response the model will produce, when its listing says -- hosted
    #: providers cap it apart from the window. `None` for local servers.
    max_output: int | None = None
    #: What the server advertised for one request, when it said.
    advertised_window: int | None = None
    #: Why `context_window` is below that, in a sentence; empty when it is not.
    window_basis: str = ""
    #: Which role asked for this. Carried on the resolution rather than threaded through
    #: `stream`/`complete` as a parameter, because every call site already passes a
    #: ResolvedModel and none of them should have to learn a new argument.
    role: str = "main"

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model_id}"


class ProviderRegistry:
    """Manages endpoints and resolves model references against them."""

    def __init__(
        self, config: Config, cache_root: Path, *, scan_cache_root: Path | None = None
    ) -> None:
        self.config = config
        self._endpoints: dict[str, Endpoint] = {}
        self._discovery = AutoDiscovery(cache_root, config.discovery)
        self._discovered: dict[str, DiscoveryResult] = {}
        #: Configured providers that cannot be used, by name, with the reason.
        self.unavailable: dict[str, str] = {}
        # `waive scan` caches under the global home while a runtime's discovery caches
        # per profile -- two stores describing one network. Bench figures (prefill
        # speed above all) land only in the scan's store, so `discovery_snapshot`
        # consults it as a fallback when the composition root says where it is.
        self._scan_cache = DiscoveryCache(scan_cache_root) if scan_cache_root is not None else None
        # Shared across every chain this registry builds. See FallbackChain.__init__.
        self._health: dict[str, EndpointHealth] = {}
        # `resolve` runs every turn; a dead primary is said once per (role, ref).
        self._demotions_logged: set[tuple[str, str]] = set()

        for provider in config.providers:
            self.add(provider)

    # --- endpoint management -------------------------------------------------------

    def add(self, provider: ProviderConfig) -> Endpoint | None:
        """Register a provider. One whose key cannot be resolved is recorded as
        unavailable with the reason, and only a request that reaches it fails:
        `waive sessions` has no business needing OpenRouter's key."""
        try:
            api_key, _source = resolve_api_key(provider.api_key)
        except ConfigError as exc:
            log.warning("provider %s is not usable: %s", provider.name, exc)
            self.unavailable[provider.name] = str(exc)
            self._endpoints.pop(provider.name, None)
            return None
        self.unavailable.pop(provider.name, None)
        auth = Auth(api_key=api_key, region=provider.region)
        if provider.auth == "gcloud":
            auth.refresher = ADCRefresher().refresh
        elif provider.auth == "aws" or provider.api == "bedrock":
            bedrock_auth(auth, profile=provider.profile)
        endpoint = Endpoint(
            name=provider.name,
            url=provider.url,
            wire=wire_for(provider.api),
            auth=auth,
            timeout=float(provider.timeout),
            stall_timeout=float(provider.stall_timeout),
            streaming=provider.streaming,
        )
        self._endpoints[provider.name] = endpoint
        return endpoint

    async def probe_host(self, host: str, ports: list[int] | None = None) -> list[DiscoveryResult]:
        """Scan one address for OpenAI-compatible endpoints, without touching config.

        For pointing a session at a box that is not configured -- a model someone just
        started, or one borrowed for a single task. The staged scan is the same one
        `waive scan` uses, narrowed to a single host, so a bare address costs a handful
        of TCP probes and one HTTP request per survivor.
        """
        report = await self._discovery.scan(hosts=[host], ports=ports, deep=False, bench=False)
        return report.healthy

    def adopt(self, name: str, url: str) -> Endpoint:
        """Register an endpoint for this process only.

        Deliberately not written to config: a borrowed model should evaporate on
        restart, so a session pointed at a colleague's box cannot quietly become the
        machine's permanent default.
        """
        endpoint = self.add(ProviderConfig(name=name, url=url))
        assert endpoint is not None  # no key to resolve
        # Anything cached under this name describes a different endpoint.
        self._discovered.pop(name, None)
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

    async def discover_all(
        self, *, force: bool = False, stale_ok: bool = False
    ) -> dict[str, DiscoveryResult]:
        """Probe every configured provider, recording model lists and context windows.

        Concurrently. `discover_many` has existed since discovery was written and was
        called from nowhere, so this walked the endpoints one at a time -- each paying a
        full probe timeout before the next was tried, which on a machine with a box
        switched off is seconds of nothing.
        """
        names = [n for n, e in self._endpoints.items() if e.wire.name == "openai"]
        if stale_ok:
            self._discovery.on_refresh = self._refreshed
        results = await self._discovery.discover_many(
            [self._endpoints[name].url for name in names], force=force, stale_ok=stale_ok
        )
        native = [n for n in self._endpoints if n not in names]
        for name, result in zip(
            native,
            await asyncio.gather(*(self._discover(self._endpoints[n]) for n in native)),
            strict=True,
        ):
            self._discovered[name] = result
        for name, result in zip(names, results, strict=True):
            self._discovered[name] = result
            if result.healthy:
                log.info(
                    "discovered %s at %s: %d model(s)",
                    name,
                    self._endpoints[name].url,
                    len(result.models),
                )
            else:
                log.warning(
                    "provider %s at %s is down: %s",
                    name,
                    self._endpoints[name].url,
                    result.error,
                )
        return dict(self._discovered)

    def health(self) -> dict[str, bool]:
        """Each discovered provider, and whether it answered last time it was asked."""
        return {name: result.healthy for name, result in self._discovered.items()}

    def _refreshed(self, result: DiscoveryResult) -> None:
        """A background re-probe came back: it replaces the stale answer it was for."""
        for name, endpoint in self._endpoints.items():
            if normalise_address(endpoint.url) == result.address:
                self._discovered[name] = result

    async def models_for(self, name: str) -> list[ModelInfo]:
        result = self._discovered.get(name)
        if result is None:
            endpoint = self._endpoints.get(name)
            if endpoint is None:
                return []
            result = await self._discover(endpoint)
            self._discovered[name] = result
        return result.models

    async def _discover(self, endpoint: Endpoint) -> DiscoveryResult:
        """What ``endpoint`` serves.

        The OpenAI wire goes through discovery -- cached on disk, shared with `ramp
        scan`, and probing `/v1/models` unauthenticated is exactly right for a LAN box.
        A native wire lists through the endpoint itself: the listing lives at its own
        path, needs the key, and the shared probe client has neither, so a hosted
        provider came back "unhealthy, auth required" and every model on it fell to
        the 8,192-token default window.
        """
        if endpoint.wire.name == "openai" and endpoint.api_key is None:
            return await self._discovery.discover(endpoint.url)
        # A key means a hosted service: OpenAI's own listing is 401 without it, so the
        # unauthenticated probe reported "auth required" for a provider that was fully
        # configured. Listing through the endpoint sends the key; nothing is cached.
        try:
            models = await endpoint.list_models()
        except LLMError as exc:
            return DiscoveryResult(
                address=endpoint.url,
                healthy=False,
                discovered_at=time.time(),
                error=str(exc)[:300],
                auth_required=exc.kind is LLMErrorKind.AUTH,
            )
        return DiscoveryResult(
            address=endpoint.url,
            healthy=bool(models),
            models=models,
            server=endpoint.wire.name,
            discovered_at=time.time(),
        )

    def discovery_snapshot(self, provider_name: str) -> DiscoveryResult | None:
        """What is already known about one provider's endpoint. Never probes.

        Exists for the subagent rotation pool, which is computed once per process
        and must not pay a network round trip -- an endpoint nothing has discovered
        simply reports ``None`` and stays out of the rotation.

        A result carrying prefill figures wins over one without, because only
        ``waive scan --bench`` measures prefill and its results live in the shared
        scan cache -- an ordinary runtime discovery of the same endpoint is fresher
        but blind to speed, and freshness is not what rotation needs.
        """
        endpoint = self._endpoints.get(provider_name)
        live = self._discovered.get(provider_name)
        if live is not None and not live.healthy:
            # This process probed it and it did not answer. The disk cache never
            # expires -- measured on this machine, four entries were 9 to 15 days old
            # and still `healthy: true`, naming models that had moved -- so letting a
            # stale entry outrank a live failure is how a dead box stays in the subagent
            # rotation and every subagent there pays a failover to find out.
            return None
        candidates = [live]
        if endpoint is not None:
            candidates.append(self._discovery.cache.load(endpoint.url))
            if self._scan_cache is not None:
                candidates.append(self._scan_cache.load(endpoint.url))
        for result in candidates:
            if result is not None and result.prefill_tok_per_sec:
                return result
        return next((result for result in candidates if result is not None), None)

    # --- model resolution ----------------------------------------------------------

    async def resolve(self, ref: str | None = None, *, role: str = "main") -> ResolvedModel:
        """Resolve a ``provider/model`` reference into a concrete target.

        With no reference, takes the head of ``role``'s chain, and then the sole
        configured provider's first model -- which makes a single-endpoint setup work
        with no model configuration at all.
        """
        chain = self.config.model.role_chain(role)
        ref = ref or (chain[0] if chain else None)
        if ref is None:
            return await self._resolve_implicit(role)

        provider_name, model_name = self.config.resolve_model_ref(ref)
        endpoint = self._endpoints.get(provider_name)
        if endpoint is None:
            if provider_name in self.unavailable:
                raise LLMError(
                    LLMErrorKind.PROVIDER_ERROR,
                    f"provider {provider_name!r} is not usable: {self.unavailable[provider_name]}",
                )
            known = ", ".join(self.names) or "none configured"
            raise LLMError(
                LLMErrorKind.PROVIDER_ERROR,
                f"unknown provider {provider_name!r} (known: {known})",
            )

        if ref in chain and not await self._answers(provider_name):
            survivor = await self._survivor(chain, ref)
            if survivor is not None:
                if (role, ref) not in self._demotions_logged:
                    self._demotions_logged.add((role, ref))
                    log.info("%s: %s did not answer; resolving to %s", role, ref, survivor[0])
                ref = survivor[0]
                provider_name, model_name, endpoint = survivor[1:]

        return await self._resolve_on(endpoint, provider_name, model_name, role=role)

    async def refresh(self, resolved: ResolvedModel) -> ResolvedModel:
        """``resolved`` again, on the same endpoint and model.

        For a window that was a guess when the turn began and that the server has since
        stated. Not `resolve`: that may pick a different survivor mid-turn.
        """
        return await self._resolve_on(
            resolved.endpoint, resolved.provider, resolved.model_id, role=resolved.role
        )

    async def _answers(self, provider_name: str) -> bool:
        await self.models_for(provider_name)
        result = self._discovered.get(provider_name)
        return result is not None and result.healthy

    async def _survivor(
        self, chain: list[str], ref: str
    ) -> tuple[str, str, str, Endpoint] | None:
        """The first ref in ``chain`` after ``ref`` (then before it) whose endpoint answers.

        A dead primary used to resolve anyway: its window fell to
        `FALLBACK_CONTEXT_WINDOW` while `chain_for` sent every request to the next box,
        so a role ran on a 262k endpoint with an 8,192-token budget. The tool schemas
        alone took 3,517 of it, `trim_to_fit` dropped the task two tool rounds in, and
        the eval's subagents wandered until the 300s limit. The order is
        `readiness.assess`'s -- what the session reports is where it lands.
        """
        at = chain.index(ref)
        for candidate in [*chain[at + 1 :], *chain[:at]]:
            try:
                provider_name, model_name = self.config.resolve_model_ref(candidate)
            except ValueError:
                continue
            endpoint = self._endpoints.get(provider_name)
            if endpoint is not None and await self._answers(provider_name):
                return candidate, provider_name, model_name, endpoint
        return None

    async def _resolve_implicit(self, role: str = "main") -> ResolvedModel:
        if not self._endpoints:
            raise LLMError(
                LLMErrorKind.PROVIDER_ERROR,
                # Not `model.default`: that key is inert the moment `roles:` exists, so
                # the error told a new user to set something that may do nothing.
                "no providers configured -- run `waive setup`, or "
                "`waive providers add <name> --url <host:port>` if you know the address",
            )
        name, endpoint = next(iter(self._endpoints.items()))
        models = await self.models_for(name)
        if not models:
            raise LLMError(LLMErrorKind.PROVIDER_ERROR, f"provider {name!r} reported no models")
        return await self._resolve_on(endpoint, name, models[0].id, role=role)

    async def _resolve_on(
        self, endpoint: Endpoint, provider_name: str, model_name: str, *, role: str = "main"
    ) -> ResolvedModel:
        result = self._discovered.get(provider_name)
        if result is None:
            result = await self._discover(endpoint)
            self._discovered[provider_name] = result

        info = result.find_model(model_name) if result.healthy else None
        configured = self.config.provider_by_name(provider_name)

        max_output = None
        if info is not None:
            model_id = info.id
            window = info.context_window
            max_output = info.max_output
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
        if window is None and override is None and result.healthy:
            # Nothing listed a window -- or the model is not listed at all, which is
            # exactly when the guess is most likely wrong: a box that changed what it
            # serves while the config still names the old model. The server states its
            # window on `/tokenize` or when refused an impossible reply size, without
            # generating a token (`Endpoint.discover_window`). Asked once per model, and
            # only of a server that answered its listing: one that did not would only
            # time out, or -- scripted -- have a reply consumed by the probe. What the
            # endpoint learns mid-session is read here on the next resolve.
            window = endpoint.known_window(model_id) or await endpoint.discover_window(model_id)
            if window is not None and info is not None and info.context_window != window:
                info.context_window = window
                if endpoint.wire.name == "openai" and endpoint.api_key is None:
                    self._discovery.cache.store(result)
        measured = window is not None

        advertised = window if window is not None else FALLBACK_CONTEXT_WINDOW
        basis = ""
        if override is not None:
            # An explicit per-provider `context_window` is a deliberate decision -- the
            # operator opted in (or out) for this endpoint. It wins over everything.
            context_window = override
        else:
            context_window, basis = self._ceiling(provider_name, endpoint, result, advertised)
            if not measured:
                log.warning(
                    "no context window reported for %s/%s; assuming %d",
                    provider_name,
                    model_id,
                    FALLBACK_CONTEXT_WINDOW,
                )
            elif basis:
                log.info(
                    "%s/%s budget window %s of %s: %s",
                    provider_name, model_id, f"{context_window:,}", f"{advertised:,}", basis,
                )

        return ResolvedModel(
            provider=provider_name,
            model_id=model_id,
            endpoint=endpoint,
            context_window=context_window,
            context_window_measured=measured or override is not None,
            max_output=max_output,
            role=role,
            advertised_window=window,
            window_basis=basis,
        )

    def _ceiling(
        self,
        provider_name: str,
        endpoint: Endpoint,
        result: DiscoveryResult | None,
        advertised: int,
    ) -> tuple[int, str]:
        """The window ramp may actually spend on ``endpoint``, and why, if not all of it.

        The advertised window is what one request may ask for. On a local box what
        matters is the KV cache, shared by every request running at once -- a request
        filling the advertised window faulted a single-GPU vLLM engine in the field.
        ramp used to answer that with a flat 65,536 for every local box: safe, and on
        one whose cache holds 2,129,742 tokens it spent a quarter of a 262,144 window
        and summarised a long turn every four minutes. Now the cache is measured
        (`discovery.measure_kv_pool`) and divided among ramp's own requests that can
        land on the box at once. The flat number survives only where nothing can be
        measured, and an explicit `model.context_window_cap` still wins.

        Hosted endpoints are never capped: they do their own admission control, and
        capping Anthropic's 200k to 65,536 cost a window somebody was paying for.
        """
        if not is_local_address(endpoint.url):
            return advertised, ""
        cap = self.config.model.context_window_cap
        if cap is not None:
            if 0 < cap < advertised:
                return cap, f"model.context_window_cap is {cap:,}"
            return advertised, ""
        pool = result.kv_pool_tokens if result is not None and result.healthy else None
        if pool:
            sharers = self._sharers(provider_name) if result is not None and result.kv_pool_shared else 1
            fits = pool // sharers
            if fits < advertised:
                return fits, (
                    f"its KV cache holds {pool:,} tokens, shared by up to {sharers} of "
                    "Waive's requests at once"
                )
            return advertised, ""
        guarantee = _WHOLE_WINDOW_FITS.get(result.server or "") if result is not None else None
        if guarantee is not None:
            # vLLM will not start unless its cache holds one request of `max_model_len`
            # ("max seq len ... is larger than the maximum number of tokens that can be
            # stored in KV cache"), so an unread pool is still at least the advertised
            # window. The flat cap threw that guarantee away: a 262,144-token box whose
            # /metrics could not be read was held to 65,536. tensorfold preallocates a
            # pool of exactly the window, so the same arithmetic holds there.
            sharers = self._sharers(provider_name)
            if sharers <= 1:
                return advertised, ""
            return advertised // sharers, (
                guarantee.format(window=f"{advertised:,}")
                + f", shared by up to {sharers} of Waive's requests at once"
            )
        if advertised > UNMEASURED_CAP:
            why = result.kv_pool_note if result is not None and result.kv_pool_note else (
                "the server does not report its KV cache size"
            )
            return UNMEASURED_CAP, (
                f"{why}, so Waive stays at {UNMEASURED_CAP:,}; a per-provider "
                "context_window raises it"
            )
        return advertised, ""

    def _sharers(self, provider_name: str) -> int:
        """How many of ramp's own requests can run on ``provider_name`` at once.

        The main loop, the summariser, and up to `agent.max_subagents` subagents --
        counted for the roles whose primary is on this provider. With no role tree and
        one provider, every role lands on it.
        """
        sole = len(self.config.providers) == 1

        def on_it(role: str) -> bool:
            ref = self.config.model.primary(role)
            return ref.partition("/")[0] == provider_name if ref else sole

        count = (1 if on_it("main") else 0) + (1 if on_it("mechanical") else 0)
        count += self.config.agent.max_subagents if on_it("subagent") else 0
        return max(count, 1)

    # --- chat ----------------------------------------------------------------------

    def chain_for(self, primary: ResolvedModel) -> FallbackChain:
        """Build ``primary``'s role chain: the resolved endpoint first, then its backups.

        Each endpoint is paired with the model *it* serves. Keeping only the provider
        half of a configured ref -- which is what this did -- meant a failover asked the
        second box for the first box's model id, so `fallback_chain: [lan2/qwen3.6-27b]`
        requested a model lan2 does not have. The old test asserted endpoint order only,
        which is why it stayed quiet.
        """
        ordered = [primary.endpoint]
        models = {primary.endpoint.name: primary.model_id}
        seen = {primary.endpoint.name}
        for ref in self.config.model.role_chain(primary.role):
            try:
                provider_name, model_id = self.config.resolve_model_ref(ref)
            except ValueError:
                continue
            endpoint = self._endpoints.get(provider_name)
            if endpoint is not None and endpoint.name not in seen:
                seen.add(endpoint.name)
                ordered.append(endpoint)
                if model_id:
                    models[endpoint.name] = self._served_id(provider_name, model_id)
        for endpoint in ordered:
            self._health.setdefault(endpoint.name, EndpointHealth())
        return FallbackChain(
            ordered,
            models,
            self._health,
            RetryPolicy(max_attempts=self.config.model.retry_attempts),
        )

    def _served_id(self, provider_name: str, model_id: str) -> str:
        """The id ``provider_name`` actually answers to, given a ref's model half.

        Config refs carry the short name -- `lan/unsloth--Qwen3.8-27B-NVFP4` -- because
        that is what a person types and what a scan writes. vLLM serves it as
        `/app/models/unsloth--Qwen3.8-27B-NVFP4` and 404s on anything else.

        The primary has always been resolved through `find_model`; the fallbacks were
        not, so a failover sent the short name and the second endpoint refused a model
        it was serving. Same shape as the bug the docstring above describes, and just as
        invisible until an endpoint actually goes down.
        """
        result = self._discovered.get(provider_name)
        info = result.find_model(model_id) if result is not None and result.healthy else None
        return info.id if info is not None else model_id

    async def _warm_chain(self, role: str) -> None:
        """Discover every provider in ``role``'s chain, so `_served_id` can resolve.

        Cached per registry and again on disk with a TTL, so this costs one request per
        endpoint per five minutes -- and it happens before the failure, which is the
        only time it can be done cheaply. Discovering lazily at failover means an extra
        round-trip at the exact moment something is already broken.
        """
        for ref in self.config.model.role_chain(role):
            provider_name, _, _ = ref.partition("/")
            if provider_name in self._discovered or provider_name not in self._endpoints:
                continue
            with contextlib.suppress(LLMError, OSError):
                await self.models_for(provider_name)

    async def stream(
        self, request: ChatRequest, resolved: ResolvedModel | None = None
    ) -> AsyncIterator[StreamEvent]:
        """Stream a turn through the fallback chain for ``request.model``."""
        target = resolved or await self.resolve(request.model)
        request.model = target.model_id
        await self._warm_chain(target.role)
        async for event in self.chain_for(target).stream(request):
            yield event

    async def complete(
        self, request: ChatRequest, resolved: ResolvedModel | None = None
    ) -> Completion:
        target = resolved or await self.resolve(request.model)
        request.model = target.model_id
        await self._warm_chain(target.role)
        return await self.chain_for(target).complete(request)

    async def count_tokens(self, text: str, resolved: ResolvedModel) -> int | None:
        """Exact count from the serving endpoint, or None if it does not support it."""
        return await resolved.endpoint.count_tokens(text, resolved.model_id)
