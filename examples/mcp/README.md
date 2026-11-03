---
title: MCP servers
tags: [extensibility]
needs: [none]
tested-by: tests/examples/test_mcp.py
---
# MCP servers

## What

An MCP server is a process (or an HTTP endpoint) that lists tools and runs them.
Waive registers one with `waive mcp add`, connects to every registered server as a
session starts, and puts each tool in the registry under `<server>__<tool>` -- so
`calc`'s `add` reaches the model as `calc__add`, alongside the built-ins and gated
by the same permission check as a shell command. Connection happens in the
background: a server that is slow or dead delays its own tools, not the session.

This example registers the stdio server in `workspace/`, lists what it offers, and
registers a second server reached over HTTP with an OAuth login.

## Files

- [workspace/calc_server.py](workspace/calc_server.py) -- a stdio JSON-RPC server
  with two tools, `add` and `multiply`; standard library only
- [home/profiles/default/mcp_servers.yaml](home/profiles/default/mcp_servers.yaml) --
  the registry `waive mcp add` writes, under `~/.ramp/profiles/<profile>/`

## Run

Register the server. `add` takes the name, the executable and its arguments; nothing
is spawned yet, and the entry is written to the profile's `mcp_servers.yaml`.

```bash run id=add
waive mcp add calc python3 calc_server.py
```

```text output id=add
registered calc
```

Every session start connects to every enabled server, and so does `waive mcp list` --
it is the one `waive mcp` subcommand that does. `add`, `remove` and `login` only touch
the registry file; `list` spawns each server, prints how many tools came back and names
them, then disconnects. So the names below arrived over stdio from `calc_server.py`,
not from the file.

```bash run id=list
waive mcp list
```

```text output id=list
✓ calc — 2 tool(s)
calc__add  Add two numbers
calc__multiply  Multiply two numbers
```

An HTTP server takes `--url` instead of a command. With `--oauth`, Waive registers
the client itself and stores the grant; the endpoint is not contacted until you log
in.

```bash run id=http
waive mcp add docs --url https://mcp.invalid/mcp --oauth
```

```text output id=http
registered docs
waive mcp login docs
```

## What to expect

The registry after the first command -- the shape `waive mcp add` writes:

```yaml file=home/profiles/default/mcp_servers.yaml
servers:
- name: calc
  command: python3
  args:
  - calc_server.py
  env: {}
  enabled: true
```

The HTTP entry, with the trust tier written out. `trust` defaults to `full` for a
process you started and `untrusted` for an endpoint on the network; an untrusted
server's tool descriptions are capped in length and its results are framed as
untrusted content before the model sees them.

```yaml mcp
servers:
  - name: docs
    url: https://mcp.invalid/mcp
    auth: oauth
    trust: untrusted
    enabled: true
```

A server sees only the base environment allowlist plus what `--env` gives it, never
Waive's whole environment. `waive mcp remove <name>` unregisters one, and
`enabled: false` keeps the entry while skipping the connection.

## Variations

`waive mcp login` opens a browser at the server's authorization URL and waits for the
redirect, so it needs a person; `--no-browser` prints the URL instead.

```bash doc reason=interactive
waive mcp login docs
```

Any published server works the same way, whatever it is written in. This one is
fetched from PyPI, so the command is `uvx` and the argument is the package. The fetch
happens when a session first spawns the server, not here -- `add` writes a third entry
and contacts nothing:

```bash run id=published
waive mcp add fetch uvx mcp-server-fetch
```

```text output id=published
registered fetch
```

Verified by `test_mcp_add_writes_the_shipped_registry`,
`test_mcp_list_starts_the_server_and_names_its_tools`,
`test_an_http_server_is_saved_with_its_oauth_flag`,
`test_a_published_server_is_registered_by_its_launcher`,
`test_a_scripted_turn_calls_a_tool_the_server_provides`.
