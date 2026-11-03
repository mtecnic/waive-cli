---
title: Telemetry and usage
tags: [observability]
needs: [none]
tested-by: tests/examples/test_telemetry_and_usage.py
---
# Telemetry and usage

## What

Three things in the agent carry a number worth keeping: a provider request (which
endpoint, how long, how many tokens), a tool call (which tool, how long, did it
error), and a turn (how many iterations, how much context). Each site says so once,
through `ramp/telemetry.py`, and every configured sink sees the same flat record.

There are two readers. `telemetry.sinks: [jsonl]` appends those records to
`~/.ramp/telemetry.jsonl` for anything that tails a file; `waive usage` reports the
totals Waive keeps in its own database for every completion, whether or not a sink is
configured. A record carries names, counts and durations -- never a prompt, a tool's
arguments or a model's text, which is what makes the file safe to ship somewhere else.

## Files

- [home/config.yaml](home/config.yaml) -- the JSONL sink and JSON logging, under
  `~/.ramp`

## Run

Do some work. Nothing about the command changes: the sink is configuration, and a
Waive with no sinks pays a dictionary build per span and nothing else.

```bash run id=run
waive run --quiet "say hello"
```

```text output id=run
hello
```

Then read the totals back. `--by` names the first column and what the rows group by:
`model` (the row key is `provider/model`), `day` or `session`. `--since` takes `24h`,
`7d`, `30d` or `all`. The other eight columns never change, and a `total` row closes
the table.

```bash run id=usage
waive usage --since all --by model
```

The first column is as wide as its widest key, so the block below starts the header at
`requests` and elides the per-model rows:

```text output id=usage
requests  failed  prompt  completion  cache read  cache write  reasoning  time
…
total
```

## What to expect

The configuration that turns the file on:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

# Spans and events to ~/.ramp/telemetry.jsonl, one record per line, flushed as each
# one ends. `telemetry.jsonl_path` moves the file; `otlp` needs ramp[otel] and
# telemetry.otlp_endpoint. With no sinks, Waive measures and discards.
telemetry:
  sinks: [jsonl]

# Waive's own log (~/.ramp/ramp.log) as one JSON object per line, for a pipeline
# that reads it. Still redacted.
logging:
  format: json
```

And what one turn writes to `~/.ramp/telemetry.jsonl`. A `span` carries a
`duration_ms` and an `ok`; an `event` is a fact with no duration. The request span
comes first, then the usage event for the completion it carried, then the turn:

```json output id=telemetry
{"kind": "span", "name": "provider.request", "ok": true}
{"kind": "event", "name": "usage"}
{"kind": "span", "name": "turn", "ok": true}
```

Every record also carries `ts` (wall clock, ISO-8601 UTC), a `session` key and an
`attrs` object -- `endpoint` and `model` on a request, `tool` on a tool call. The
`session` is filled in by the site that emits the record, and every record from a turn
carries it, so a request can be attributed without joining anything: the fallback chain
reads it off the request it is sending.

## Variations

`--by session` groups by run rather than model, which is how a single expensive
session is found. The same eight columns, under a session id -- the header is one line
in the terminal and split here for the same reason as above:

```bash run id=by-session
waive usage --since 30d --by session
```

```text output id=by-session
session
requests  failed  prompt  completion  cache read  cache write  reasoning  time
…
total
```

`waive usage` counts what the provider cost. `waive friction` counts what *Waive* cost --
how many tool calls failed, what refused them, which sessions ended on a failure with
nothing answered, and how far plan mode got. Every number is rows the store already had:
the report exists because a plan-mode failure sat in these tables for a fortnight with
nothing that would surface it.

```bash run id=friction
waive friction --since all
```

One turn of scripted work fails nothing, and a report with nothing to report says so
rather than printing an empty table:

```text output id=friction
no tool calls recorded in the last all
```

On a real store the first line is the totals, and the two tables below it rank the error
kinds and the individual failures -- with paths and filenames normalised, so one rule
that refused forty different files ranks as one row rather than forty. Every ranked row
carries when it was last seen, and rows older than a week are dimmed: a count with no
date on it is how a failure that was fixed a fortnight ago stays at the top of a table.

Verified by `test_a_turn_is_written_to_the_jsonl_sink`,
`test_usage_reports_the_completion_the_run_made`,
`test_by_session_keys_the_rows_on_the_run`,
`test_friction_reports_nothing_when_nothing_failed`.
