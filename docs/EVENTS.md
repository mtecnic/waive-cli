# The event stream

`waive run --json`, `waive goal --json` and `waive serve` speak newline-delimited JSON: one object per
line, each with a `type`. This page is the contract; `tests/test_wire_schema.py` fails when the code
and this page disagree.

Schema version: 1

## Compatibility

- `schema_version` on the opening `session` line changes only for an incompatible change: a field
  removed or renamed, or a meaning changed.
- New fields and new `type`s may appear in any release. Ignore what you do not know.
- Every line also carries `seq` (its position in the stream, from 0) and `ts` (UTC, ISO 8601,
  milliseconds), after its own fields.

## Stream framing

### `session`

First line. Fields: `schema_version`, `session_id`, `model`, `workdir`, `version` (Waive's own), `plan`.

### `attempt`

`waive run --until`: one per check. Fields: `number`, `passed`, `command`.

### `goal_turn`

`waive goal --json`: one per goal turn. Fields: `number`, `verified`, `text`, `files_changed`, `metric`.

### `summary`

Last line. Fields: `outcome` (`ok` · `error` · `iteration_limit` · `cancelled`), `exit_code`, `text`,
`files_changed`, `iterations`, `turns`, `prompt_tokens`, `completion_tokens`, `duration_ms`, `error`.

## Events

### `session_ready`

Once, when the session is ready: what it is carrying (skills, memory, hooks, trust).

Fields: `session_id`, `model`, `project_truncated`, `skill_count`, `memory_entries`, `tools`, `ignore_active`, `hooks`, `archive_pending`, `recovered`, `project_trust`.

### `hook`

A user hook ran.

Fields: `event`, `tool_name`, `blocked`, `output`.

### `turn_start`

One model request (iteration) of a turn is starting.

Fields: `session_id`, `iteration`, `model`.

### `text_delta`

Streamed answer text. May be dropped under back-pressure; `turn_complete.text` is authoritative.

Fields: `text`.

### `reasoning_delta`

Streamed thinking. Only with `--reasoning`.

Fields: `text`.

### `tool_call`

The model called a tool. Streamed calls are announced twice: first with the name, then with the arguments.

Fields: `call_id`, `name`, `arguments`.

### `tool_result`

What a tool returned.

Fields: `call_id`, `name`, `is_error`, `content`, `paths`, `metadata`, `duration_ms`.

### `permission`

A permission decision reached for a call.

Fields: `action`, `resource`, `tool_name`, `allowed`, `prompted`, `reason`, `findings`.

### `compaction`

History was compacted.

Fields: `messages_before`, `messages_after`, `tokens_before`, `tokens_after`, `method`.

### `doom_loop`

The loop detector advised the model.

Fields: `tool_name`, `repeat_count`.

### `checkpoint`

A git checkpoint was taken before the turn's first change.

Fields: `ref`, `files_tracked`.

### `turn_complete`

The turn finished. `text` is the full answer.

Fields: `session_id`, `text`, `iterations`, `prompt_tokens`, `completion_tokens`, `duration_ms`, `context_used`, `context_window`, `context_measured`, `files_changed`, `hit_iteration_limit`.

### `turn_cancelled`

The turn was cancelled.

Fields: `session_id`, `reason`.

### `error`

A turn-ending or reported error.

Fields: `kind`, `message`, `provider`, `status_code`, `retry_after`, `fatal`.

### `status`

A progress line (discovery, retries, warnings).

Fields: `text`, `level`.

### `session_preparing`

What the session is getting ready before its first request can go out: checking models,
reading the project, warming the model. It runs when the session opens, not on the first
prompt. The last one has an empty `stage` and the total `seconds`.

Fields: `session_id`, `stage`, `seconds`.
