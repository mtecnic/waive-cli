"""Where a provider's API key comes from.

`api_key` in the config used to be a plain string or nothing, and `waive config` printed
it back. It may now also be a reference the file can safely carry:

- ``$ENV:NAME`` -- read from the environment at startup.
- ``$KEYRING:service/username`` -- read from the OS keyring through the optional
  `keyring` package (``ramp[keyring]``).

Plain text still works. One field rather than an `api_key_env` beside it, because two
keys for one fact is exactly the kind of debt docs/CURRENT.md already lists, and
because a reference in the file makes the config dump safe by construction: it prints
the reference, never the secret. There is no implicit layering -- ramp never writes
keys, so it has no store to fall back through; the reference the user wrote is the
one that is read.

Resolution happens once, in `ProviderRegistry.add`; `ProviderConfig.api_key` keeps the
reference. An unresolvable reference is a ConfigError that names the fix, the same
shape as the playwright message.

The `$ENV:` / `$KEYRING:` reference syntax follows deepseek-harness
(github.com/deepseek-ai/deepseek-harness, MIT).
"""

from __future__ import annotations

import os
from typing import Literal

from ramp.config.loader import ConfigError

Source = Literal["plain", "env", "keyring", "unset"]

ENV_REF_PREFIX = "$ENV:"
KEYRING_REF_PREFIX = "$KEYRING:"


def resolve_api_key(ref: str | None) -> tuple[str | None, Source]:
    """The key value and where it came from. Raises ConfigError with the fix."""
    if not ref:
        return None, "unset"
    if ref.startswith(ENV_REF_PREFIX):
        name = ref[len(ENV_REF_PREFIX):]
        value = os.environ.get(name)
        if not value:
            raise ConfigError(
                f"api_key refers to ${name}, which is not set in the environment; "
                f"export {name}=… or put the key in the config"
            )
        return value, "env"
    if ref.startswith(KEYRING_REF_PREFIX):
        service, _, username = ref[len(KEYRING_REF_PREFIX):].partition("/")
        try:
            import keyring  # type: ignore[import-not-found,unused-ignore]
        except ImportError as exc:
            raise ConfigError(
                "api_key uses $KEYRING: but the keyring package is not installed; "
                "install it with: uv pip install 'ramp[keyring]'"
            ) from exc
        value = keyring.get_password(service, username)
        if not value:
            raise ConfigError(
                f"no keyring entry for service {service!r} and user {username!r}; "
                f"store one with: keyring set {service} {username}"
            )
        return value, "keyring"
    return ref, "plain"


def describe_key(ref: str | None) -> str:
    """For `waive models` and `waive config`: where the key is, never what it is."""
    if not ref:
        return "unset"
    if ref.startswith(ENV_REF_PREFIX):
        name = ref[len(ENV_REF_PREFIX):]
        return f"from ${name}" + ("" if os.environ.get(name) else " (unset)")
    if ref.startswith(KEYRING_REF_PREFIX):
        return f"from keyring {ref[len(KEYRING_REF_PREFIX):]}"
    return "«set»"


__all__ = ["ENV_REF_PREFIX", "KEYRING_REF_PREFIX", "Source", "describe_key", "resolve_api_key"]
