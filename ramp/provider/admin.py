"""One implementation of "change which model runs what", for both front ends.

The TUI and the CLI ask the same four questions -- what is out there, use this now,
make this a role's primary, drop this provider -- and until this module existed they
answered them separately. `providers remove` and `scan --prune` each carried their own
copy of "strip the dead refs and write the role tree", and a third was about to be
written for the TUI's model manager. `docs/CURRENT.md` known debt 9 counts ten concepts
implemented twice across the two front ends; this is the one that stopped growing.

The split is deliberate: `rows()` is pure and takes discovery results, so what the user
sees can be asserted without a terminal or a network, and the three mutating functions
are the only places a model decision reaches the config file.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ramp.config.schema import ROLES, Config
from ramp.config.write import remove_key, remove_list_entry, set_block
from ramp.provider.cache import DiscoveryResult
from ramp.util.log import get_logger

log = get_logger(__name__)

#: Which letter marks each role in a compact listing. Lower case for a role's primary,
#: upper case for a chain it merely appears in -- one column carries both facts because
#: a row is already wide with a vLLM model id in it.
ROLE_MARKS: dict[str, str] = {"main": "m", "subagent": "s", "mechanical": "k"}


@dataclass(frozen=True, slots=True)
class ModelRow:
    """One offerable model, or one provider that could not be asked."""

    provider: str
    url: str
    #: `provider/short_name`, or "" when the provider answered nothing.
    ref: str = ""
    context_window: int | None = None
    healthy: bool = True
    error: str = ""
    latency_ms: float = 0.0
    #: Roles whose *primary* this ref is.
    primary_for: tuple[str, ...] = ()
    #: Roles carrying it further down the chain.
    backup_for: tuple[str, ...] = ()

    @property
    def marks(self) -> str:
        """`m`/`s`/`k` for a primary, upper case for a fallback, in role order."""
        out = [
            ROLE_MARKS[role].upper() if role in self.backup_for else ROLE_MARKS[role]
            for role in ROLES
            if role in self.primary_for or role in self.backup_for
        ]
        return "".join(out)

    @property
    def selectable(self) -> bool:
        return self.healthy and bool(self.ref)


def rows(config: Config, results: dict[str, DiscoveryResult]) -> list[ModelRow]:
    """Every model worth offering, plus a row per provider that did not answer.

    A dead provider is a row rather than an omission: "nothing there" and "I did not
    look" are different facts, and a picker that simply drops an endpoint looks exactly
    like one that never had it configured. `waive models` already made that choice; this
    is the same list, shaped for a UI.
    """
    chains = {role: config.model.role_chain(role) for role in ROLES}
    out: list[ModelRow] = []
    for name, result in results.items():
        url = next((p.url for p in config.providers if p.name == name), result.address)
        if not result.healthy or not result.models:
            out.append(
                ModelRow(
                    provider=name,
                    url=url,
                    healthy=False,
                    error=result.error or "no models listed",
                )
            )
            continue
        for info in result.models:
            ref = f"{name}/{info.short_name}"
            out.append(
                ModelRow(
                    provider=name,
                    url=url,
                    ref=ref,
                    context_window=info.context_window,
                    latency_ms=result.latency_ms or 0.0,
                    primary_for=tuple(r for r in ROLES if chains[r][:1] == [ref]),
                    backup_for=tuple(r for r in ROLES if ref in chains[r][1:]),
                )
            )
    return out


def write_roles(path: Path, chains: dict[str, list[str]]) -> None:
    """Persist a role tree, removing the key outright when nothing is left.

    `set_block` with an empty mapping writes `roles:` with no body, which YAML reads as
    `None` and pydantic then rejects -- `model.roles Input should be a valid dictionary`.
    So tidying every provider away left a config that would not load at all, which is
    far worse than the state it was fixing. An *absent* `roles:` is valid: `role_chain`
    falls through to the pre-`roles` keys, and with those unset `resolve` picks
    implicitly from the first configured provider.
    """
    if chains:
        set_block(path, "model", "roles", chains)
    else:
        remove_key(path, "model", "roles")


def assign_role(path: Path, config: Config, role: str, ref: str) -> None:
    """Make ``ref`` ``role``'s primary, on disk and in the loaded config.

    Both, following `/archive`: a setting that needs a restart to take effect is one
    people assume did not work.
    """
    chains = config.model.chains_with_primary(role, ref)
    write_roles(path, chains)
    config.model.roles = chains
    log.info("%s now runs %s first", role, ref)


@dataclass(frozen=True, slots=True)
class DropOutcome:
    removed: bool
    #: Roles whose chain lost a ref, and what leads them now ("" when nothing is left).
    changed: dict[str, str]
    emptied: tuple[str, ...]


def drop_provider(path: Path, config: Config, name: str) -> DropOutcome:
    """Remove a provider and strip it from every role chain.

    **Stripped, never re-ranked.** The user deleted one endpoint; they did not ask
    `assign.suggest` to re-architect their routing, and silently reordering the roles
    they chose on purpose is the same overreach `_repair_roles` avoids when it repairs a
    dead role in memory.
    """
    before = {role: list(config.model.role_chain(role)) for role in ROLES}
    after = {
        role: [ref for ref in refs if ref.partition("/")[0] != name]
        for role, refs in before.items()
    }
    removed = remove_list_entry(path, "providers", name=name)
    if after != before:
        write_roles(path, {role: refs for role, refs in after.items() if refs})
        config.model.roles = {role: refs for role, refs in after.items() if refs}
    config.providers = [p for p in config.providers if p.name != name]
    return DropOutcome(
        removed=removed,
        changed={
            role: (after[role][0] if after[role] else "")
            for role in ROLES
            if after[role] != before[role]
        },
        emptied=tuple(role for role in ROLES if before[role] and not after[role]),
    )
