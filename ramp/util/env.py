"""What a child process is allowed to see of ramp's environment.

Every subprocess -- the agent's shell, MCP servers, hooks, cron delivery -- inherited
``os.environ`` whole. Measured on the box this was built on, that meant a keyring
password and a messaging token reached every command the model ran, and every MCP
server it started, whether or not they had any business seeing them. The shell-state
replay (`ramp/terminal/env.py`) already filtered secret *names* out of what the model
is shown, which made the leak invisible: the transcript looked clean while the child
had everything.

``child_env`` builds the environment instead of inheriting it: a vetted base of the
names a toolchain needs, plus whatever ``terminal.env_passthrough`` adds. Harness-owned
spawns -- git for checkpoints and worktrees, ripgrep, diagnostics -- keep ``os.environ``
on purpose: their argv is ramp's, not the model's, and git in particular needs its
credential helpers.

Modelled on hermes-agent ``tools/env_passthrough.py``.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping, Sequence
from typing import Literal

# Names whose values look like credentials. Matched case-insensitively. Shared with
# the shell-state replay, which keeps such names out of the model's view.
_SECRET_PATTERN = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|PRIVATE|SESSION_ID)",
    re.IGNORECASE,
)

#: Always passed through. Vetted by hand rather than by `is_secret`: `SSH_AUTH_SOCK`
#: and `XAUTHORITY` contain "AUTH" and are exactly what a toolchain needs.
#: `SSH_AUTH_SOCK` is here by decision -- without it `git fetch` over ssh breaks in the
#: ordinary private-dependency workflow; `!SSH_AUTH_SOCK` in the passthrough removes it.
BASE_NAMES: frozenset[str] = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM",
        "COLORTERM", "TMPDIR", "TMP", "TEMP", "TZ", "EDITOR", "VISUAL", "GIT_EDITOR",
        "PAGER", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "no_proxy", "all_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "PYENV_ROOT",
        "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "JAVA_HOME",
        "ANDROID_HOME", "ANDROID_SDK_ROOT",
        "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
        "RAMP_HOME",
    }
)

#: Families passed through whole: locale, XDG base dirs, node and brew installs.
BASE_PREFIXES: tuple[str, ...] = ("LC_", "XDG_", "NVM_", "HOMEBREW_")

#: Set for the agent's shell: it has no tty to prompt on or page through, and a git
#: that waits for a password there waits for the full timeout with no visible cause.
TERMINAL_EXTRA: Mapping[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
}

Passthrough = Sequence[str] | Literal["all"]


def is_secret(name: str) -> bool:
    """Whether an environment variable's *name* suggests a credential."""
    return bool(_SECRET_PATTERN.search(name))


def child_env(
    passthrough: Passthrough = (),
    *,
    extra: Mapping[str, str] | None = None,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The environment a child process gets.

    ``passthrough`` entries: an exact name always passes (listing it is consent); a
    glob passes only names that do not look like secrets; ``!NAME`` removes a base
    name; the string ``"all"`` passes everything, which is what every spawn did before.
    ``extra`` wins last. ``base`` defaults to the live environment and is injectable so
    tests never have to touch the process.
    """
    source = os.environ if base is None else base
    extra = extra or {}
    if passthrough == "all":
        return {**source, **extra}

    removed: set[str] = set()
    exact: set[str] = set()
    globs: list[str] = []
    for entry in passthrough:
        if entry.startswith("!"):
            removed.add(entry[1:])
        elif any(ch in entry for ch in "*?["):
            globs.append(entry)
        else:
            exact.add(entry)

    env: dict[str, str] = {}
    for name, value in source.items():
        if name in removed:
            continue
        if (
            name in BASE_NAMES
            or name.startswith(BASE_PREFIXES)
            or name in exact
            or (
                not is_secret(name)
                and any(fnmatch.fnmatchcase(name, pattern) for pattern in globs)
            )
        ):
            env[name] = value
    env.update(extra)
    return env


__all__ = ["BASE_NAMES", "BASE_PREFIXES", "TERMINAL_EXTRA", "Passthrough", "child_env", "is_secret"]
