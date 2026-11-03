"""Whether this session can actually reach what it is configured to use.

`waive models` and `waive scan` have always checked this. A session never did: it logged
`runtime ready: ... providers=lan,lan2,lan23,lan39,lan33,lan42,lan42-8080` -- the
*configured* names, three of which had been unreachable for a fortnight -- and said
nothing to the user either way. Measured on this machine: 64 "provider is down"
warnings in September, 22 for a provider whose key was never exported, all of them in a
log file nobody opens.

The principle is already written down one module over, in `SessionReady`'s docstring:
"Skills and memory are injected into the system prompt silently; without this the user
has no way to know which ones are shaping the answers." It was applied to skills and
memory and not to the other two things that silently shape a session -- which endpoints
answered, and which model a role actually landed on.

Pure on purpose: `assess` takes a config and a set of discovery results and returns
what it found, so the whole of it is testable without a network, and the repair path in
`cli/runtime.py` is the only part that has to do I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ramp.config.schema import ROLES
from ramp.provider.assign import stale_refs
from ramp.provider.cache import DiscoveryResult


@dataclass(frozen=True, slots=True)
class RoleStatus:
    """Where one role actually landed, against where it was pointed."""

    role: str
    #: The first ref in the chain whose endpoint answered. None when none did.
    ref: str | None
    #: What the config named first, reachable or not.
    configured: str | None
    #: Refs ahead of `ref` that did not answer. A session runs on the first survivor,
    #: and until now did so without saying which.
    skipped: tuple[str, ...] = ()

    @property
    def reachable(self) -> bool:
        return self.ref is not None

    @property
    def demoted(self) -> bool:
        """The configured primary was not the one that answered."""
        return self.reachable and bool(self.skipped)


@dataclass(frozen=True, slots=True)
class Readiness:
    """What one session can reach, in the shape a status line needs."""

    up: tuple[str, ...] = ()
    down: tuple[str, ...] = ()
    roles: tuple[RoleStatus, ...] = ()
    #: Refs naming a model their endpoint does not serve (`assign.stale_refs`).
    stale: tuple[str, ...] = ()
    mcp_tools: int = 0
    mcp_servers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def unreachable_roles(self) -> tuple[RoleStatus, ...]:
        """Roles that were pointed somewhere and cannot get there.

        A role with no chain at all is not one of them: `ProviderRegistry.resolve`
        picks implicitly from the sole configured provider, which is what makes a
        single-endpoint setup work with no model configuration, and warning about it
        would make the supported case look broken.
        """
        return tuple(
            status for status in self.roles if status.configured is not None and not status.reachable
        )

    @property
    def degraded(self) -> bool:
        """Worth colouring as a warning: something the user would want to act on."""
        return bool(self.unreachable_roles or self.stale or self.down)

    def summary(self) -> str:
        """One line. Said every session, because "everything is fine" is information
        too -- a user who only hears from the harness when it is broken cannot tell a
        healthy session from a silent one."""
        parts = [f"{len(self.up)}/{len(self.up) + len(self.down)} providers"]
        main = next((s for s in self.roles if s.role == "main"), None)
        if main is not None and main.ref:
            parts.append(f"main {main.ref}")
        if self.mcp_tools:
            parts.append(f"{self.mcp_tools} MCP tool(s)")
        if self.down:
            parts.append(f"down: {', '.join(self.down)}")
        for status in self.unreachable_roles:
            parts.append(f"{status.role} has nothing reachable")
        for status in self.roles:
            if status.demoted:
                parts.append(f"{status.role} fell back to {status.ref}")
        if self.stale:
            parts.append(f"{len(self.stale)} ref(s) name a model their endpoint no longer serves")
        return " · ".join(parts)


def assess(
    role_chains: Mapping[str, Sequence[str]],
    results: Mapping[str, DiscoveryResult],
    provider_urls: Mapping[str, str],
    *,
    mcp_tools: int = 0,
    mcp_servers: Sequence[str] = (),
) -> Readiness:
    """What the session can reach, from discovery results it already has.

    ``results`` is keyed by provider name, as `ProviderRegistry.discover_all` returns
    it. A provider with no result at all counts as down: not having looked is not the
    same as being fine, and reporting it as fine is how three dead boxes stayed in a
    config for a fortnight.
    """
    healthy = {name for name, result in results.items() if result.healthy}
    up = tuple(sorted(healthy))
    down = tuple(sorted(set(results) - healthy))

    statuses: list[RoleStatus] = []
    for role in ROLES:
        chain = [ref for ref in role_chains.get(role, []) if ref]
        landed: str | None = None
        skipped: list[str] = []
        for ref in chain:
            provider = ref.partition("/")[0]
            if provider in healthy:
                landed = ref
                break
            skipped.append(ref)
        statuses.append(
            RoleStatus(
                role=role,
                ref=landed,
                configured=chain[0] if chain else None,
                skipped=tuple(skipped) if landed else (),
            )
        )

    live = [result for name, result in results.items() if result.healthy]
    refs = [ref for role in ROLES for ref in role_chains.get(role, [])]
    stale = tuple(stale_refs(refs, live, dict(provider_urls)))

    return Readiness(
        up=up,
        down=down,
        roles=tuple(statuses),
        stale=stale,
        mcp_tools=mcp_tools,
        mcp_servers=tuple(mcp_servers),
    )
