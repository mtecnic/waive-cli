"""Config schema migration (ARCH.md §8).

A config written by an older ramp must keep working. Migrations run on load, before
validation, so a renamed key never surfaces as a mysterious "extra fields not
permitted" error to someone who has changed nothing.

Each migration takes the raw mapping and returns it updated. They are deliberately
total and side-effect-free: given any input, produce a valid-shaped output, and never
touch disk. The caller decides whether to write the migrated form back.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ramp.util.log import get_logger

log = get_logger(__name__)

CURRENT_VERSION = 1

Migration = Callable[[dict[str, Any]], dict[str, Any]]


def _v0_to_v1(raw: dict[str, Any]) -> dict[str, Any]:
    """Pre-versioned configs.

    The one real change so far: an early layout put provider entries at the top level
    under ``endpoints`` rather than in ``providers``.
    """
    if "endpoints" in raw and "providers" not in raw:
        endpoints = raw.pop("endpoints")
        if isinstance(endpoints, list):
            raw["providers"] = endpoints
            log.info("migrated config: endpoints -> providers")
    return raw


# Keyed by the version being migrated FROM.
MIGRATIONS: dict[int, Migration] = {
    0: _v0_to_v1,
}


def migrate(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Bring a raw config mapping up to the current version.

    Returns ``(config, changed)``. A config from a *newer* ramp is left untouched --
    dropping keys we do not understand would silently discard the user's settings.
    """
    version = raw.get("version")
    version = version if isinstance(version, int) else 0

    if version > CURRENT_VERSION:
        log.warning(
            "config version %d is newer than this Waive understands (%d); using it as-is",
            version,
            CURRENT_VERSION,
        )
        return raw, False

    changed = False
    while version < CURRENT_VERSION:
        migration = MIGRATIONS.get(version)
        if migration is None:
            break
        before = dict(raw)
        raw = migration(dict(raw))
        # Only report a change if one actually happened. A current-shaped config with
        # no version key runs through the migrations and comes out identical; saying
        # it "was migrated" would be a lie the caller may act on.
        changed = changed or raw != before
        version += 1
    # `version` is bookkeeping, not a setting; the schema forbids unknown keys.
    raw.pop("version", None)
    return raw, changed
