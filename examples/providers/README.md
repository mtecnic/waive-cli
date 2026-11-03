---
title: Providers and roles
tags: [providers]
needs: [none]
tested-by: tests/examples/test_providers.py
---
# Providers and roles

## What

A provider is a URL and, for a hosted service, a reference to a key. Everything local
is OpenAI-compatible, so adding a LAN box is one command with `--url`; Anthropic,
Gemini and Bedrock speak their own dialects behind the same seam, selected by `api`.

Routing is per role, not per process. `model.roles` maps `main`, `subagent` and
`mechanical` each to an ordered list of refs: the first is the primary and the rest
are *that role's* fallbacks. Trying the next endpoint costs nothing, so failover comes
first; `model.retry_attempts` only matters once every endpoint in the chain has
refused.

Addresses here are documentation addresses (RFC 5737). Nothing answers on them.

## Files

- [home/config.yaml](home/config.yaml) -- two local endpoints, a role tree with a
  fallback for each role, and `retry_attempts`
- [home/config.hosted.yaml](home/config.hosted.yaml) -- four hosted providers, one
  per wire, with keys referenced and never written

## Run

A local server needs a name and a URL. The command probes what it added and prints
the models, so a typo in the URL is visible immediately rather than at the first
prompt.

```bash run id=add-lan
waive providers add lan --url http://192.0.2.10:8000
```

```text output id=add-lan
✓ added lan (http://192.0.2.10:8000, openai) to
…
  key: unset
✓ http://192.0.2.10:8000 serves 1 model
    Qwen3.8-27B-NVFP4  262,144
route a role: waive providers add lan --role main --model <id>, or /model
lan/<id> in the TUI
```

The elided line is the config file the entry was written to. The last suggestion wraps
at 80 columns; it is one command, and `<id>` is one of the model ids just listed.

`--role` with `--model` puts a ref at the front of that role's chain, leaving the rest
of the chain in place. `--role` without `--model` is refused: a role has to point at
something.

```bash run id=add-role
waive providers add lan2 --url http://192.0.2.11:8000 --role subagent --model qwen3.6-35b
```

```text output id=add-role
✓ added lan2 (http://192.0.2.11:8000, openai) to
…
  key: unset
✓ subagent now runs lan2/qwen3.6-35b first
✓ http://192.0.2.11:8000 serves 1 model
    qwen3.6-35b  131,072
```

A hosted preset is one word when its environment variable is exported. The key never
goes on the command line: what is written to the config is the reference
`$ENV:OPENROUTER_API_KEY`, and the value stays in the environment.

```bash run id=add-hosted
waive providers add openrouter
```

```text output id=add-hosted
✓ added openrouter (https://openrouter.ai/api, openai) to
…
  key: from $OPENROUTER_API_KEY
✓ https://openrouter.ai/api serves 1 model
    qwen/qwen3-235b-a22b  262,144
…
```

`key: from $OPENROUTER_API_KEY` is the whole report on the credential: where to read
it, never a prefix of the value. The trailing elision is the same `route a role:`
suggestion `add-lan` printed.

`waive providers list` says where each key comes from and never what it is.

```bash run id=list
waive providers list
```

```text output id=list
name  url                     api     key
lan   http://192.0.2.10:8000  openai  unset
lan2  http://192.0.2.11:8000  openai  unset
```

Removing one takes it out of the file **and** out of any role that pointed at it. The
refs are stripped, never re-ranked: deleting an endpoint is not a request for new
routing. A provider is only ever removed by name, and the command asks first unless
`--yes` is given -- there is no undo for an edit to a file you hand-wrote.

```bash run id=remove
waive providers remove lan2 --yes
```

```text output id=remove
…
removing lan2 http://192.0.2.11:8000
  -   - name: lan2
  -     url: http://192.0.2.11:8000
  main loses a ref — now lan/Qwen3.8-27B-NVFP4
  subagent loses a ref — now lan/Qwen3.8-27B-NVFP4
  mechanical loses a ref — now lan/Qwen3.8-27B-NVFP4
✓ removed lan2 · 3 role(s) updated
```

All three roles are listed, not just `subagent`: `add-role` made `lan2` that role's
primary, and every other role carried it as a fallback, because a role's chain is the
whole reachable set behind its primary. The elided first line is the config path.

`waive scan --prune` offers the same removal for every configured endpoint that did not
answer the scan, one confirmation for all of them. It is opt-in and defaults to no,
because **a host that is merely switched off looks exactly like one that is gone** --
and hosted providers are never offered at all, since a LAN scan cannot reach them and
would otherwise propose deleting a working API key.

```bash doc reason=network
waive scan --prune
```

A box that changed address is re-pointed by naming it again. `merge_list` still refuses
to do this behind a scan's back -- a name written against one url while roles resolve
against another is how every ref once landed on the wrong port -- but naming both halves
yourself is a different act.

```bash doc reason=network
waive providers add lan --url http://192.0.2.12:8000
```

The same listing over the hosted configuration shows all four wires and the two ways
a credential is referenced -- an environment variable, the OS keyring. Bedrock is the
fourth wire and references nothing: it signs each request instead of carrying a key.

```bash run id=list-hosted
cp ~/.ramp/config.hosted.yaml ~/.ramp/config.yaml
waive providers list
```

```text output id=list-hosted
name        url                           api        key
openrouter  https://openrouter.ai/api     openai     from $OPENROUTER_API_KEY
anthropic   https://api.anthropic.com     anthropic  from keyring ramp/anthropic
gemini      https://generativelanguage.…  gemini     from $GEMINI_API_KEY
aws         https://bedrock-runtime.us-…  bedrock    unset
```

## What to expect

The local configuration, with a fallback under every role:

```yaml file=home/config.yaml
# Two OpenAI-compatible servers on the same network. The addresses are documentation
# addresses (RFC 5737); replace them with your own.
providers:
  - name: lan
    url: http://192.0.2.10:8000
  - name: lan2
    url: http://192.0.2.11:8000

model:
  # One ordered list per role. The first ref is the primary, the rest are that
  # role's fallbacks -- failover is per role, not per process.
  roles:
    main:
      - lan/Qwen3.8-27B-NVFP4
      - lan2/qwen3.6-35b
    subagent:
      - lan2/qwen3.6-35b
      - lan/Qwen3.8-27B-NVFP4
    mechanical:
      - lan2/qwen3.6-35b
      - lan/Qwen3.8-27B-NVFP4
  # Tried again only after every endpoint in the chain has refused. 1 disables it.
  retry_attempts: 2
```

`subagent` prefers an endpoint `main` is not on: the measured throughput knee belongs
to one server, so a subagent sharing the orchestrator's box is a queue rather than
parallelism. `mechanical` has to hold what `main` produces -- its input is main's
transcript -- so fitting main's window comes ahead of speed when it is ranked.

The hosted configuration:

```yaml file=home/config.hosted.yaml
# Hosted providers. `api` selects the wire: `openai` for anything OpenAI-compatible,
# `anthropic`, `gemini` and `bedrock` for the three that speak their own dialect.
# No key is written here -- `$ENV:NAME` is read from the environment at startup and
# `$KEYRING:service/user` from the OS keyring (needs `ramp[keyring]`).
providers:
  - name: openrouter
    url: https://openrouter.ai/api
    api_key: $ENV:OPENROUTER_API_KEY

  - name: anthropic
    url: https://api.anthropic.com
    api: anthropic
    api_key: $KEYRING:ramp/anthropic

  - name: gemini
    url: https://generativelanguage.googleapis.com
    api: gemini
    api_key: $ENV:GEMINI_API_KEY

  # Bedrock signs each request with SigV4 instead of carrying a key, so `auth: aws`
  # and a region take the place of `api_key`.
  - name: aws
    url: https://bedrock-runtime.us-west-2.amazonaws.com
    api: bedrock
    auth: aws
    region: us-west-2

model:
  roles:
    main:
      - anthropic/claude-sonnet-4-5
      - openrouter/qwen/qwen3-235b-a22b
    mechanical:
      - gemini/gemini-2.5-flash
```

Only the config-writing path is exercised hermetically here. The wires themselves are
covered against recorded traffic in `tests/fixtures/native/`, and end to end by
`tests/test_live_hosted.py` when keys are present.

## Variations

`waive discover` probes one address without touching the config, which is the quickest
way to find out what a box is actually serving.

```bash doc reason=network
waive discover 192.0.2.10:8000
```

`waive models` re-probes every configured provider and marks the role each ref runs.
It exits non-zero when a configured ref is not served -- a fallback naming a model
that moved looks correct right up until it is the only thing left.

```bash doc reason=network
waive models
```

In the TUI, `/model` switches for the session; given an address it scans that host's
known ports, offers what it serves, and borrows the choice for this session only.
Nothing is written to the config: a model borrowed from someone else's box must not
become this machine's default.

```bash doc reason=interactive
waive tui
```

Verified by `test_a_local_endpoint_is_a_name_and_a_url`,
`test_a_role_is_pointed_at_a_ref_without_losing_its_chain`,
`test_a_hosted_preset_writes_a_reference_and_never_the_key`,
`test_the_listing_says_where_the_key_is_and_never_what_it_is`,
`test_the_hosted_listing_names_every_wire`.
