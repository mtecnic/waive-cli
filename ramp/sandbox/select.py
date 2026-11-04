"""Which sandbox a runtime gets (`sandbox.backend`).

`auto` picks the platform's own and falls back to none with a reason the session and
`waive doctor` show. A backend named explicitly that cannot run is an error, not a
fallback: the user asked for confinement, and silently running unconfined instead is
the failure a sandbox exists to prevent.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ramp.sandbox import bwrap, seatbelt
from ramp.sandbox.base import Sandbox
from ramp.sandbox.container import ContainerSandbox, runtime_binary
from ramp.sandbox.policy import SandboxPolicy


class SandboxUnavailable(RuntimeError):
    """The configured backend cannot run here."""


INSTALL_HINT = {
    "linux": "install bubblewrap (apt install bubblewrap · dnf install bubblewrap · pacman -S bubblewrap)",
    "darwin": "sandbox-exec ships with macOS; it is missing from this system",
}


def choose(
    config: Any,
    policy: SandboxPolicy,
    *,
    workspace: Path,
    state_root: Path,
    platform: str | None = None,
) -> tuple[Sandbox | None, str]:
    """The sandbox to use and one line saying why. Raises `SandboxUnavailable` for an
    explicitly configured backend that cannot run."""
    platform = platform or sys.platform
    backend = getattr(config, "backend", "auto")
    if backend == "none":
        return None, "sandbox.backend is none: shell commands run with your full permissions"
    allowlist = getattr(config, "network", "open") == "allowlist"
    if allowlist and backend in ("container", "seatbelt"):
        raise SandboxUnavailable(
            f"sandbox.network: allowlist is not supported with the {backend} backend yet; "
            "use bwrap, or for a container pass [--network, none] in sandbox.container.args"
        )

    if backend == "container":
        container = getattr(config, "container", None)
        image = getattr(container, "image", None)
        if not image:
            raise SandboxUnavailable("sandbox.backend is container but sandbox.container.image is not set")
        binary = runtime_binary(getattr(container, "runtime", "auto"))
        if binary is None:
            raise SandboxUnavailable("sandbox.backend is container but neither docker nor podman is installed")
        sandbox = ContainerSandbox(
            policy=policy, image=image, binary=binary, workspace=workspace,
            state_root=state_root, args=list(getattr(container, "args", []) or []),
        )
        return sandbox, sandbox.describe()

    if backend in ("auto", "bwrap") and platform.startswith("linux"):
        reason = bwrap.probe()
        if reason is None:
            box = bwrap.Bubblewrap(policy, proxy_socket=(state_root / "egress.sock") if allowlist else None)
            return box, box.describe()
        if allowlist:
            raise SandboxUnavailable(f"sandbox.network: allowlist needs bwrap: {reason}")
        if backend == "bwrap":
            raise SandboxUnavailable(reason)
        return None, f"no sandbox: {reason}; {INSTALL_HINT['linux']}"

    if backend in ("auto", "seatbelt") and platform == "darwin":
        if allowlist:
            raise SandboxUnavailable("sandbox.network: allowlist is not supported on macOS yet")
        reason = seatbelt.available()
        if reason is None:
            belt = seatbelt.Seatbelt(policy)
            return belt, belt.describe()
        if backend == "seatbelt":
            raise SandboxUnavailable(reason)
        return None, f"no sandbox: {reason}"

    if backend == "auto":
        return None, f"no sandbox backend for {platform}: shell commands run with your full permissions"
    raise SandboxUnavailable(f"sandbox.backend {backend} does not run on {platform}")


__all__ = ["SandboxUnavailable", "choose"]
