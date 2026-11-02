"""OS-level confinement for the model's shell commands.

The risk classifier (`tool/shell_risk.py`) reads a command and decides whether to ask.
It is a guardrail written in Python against a language with a long tail, and AUTO now
runs nearly everything it flags. The sandbox is the boundary underneath it: whatever
the command turns out to do, it can write only the workspace, scratch, temp and tool
caches, and it cannot read the secrets ramp already refuses to show the model.

Backends (`select.choose`):

- `bwrap`     -- bubblewrap on Linux. Chosen by `auto` when installed and usable.
- `seatbelt`  -- `sandbox-exec` on macOS. Chosen by `auto` on Darwin.
- `container` -- one long-lived docker/podman container per runtime. Opt-in only.
- `none`      -- run as before, with a warning wherever the session reports status.

What this deliberately does not do, and why:

- **No network isolation yet.** A per-command network namespace makes a background dev
  server unreachable from the next command and blinds listener detection. A domain
  allowlist proxy is the planned follow-up (docs/ROADMAP.md).
- **No pid namespace.** The model's `kill <pid>`, `echo $!`, background processes and
  ramp's own listener detection all speak host pids.
- **Only the model's commands.** The user's `!cmd`, hooks, `--until` checks, MCP
  servers and ramp's own git calls are the user's and ramp's, and run as before.
"""

from __future__ import annotations

from ramp.sandbox.base import Launch, Sandbox
from ramp.sandbox.policy import SandboxPolicy
from ramp.sandbox.select import SandboxUnavailable, choose

__all__ = ["Launch", "Sandbox", "SandboxPolicy", "SandboxUnavailable", "choose"]
