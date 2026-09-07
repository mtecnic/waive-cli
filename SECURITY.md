# Security

## Reporting

Please report vulnerabilities privately through GitHub's private vulnerability
reporting on this repository, or by email to the author address in `pyproject.toml`.
Do not open a public issue for a security problem. You will get an acknowledgement
within a few days and a fix or a plan before anything is disclosed.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | yes |

## What ramp assumes

ramp is a local-first agent that runs on the owner's machine with the owner's
permissions. There is no OS sandbox by design; the boundaries are the permission
layer (`ramp/permission/`), the shell risk classifier, the protected-path registry,
the child-process environment allowlist, and the project-config trust gate. Each is
documented in `docs/CURRENT.md` and tested in `tests/`. A report that any of them can
be bypassed is a security report.

Things that are deliberately not defended against: a user who sets
`permission.mode: auto` and `accept_findings: [all]` has asked the model to run
anything; a model given a browser is given the network.
