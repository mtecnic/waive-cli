"""Turning "here is what is on the network" into "here is what runs each role".

A scan produces a list of endpoints and models. What an operator actually needs is an
answer to three questions -- what runs the conversation, what runs subagents, what runs
compaction -- and a fallback for each, so no role dies while a live endpoint sits idle.

Doing that by hand is how config goes stale. The live config has named
``lan2/qwen3.6-27b`` in its fallback chain for long enough that lan2 stopped serving that
model, and nothing noticed, because a fallback is only exercised at the moment the
primary is already broken.

**Ranking is lexicographic, not a weighted score.** Every choice here is printed back to
the operator with the reason it was made, and "0.71 beat 0.68" is not a reason anyone can
argue with. A rule you can disagree with is worth more than a formula you cannot.

The three roles differ in what they are short of:

``main``
    Runs long, accumulates the whole conversation, and compacts when it cannot. The
    context window is the binding constraint; speed breaks ties.

``subagent``
    Runs *concurrently with the orchestrator*, several at a time. Measured on this
    hardware, aggregate throughput roughly triples from one concurrent request to three
    and then flattens while per-request latency doubles by eight -- and that knee belongs
    to one server. So the endpoint mattering more than the model: a subagent on the box
    the orchestrator is using is not parallelism, it is a queue.

``mechanical``
    Compaction summaries and prompt suggestions. Wants speed and wants to be out of
    everybody else's way -- *but its input is whatever ``main`` produced*, so it must be
    able to hold a transcript from main's window. Ranking it onto the smallest endpoint
    because the work is "small" is exactly backwards, and shipped: a 65,536 box was
    handed the summarising job for a 262,144 orchestrator and failed on every attempt
    once the session grew past 65k.

Floors are preferences, never disqualifications. A single-endpoint network gets all three
roles on the one endpoint and a note saying so, because refusing to assign a role is
worse than assigning it to the only thing there is.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ramp.config.schema import ROLES
from ramp.provider.cache import DiscoveryResult
from ramp.provider.hosts import is_local_address

#: Below this a model cannot hold ramp's system prompt plus one real turn, so it is not a
#: candidate for anything unless it is all there is.
MIN_USABLE_CONTEXT = 16384

#: A subagent investigates: it reads files, runs a build, reads the failure. Under this it
#: spends its life compacting instead of working.
SUBAGENT_CONTEXT_FLOOR = 65536

#: Decode speeds within this fraction of the fastest are treated as equal, and ranking
#: falls through to the context window instead.
#:
#: Measured, not chosen: the same endpoint benched 69.5, 78, 82, 83 and 87 tok/s across
#: five consecutive scans -- a 20% spread on an idle box, from queueing and prompt
#: processing rather than anything about the model. Ranking on the raw number let that
#: noise decide which machine ran subagents, and the answer changed between runs of a
#: command whose output an operator is being asked to approve.
SPEED_BAND = 0.10

#: Rotation membership: a subagent endpoint must prefill at least this fraction of the
#: fastest pool member's speed to receive round-robined work. Measured 2026-09-01: the
#: two NVFP4 boxes prefill within ~1.3x of each other and must rotate together, while
#: the AWQ box decodes in-band yet prefills 3-4x slower -- rotating onto it made a
#: 3-goal fan-out *slower* than queueing on one box. A fraction of the fastest rather
#: than SPEED_BAND's 10% quantisation because the good boxes differ by ~23% and still
#: belong in one pool. A module constant, not a config key: a knob nobody can set well
#: is worse than a constant with provenance.
PREFILL_SPREAD_FRACTION = 0.5

#: What each role is for, in one line, for anything that has to ask a person to choose.
#: Here rather than in a UI module because both the CLI wizard and the TUI picker ask the
#: same question, and two copies of an explanation drift into two different explanations.
ROLE_DETAIL: dict[str, str] = {
    "main": "the conversation -- wants the largest context window",
    "subagent": "delegated work -- runs in parallel, so wants its own endpoint",
    "mechanical": "compaction and suggestions -- must hold what main produces",
}


@dataclass(frozen=True, slots=True)
class Candidate:
    """One model on one endpoint, with everything ranking needs to know about it."""

    provider: str
    model_id: str
    address: str
    context_window: int = 0
    tokens_per_sec: float | None = None
    #: Prefill speed, measured separately because decode cannot predict it (see
    #: PREFILL_SPREAD_FRACTION). None when the bench has not run against this box.
    prefill_tok_per_sec: float | None = None
    server: str | None = None
    #: What to write in config for this model. vLLM reports ids like
    #: ``/app/models/unsloth--Qwen3.8-27B-NVFP4``, so the obvious ``provider/id`` gives
    #: ``lan//app/models/...`` -- which resolves, since `resolve_model_ref` splits on the
    #: first slash only, but is not what anyone would type or wants to read. The short
    #: name is used whenever it is unambiguous on that endpoint; `find_model` already
    #: matches on it.
    label: str = ""

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.label or self.model_id}"

    @property
    def short(self) -> str:
        return self.model_id.rsplit("/", 1)[-1]

    @property
    def speed(self) -> float:
        """Unbenchmarked models sort last rather than first."""
        return self.tokens_per_sec if self.tokens_per_sec is not None else -1.0

    def band(self, fastest: float) -> int:
        """``speed`` quantised so bench noise cannot decide a placement.

        Unmeasured stays below every measured band rather than landing in the slowest
        one -- "we do not know" is not "it is slow".
        """
        if self.tokens_per_sec is None or fastest <= 0:
            return -1
        return int(self.tokens_per_sec / fastest / SPEED_BAND)

    def prefill_band(self, fastest: float) -> int:
        """Prefill speed quantised the same way, for the subagent ordering."""
        if self.prefill_tok_per_sec is None or fastest <= 0:
            return -1
        return int(self.prefill_tok_per_sec / fastest / SPEED_BAND)


@dataclass(frozen=True, slots=True)
class RoleChain:
    """A role's primary and its ordered fallbacks, with why the primary won."""

    role: str
    refs: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def primary(self) -> str | None:
        return self.refs[0] if self.refs else None


def name_for(address: str, configured: dict[str, str] | None = None) -> str:
    """A short provider name for an address, preferring one the operator already chose.

    Renaming an endpoint the config already names would invalidate every ref pointing at
    it, so a configured name always wins. Generated names are ``lan<last octet>`` for
    private addresses, which stays stable as long as the DHCP lease does and reads as a
    machine rather than a URL.

    A generated name already claimed for a *different* address gets the port appended.
    One machine really does serve two engines on two ports -- vLLM on 8000, llama.cpp on
    8080 -- and the bare name made both of them ``lan42``: the scan's role refs pointed
    at the llama.cpp model while ``merge_list`` saw the name as already present and
    never wrote the second URL, so every session resolved the ref against the wrong
    port and silently failed over.
    """
    taken = configured or {}
    for name, url in taken.items():
        if _same_address(url, address):
            return name

    host = urlparse(address).hostname or address
    if host in ("127.0.0.1", "localhost", "::1"):
        base = "local"
    else:
        try:
            parsed = ipaddress.ip_address(host)
        except ValueError:
            # A hostname: its first label is a better name than anything we could invent.
            base = host.split(".")[0].replace("-", "") or "endpoint"
        else:
            base = (
                f"lan{str(parsed).rsplit('.', 1)[-1]}"
                if isinstance(parsed, ipaddress.IPv4Address)
                else "endpoint"
            )
    if base in taken:
        return f"{base}-{urlparse(address).port or 80}"
    return base


def names_for(
    addresses: Sequence[str], configured: dict[str, str] | None = None
) -> dict[str, str]:
    """Name every address in one batch, so two ports on one host cannot share a name.

    ``name_for`` can only see collisions with what is already configured; two
    *unconfigured* endpoints on the same host would each generate the bare name. Naming
    them together threads each assignment into the taken set for the next, so the batch
    comes out distinct. Assignment runs over the *sorted* addresses, not input order:
    the scan table, the written entries and the role refs each name the batch
    themselves, and if input order chose who kept the bare name they could disagree.
    """
    taken = dict(configured or {})
    names: dict[str, str] = {}
    for address in sorted(set(addresses)):
        name = name_for(address, taken)
        names[address] = name
        taken.setdefault(name, address)
    return names


def _same_address(left: str, right: str) -> bool:
    a, b = urlparse(left), urlparse(right)
    return (a.hostname, a.port or 80) == (b.hostname, b.port or 80)


def candidates(
    results: Sequence[DiscoveryResult], configured: dict[str, str] | None = None
) -> list[Candidate]:
    """Flatten a scan into rankable candidates: healthy endpoints on this network.

    Hosted endpoints are left out here, at the one place the pool is built, so no
    ranking above can place one. Routing to a hosted model is an explicit act:
    `waive providers add NAME --role R --model ID`, or `/model`.
    """
    names = names_for([r.address for r in results if r.healthy], configured)
    found: list[Candidate] = []
    for result in results:
        if not result.healthy or not is_local_address(result.address):
            continue
        provider = names[result.address]
        shorts = [m.short_name for m in result.models]
        for model in result.models:
            unique = shorts.count(model.short_name) == 1
            found.append(
                Candidate(
                    provider=provider,
                    model_id=model.id,
                    address=result.address,
                    context_window=model.context_window or 0,
                    tokens_per_sec=result.tokens_per_sec.get(model.id),
                    prefill_tok_per_sec=result.prefill_tok_per_sec.get(model.id),
                    server=result.server,
                    label=model.short_name if unique else model.id,
                )
            )
    return found


def _usable(pool: list[Candidate]) -> list[Candidate]:
    """Drop models too small to run anything, unless that would leave nothing."""
    big_enough = [c for c in pool if c.context_window >= MIN_USABLE_CONTEXT]
    return big_enough or pool


def _prefer(pool: list[Candidate], addresses: set[str]) -> list[Candidate]:
    """Candidates not on ``addresses``, or the whole pool if that empties it."""
    elsewhere = [c for c in pool if c.address not in addresses]
    return elsewhere or pool


def _fmt(number: int) -> str:
    return f"{number:,}"


def _speed_note(candidate: Candidate) -> str:
    if candidate.tokens_per_sec is None:
        return "not benchmarked"
    note = f"{candidate.tokens_per_sec:.0f} tok/s"
    if candidate.prefill_tok_per_sec is not None:
        note += f", prefill {candidate.prefill_tok_per_sec:.0f} tok/s"
    return note


def subagent_rotation(
    chain_refs: Sequence[str],
    lookup: Callable[[str], tuple[float | None, int]],
) -> list[str]:
    """Refs safe to round-robin concurrent subagents across.

    ``lookup(ref) -> (prefill_tok_per_sec | None, context_window)``. Membership:

    - ``context_window >= SUBAGENT_CONTEXT_FLOOR`` is a HARD floor here, unlike the
      ranking above where floors are preferences: a rotated-onto box is chosen at
      runtime with nobody watching, so "it was all there was" never applies.
    - prefill measured AND at least ``PREFILL_SPREAD_FRACTION`` of the fastest
      member's. Decode speed deliberately plays no part -- it cannot see the 3-4x
      prefill gap that made blind rotation slower than queueing.
    - If no member has prefill data, the answer is ``[chain head]`` alone: never
      rotate blind.

    Chain order is preserved, head first, so with a one-member pool the behaviour is
    exactly the pre-rotation behaviour.
    """
    measured: dict[str, tuple[float, int]] = {}
    for ref in chain_refs:
        prefill, window = lookup(ref)
        if prefill is not None:
            measured[ref] = (prefill, window)
    if not measured:
        return [chain_refs[0]] if chain_refs else []

    fastest = max(prefill for prefill, _ in measured.values())
    pool = [
        ref
        for ref in chain_refs
        if ref in measured
        and measured[ref][1] >= SUBAGENT_CONTEXT_FLOOR
        and measured[ref][0] >= PREFILL_SPREAD_FRACTION * fastest
    ]
    return pool or ([chain_refs[0]] if chain_refs else [])


def subagent_routing_note(
    roles: dict[str, list[str]], main: str | None, subagent: str | None,
    urls: dict[str, str],
) -> str | None:
    """Why subagents would run on the main agent's model, or None when they do not.

    Nothing said so before. With no `roles.subagent`, `role_chain` falls back to
    `model.default`; with one endpoint there is nowhere else to go; and either way the
    "parallel" subagents queued behind the orchestrator on the same box while the user
    believed a second model was doing the work. ``urls`` maps provider name to address.
    """
    if subagent is None or main is None:
        return None
    if subagent != main:
        main_box = urls.get(main.partition("/")[0])
        if main_box and urls.get(subagent.partition("/")[0]) == main_box:
            return (
                f"subagents run on {subagent}, on the same box as the main model, so they "
                "queue behind it"
            )
        return None
    if len(set(urls.values())) <= 1:
        why = "only one endpoint is configured"
    elif not roles.get("subagent"):
        why = "no model.roles.subagent is set"
    else:
        why = "model.roles.subagent names the main model"
    return (
        f"subagents run on the main model ({main}): {why} -- set model.roles.subagent "
        "or run `waive setup`"
    )


def suggest(
    results: Sequence[DiscoveryResult], configured: dict[str, str] | None = None
) -> dict[str, RoleChain]:
    """Propose a full role tree -- a primary and ordered backups for every role.

    Pure: the same scan always produces the same tree, which is what makes it testable
    without a network and reviewable by someone who disagrees with it.
    """
    pool = _usable(candidates(results, configured))
    if not pool:
        return {role: RoleChain(role, [], "nothing reachable") for role in ROLES}

    # Each role ranks *everything* reachable, so its backup list is complete. The
    # narrowed pools below only decide which candidate wins; they never decide what a
    # role is allowed to fall back to. Getting that wrong leaves a role with a single
    # entry and no failover at all, which is the situation this module exists to end.
    fastest = max((c.speed for c in pool), default=0.0)
    fastest_prefill = max(
        (c.prefill_tok_per_sec for c in pool if c.prefill_tok_per_sec is not None),
        default=0.0,
    )
    by_main = sorted(pool, key=lambda c: (c.context_window, c.band(fastest)), reverse=True)
    # Prefill leads the subagent order: a subagent's workload is big-prompt/short-
    # answer, so a box that prefills 3-4x slower belongs last in its chain however
    # well it decodes.
    by_sub = sorted(
        pool,
        key=lambda c: (c.prefill_band(fastest_prefill), c.band(fastest), c.context_window),
        reverse=True,
    )

    # --- main: the window is what runs out first --------------------------------------
    main = by_main[0]
    reason = f"largest context window ({_fmt(main.context_window)}) at {_speed_note(main)}"
    if len(pool) > 1 and main.speed >= max(c.speed for c in pool):
        reason += " -- also the fastest"

    # --- subagent: off the orchestrator's box, then fastest ---------------------------
    sub_pool = [c for c in by_sub if c.context_window >= SUBAGENT_CONTEXT_FLOOR] or by_sub
    subagent = _prefer(sub_pool, {main.address})[0]
    if subagent.address != main.address:
        sub_reason = (
            f"fastest endpoint the orchestrator is not on ({_speed_note(subagent)}, "
            f"{_fmt(subagent.context_window)} ctx) -- subagents run in parallel with it"
        )
    else:
        sub_reason = (
            f"{_speed_note(subagent)}; only one endpoint is reachable, so subagents "
            "will queue behind the orchestrator"
        )

    # --- mechanical: must fit main's transcript first, then be fast --------------------
    # The gate comes before speed: a summariser that does not fit fails every single
    # time, while a slow one merely takes longer. Ordered after `main` is chosen because
    # main's window is what defines "fits".
    by_mech = sorted(
        pool,
        key=lambda c: (c.context_window >= main.context_window, c.band(fastest),
                       c.context_window),
        reverse=True,
    )
    # Only spread across endpoints among those that can actually hold the transcript.
    fits = [c for c in by_mech if c.context_window >= main.context_window] or by_mech
    mechanical = _prefer(fits, {main.address, subagent.address})[0]
    if mechanical.context_window < main.context_window:
        mech_reason = (
            f"{_speed_note(mechanical)}; nothing reachable matches main's "
            f"{_fmt(main.context_window)} window, so long transcripts will be trimmed "
            "before summarising"
        )
    elif mechanical.address not in {main.address, subagent.address}:
        mech_reason = (
            f"the endpoint no other role is using, and it can hold main's "
            f"{_fmt(main.context_window)} window ({_speed_note(mechanical)})"
        )
    else:
        mech_reason = (
            f"fastest that can hold main's {_fmt(main.context_window)} window "
            f"({_speed_note(mechanical)})"
        )

    return {
        "main": _chain("main", main, by_main, reason),
        "subagent": _chain("subagent", subagent, by_sub, sub_reason),
        "mechanical": _chain("mechanical", mechanical, by_mech, mech_reason),
    }


def _chain(role: str, primary: Candidate, ranked: list[Candidate], reason: str) -> RoleChain:
    """Primary first, then every other candidate in this role's own preference order."""
    refs = [primary.ref]
    for candidate in ranked:
        if candidate.ref not in refs:
            refs.append(candidate.ref)
    return RoleChain(role, refs, reason)


def stale_refs(
    configured_refs: Sequence[str], results: Sequence[DiscoveryResult],
    providers: dict[str, str],
) -> list[str]:
    """Refs naming a model their endpoint does not serve, as printable complaints.

    This is the check that was missing. A fallback ref is only ever exercised once the
    primary has already failed, so a wrong one converts a recoverable outage into a hard
    stop, at the worst possible moment, having looked correct for months.
    """
    by_address = {r.address: r for r in results if r.healthy}
    complaints: list[str] = []
    for ref in configured_refs:
        provider, _, model = ref.partition("/")
        if not model:
            continue
        url = providers.get(provider)
        result = next(
            (r for a, r in by_address.items() if url and _same_address(a, url)), None
        )
        if result is None:
            continue
        if result.find_model(model) is None:
            serves = ", ".join(m.short_name for m in result.models) or "nothing"
            complaints.append(f"{ref} -- {provider} serves {serves}")
    return complaints
