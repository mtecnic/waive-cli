# Security

## Reporting

Please report vulnerabilities privately, through **GitHub's private vulnerability
reporting**: the **Security** tab of this repository → **Report a vulnerability**. Do not
open a public issue for a security problem. You will get an acknowledgement within a few
days and a fix or a plan before anything is disclosed.

## Supported versions

Fixes land on the newest release only. Waive is pre-1.0 and moves quickly, so upgrading is
the supported path.

| Version | Supported |
|---|---|
| 0.5.x | yes |
| < 0.5 | no |

0.2.0 has two issues fixed in 0.3.0: a cloned repository's `.ramp.yaml` could lift
protections without being trusted, and failed tool spans could record tool output in
telemetry.

## What Waive assumes

Waive is a local-first agent that runs on the owner's machine with the owner's
permissions. Where one is available, the model's shell runs in a bubblewrap, Seatbelt
or container sandbox (`sandbox.backend`, `ramp/sandbox/`) that confines its writes to the
workspace and hides secrets. The other boundaries are the permission layer
(`ramp/permission/`), the shell risk classifier, the protected-path registry, the
child-process environment allowlist, and the project-config trust gate. Each is
documented in `docs/CURRENT.md` and tested in `tests/`. A report that any of them can
be bypassed, or the sandbox escaped, is a security report — and so is a way for a
project's config, a file's contents or a tool result to change what the user is asked
to approve.

Things that are deliberately not defended against: a user who sets
`permission.mode: auto` has asked the model to run anything short of the catastrophic
tier (deleting the workspace, a repository or a disk; force-pushing a protected branch),
which still asks, and `accept_findings: [all]` waives even that; a model given a
browser is given the network.

## What leaves the machine

Model requests go only to the providers you configure. Web search goes to the configured
`web.url`, and when that is the shipped public default, the first query asks first.
Telemetry is off unless you configure a sink, and records numbers and names, never text.
Nothing else is sent anywhere.
