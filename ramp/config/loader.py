"""Layered configuration loading (ARCH.md §8).

Precedence, highest first -- this is ARCH.md's stated order:

  1. Environment variables (``RAMP_`` prefixed)
  2. CLI arguments
  3. Per-project ``.ramp.yaml``
  4. Profile ``~/.ramp/profiles/<name>/config.yaml``
  5. Global ``~/.ramp/config.yaml``
  6. Built-in defaults

Note that env beating CLI args is unusual -- most tools let an explicit flag win over
the ambient environment. It is implemented as specified; ``_LAYER_ORDER`` is the single
place to change if that is ever revisited.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from ramp.config.migrate import migrate
from ramp.config.recovery import backup_corrupt_file
from ramp.config.schema import Config
from ramp.config.trust import clamp_permissions, project_trust, strip_gated
from ramp.error.types import ConfigError
from ramp.util.log import get_logger

log = get_logger(__name__)

ENV_PREFIX = "RAMP_"
PROJECT_CONFIG_NAMES = (".ramp.yaml", ".ramp.yml")

# Lowest precedence first; later layers overwrite earlier ones during the merge.
_LAYER_ORDER = ("defaults", "global", "profile", "project", "cli", "env")


def default_home() -> Path:
    """Root of ramp's state directory. ``RAMP_HOME`` relocates it (tests rely on this)."""
    override = os.environ.get(f"{ENV_PREFIX}HOME")
    return Path(override).expanduser() if override else Path.home() / ".ramp"


def global_config_path(home: Path | None = None) -> Path:
    return (home or default_home()) / "config.yaml"


def profile_config_path(profile: str, home: Path | None = None) -> Path:
    return (home or default_home()) / "profiles" / profile / "config.yaml"


def find_project_config(start: Path) -> Path | None:
    """Walk upward from ``start`` looking for a project config.

    Stops at a filesystem root or a ``.git`` directory, so a stray ``.ramp.yaml`` in a
    parent directory outside the project cannot leak in.
    """
    current = start.expanduser().resolve()
    for directory in (current, *current.parents):
        for name in PROJECT_CONFIG_NAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        if (directory / ".git").exists():
            break
    return None


def load_config(
    workdir: Path | None = None,
    profile: str | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    trusted: bool | None = None,
) -> Config:
    """Assemble the effective configuration from all layers.

    A project's ``.ramp.yaml`` is loaded in two parts. Its executable keys -- hooks,
    skill paths, providers, the archive remote, the web URL, plan-mode note patterns,
    the profile -- load only when the directory is trusted (`ramp/config/trust.py`;
    ``trusted`` forces the answer, None consults ``~/.ramp/trusted.yaml``). Everything
    else loads regardless. And a project may only *lower* ``permission.mode`` and may
    not add ``auto`` rules, trusted or not: the prompt is the user's last line of
    defence and ``git pull`` rewrites the file silently.
    """
    home = home or default_home()
    env = os.environ if env is None else env
    workdir = (workdir or Path.cwd()).expanduser().resolve()

    # The profile itself can be selected by any layer, so resolve it before loading
    # the profile layer. Later sources win, matching _LAYER_ORDER.
    global_raw = _read_yaml(global_config_path(home))
    project_path = find_project_config(workdir)
    project_raw = _read_yaml(project_path) if project_path else {}
    if project_raw:
        if trusted is None:
            report = project_trust(workdir, home, project_raw=project_raw, config_path=project_path)
            trusted = report is None or report.trusted
        if not trusted:
            project_raw = strip_gated(project_raw)
    cli_raw = dict(cli_overrides or {})
    env_raw = _env_layer(env)

    resolved_profile = (
        env_raw.get("profile")
        or cli_raw.get("profile")
        or project_raw.get("profile")
        or profile
        or global_raw.get("profile")
        or "default"
    )

    profile_raw = _read_yaml(profile_config_path(resolved_profile, home))
    if project_raw:
        project_raw = clamp_permissions(project_raw, deep_merge(global_raw, profile_raw))

    layers: dict[str, dict[str, Any]] = {
        "defaults": {},
        "global": global_raw,
        "profile": profile_raw,
        "project": project_raw,
        "cli": cli_raw,
        "env": env_raw,
    }

    merged: dict[str, Any] = {}
    for layer_name in _LAYER_ORDER:
        merged = deep_merge(merged, layers[layer_name])

    merged, migrated = migrate(merged)
    if migrated:
        log.info("configuration was migrated from an older schema")

    merged["profile"] = resolved_profile
    merged.setdefault("workdir", workdir)

    try:
        return Config.model_validate(merged)
    except Exception as exc:
        raise ConfigError(f"invalid configuration: {exc}") from exc


def deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` onto ``base``.

    Mappings merge key-wise; every other type replaces wholesale. Lists deliberately
    replace rather than concatenate -- a project that declares ``providers`` means
    *those* providers, not those plus whatever the global file happened to list.
    """
    result: dict[str, Any] = dict(base)
    for key, value in overlay.items():
        existing = result.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            result[key] = deep_merge(existing, value)
        else:
            result[key] = value
    return result


def _read_yaml(path: Path | None) -> dict[str, Any]:
    """Load a YAML mapping, recovering from corruption rather than crashing.

    A syntax error in a config file must never make ramp unstartable: the broken file
    is moved aside with a timestamp and an empty layer is returned.
    """
    if path is None or not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        backup = backup_corrupt_file(path)
        log.error("config %s is unparseable (%s); moved to %s", path, exc, backup)
        return {}

    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        backup = backup_corrupt_file(path)
        log.error("config %s is not a mapping; moved to %s", path, backup)
        return {}
    return loaded


def _env_layer(env: Mapping[str, str]) -> dict[str, Any]:
    """Build a config layer from ``RAMP_*`` environment variables.

    ``RAMP_AGENT__MAX_ITERATIONS=10`` sets ``agent.max_iterations``. The double
    underscore is the nesting separator, because single underscores already appear
    inside key names.

    A variable whose top-level segment is not a real config field is ignored with a
    warning rather than failing validation. The schema forbids unknown keys so that a
    typo in a config *file* is loud, but the environment is shared with everything
    else on the machine -- an unrelated ``RAMP_DEBUG=1`` must not make ramp
    unstartable.
    """
    known = set(Config.model_fields)
    layer: dict[str, Any] = {}
    for raw_key, raw_value in env.items():
        if not raw_key.startswith(ENV_PREFIX):
            continue
        suffix = raw_key[len(ENV_PREFIX) :]
        if suffix in ("HOME", "CONFIG"):  # reserved, not config keys
            continue

        path = [part.lower() for part in suffix.split("__") if part]
        if not path:
            continue
        if path[0] not in known:
            log.debug("ignoring %s: %r is not a configuration key", raw_key, path[0])
            continue

        cursor = layer
        for part in path[:-1]:
            nxt = cursor.setdefault(part, {})
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[path[-1]] = _coerce_scalar(raw_value)
    return layer


def _coerce_scalar(value: str) -> Any:
    """Turn an env string into a list/dict where it plainly is one, and leave the rest
    to pydantic.

    This used to map ``off``/``no``/``on``/``yes`` to booleans itself, the way YAML 1.1
    does -- which made ``RAMP_MODEL__REASONING=off`` unsettable, because ``off`` is one
    of that key's four legal values and arrived at the schema as ``False``. Found by an
    A/B run that simply could not start.

    Nothing is lost by stopping: pydantic already accepts ``true``/``yes``/``on``/``1``
    and their negatives for a `bool` field, and ``"10"`` for an `int`, so a raw string
    reaches every scalar field correctly typed. Only structured values need help, and
    they announce themselves with a bracket.
    """
    text = value.strip()
    if text.lower() in ("null", "none", ""):
        return None
    if text[:1] in ("[", "{"):
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError:
            return value
        return parsed if isinstance(parsed, (list, dict)) else value
    return value
