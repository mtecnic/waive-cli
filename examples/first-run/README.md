---
title: First run
tags: [getting-started, providers]
needs: [none]
tested-by: tests/examples/test_first_run.py
---
# First run

## What

Going from an empty `~/.ramp` to an answered prompt. **`waive setup` is the command to
run first** -- it finds the OpenAI-compatible servers on the network, ranks them, assigns
the three roles and writes `~/.ramp/config.yaml`. It is an alias for `waive scan --auto`,
which is spelled out below because the flags explain what is happening: `scan` finds,
`--auto` ranks and assigns, `--yes` writes without asking. After either, `waive run` has
somewhere to send a request.

(`waive init` is a different thing despite the name: it writes a project instruction file
*by asking the model*, so it needs a working model already.)

Scanning is staged, which is why it is quick: the kernel's neighbour table names the
hosts worth probing, a TCP connect eliminates the dead ports, and only the survivors
are asked for `/v1/models`. The run below looked at 6 hosts across 13 ports and asked
one endpoint for its model list — that host count came from the author's network, and
yours will differ, because the list is whatever your kernel's neighbour table holds
plus anything in `discovery.scan_hosts`.

The address in this example is `192.0.2.10`, a documentation address from RFC 5737.
Nothing answers on it; substitute the address of your own server.

## Files

- [home/config.yaml](home/config.yaml) -- what `waive scan --auto --yes` wrote. It is
  the whole configuration: three roles pointing at the one endpoint that was found.

## Run

`waive setup` takes no flags but `--yes`, and does exactly what the longer form does:

```bash run id=setup
waive setup --yes
```

The same run, spelled out, is what the rest of this page describes:

```bash run id=scan
waive scan --auto --yes
```

```text output id=scan
1 endpoint(s) across 6 host(s) x 13 port(s)

name   address          model                  ctx  tok/s  connect
lan10  192.0.2.10:8000  Qwen3.8-27B-NVFP4  262,144     48      0ms

new endpoints
  lan10      http://192.0.2.10:8000

proposed roles
  main        lan10/Qwen3.8-27B-NVFP4
              largest context window (262,144) at 48 tok/s
  subagent    lan10/Qwen3.8-27B-NVFP4
              48 tok/s; only one endpoint is reachable, so subagents will queue
behind the orchestrator
  mechanical  lan10/Qwen3.8-27B-NVFP4
              fastest that can hold main's 262,144 window (48 tok/s)
…
```

That is the whole run, wrapped at 80 columns -- which is why the `subagent` reason
breaks across two lines here. The elided last line is `✓ wrote` and the path, which is
`~/.ramp/config.yaml` unless `RAMP_HOME` says otherwise.

Every role prints the reason it was ranked where it was, and the three reasons are
three different rules: `main` takes the largest context window, `subagent` prefers an
endpoint `main` is not on -- the measured throughput knee belongs to one server, so a
subagent sharing the orchestrator's box is a queue rather than parallelism -- and
`mechanical` takes what is left provided it can still hold what `main` produces. With
one endpoint reachable all three land on it, and each reason says so in its own terms.

Then a prompt. `--quiet` prints the final answer and nothing else, which is what makes
`waive run` usable in a pipe.

```bash run id=hello
waive run --quiet "say hello"
```

```text output id=hello
Hello. waive is wired up.
```

## What to expect

`waive scan --auto --yes` writes exactly this file, and the test that runs the command
above compares the two byte for byte:

```yaml file=home/config.yaml
providers:
  - {name: lan10, url: "http://192.0.2.10:8000"}

model:
  roles:
    main:
      - lan10/Qwen3.8-27B-NVFP4
    subagent:
      - lan10/Qwen3.8-27B-NVFP4
    mechanical:
      - lan10/Qwen3.8-27B-NVFP4
```

Names are derived from the address, so `192.0.2.10` becomes `lan10`; a second port on
the same host gets its own name rather than sharing one. The refs are short model
names, not the paths a vLLM box reports in `/v1/models` -- the endpoint is asked what
it serves and the ref is resolved against that answer.

Everything else is a default. There is no `model.default` key: an explicit `roles`
tree supersedes it, and `waive models` prints the tree it is using.

## Variations

`waive models` re-probes every configured provider and lists what each one serves with
the role it runs, so it is the command that tells you whether the config still matches
the network. It needs the endpoints to answer, so it is not run by the tests.

```bash doc reason=network
waive models
```

`waive tui` opens the interactive interface on the same runtime and the same
configuration. See [tui-basics](../tui-basics/).

```bash doc reason=interactive
waive tui
```

Verified by `test_scan_auto_writes_the_configuration_this_example_ships`,
`test_the_first_prompt_is_answered_by_the_assigned_role`.
