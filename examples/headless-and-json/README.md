---
title: Headless runs and JSON output
tags: [headless, automation, loops]
needs: [none]
tested-by: tests/examples/test_headless_and_json.py
---
# Headless runs and JSON output

## What

`waive run` is the whole agent without an interface. With `--json` its event stream
becomes newline-delimited JSON on stdout and everything human goes to stderr, so a
script reads one object per line and never scrapes rich text. The last line is always a
`summary` carrying an explicit `exit_code`, which is the number to branch on -- an
outcome inferred from prose is an outcome guessed.

`--until` makes success objective. The command is run before the first attempt (if the
condition already holds there is nothing to do) and after every attempt; a failing
attempt hands the command's real output back to the model, because an agent cannot fix
what it cannot see. `--attempts` bounds it.

The condition runs through a shell with the PATH Waive inherited, so it is written
`python3` here and not `python`: on a machine with no `python` on PATH the condition
cannot pass, every attempt is spent, and the run ends at the budget with no sign that
the command was the problem.

`@path` in a prompt attaches a file. An image becomes an `[image: /abs/path]` marker in
the stored prompt and only turns into an `image_url` content part at the send site.

## Files

- [workspace/check.py](workspace/check.py) -- the `--until` condition: exit 0 once
  `greeting.txt` says hello
- [workspace/summarise.sh](workspace/summarise.sh) -- one task, one line, via `jq`.
  `jq` is not a Waive dependency, so the script is not executed by the tests; the `waive`
  command inside it is checked against the CLI tree like every other line here.
- [workspace/shot.png](workspace/shot.png) -- a 73-byte 1x1 PNG to attach

## Run

Every line is one object with a stable `type`. The block below names only the fields it
checks; the real lines carry more -- session ids, token counts, durations.

```bash run id=json
waive run --json "say hello"
```

```json output id=json
{"type": "session", "plan": false}
{"type": "turn_start", "iteration": 1}
{"type": "turn_complete", "iterations": 1}
{"type": "summary", "outcome": "ok", "exit_code": 0}
```

With `--until`, the loop keeps going while the command fails. Here the first attempt
changes nothing, `check.py` still exits 1, and the second attempt writes the file:

```bash run id=until
waive run --yes --until "python3 check.py" "write hello into greeting.txt"
```

```text output id=until
✗ attempt 1: `python3 check.py`
  ✓ created greeting.txt (1 lines, 6 bytes)
changed: greeting.txt
✓ attempt 2: `python3 check.py`
✓ `python3 check.py` passes after 2 attempt(s)
```

`--attempts` is the budget. When it runs out the run exits 1 and says which command is
still failing, so a CI step fails for a legible reason:

```bash run id=attempts
waive run --yes --attempts 1 --until "python3 check.py" "write hello into greeting.txt"
```

```text output id=attempts
✗ attempt 1: `python3 check.py`
✗ `python3 check.py` still failing after 1 attempts
```

`@shot.png` attaches the file. The run prints what it attached before it starts:

```bash run id=image
waive run "describe @shot.png"
```

```text output id=image
attached: shot.png
A one-pixel transparent PNG.
```

A vision turn also sends `enable_thinking: False`. A reasoning model shown a picture
spends its whole budget deliberating and returns `content: null`, so thinking is turned
off for exactly the turns that carry an image.

## What to expect

The condition:

```python file=workspace/check.py
#!/usr/bin/env python3
"""The condition `waive run --until` retries against: greeting.txt must say hello.

Exit 0 means done, and `--until` checks it before the first attempt as well as after
each one -- asking a model to fix working code is how working code stops working.
Anything printed here is handed back to the model verbatim on the next attempt, so
the message says what is wrong rather than that something is.
"""

from __future__ import annotations

import sys
from pathlib import Path

TARGET = Path("greeting.txt")


def main() -> int:
    if not TARGET.is_file():
        print(f"{TARGET} does not exist")
        return 1
    text = TARGET.read_text(encoding="utf-8").strip()
    if "hello" not in text.lower():
        print(f"{TARGET} says {text!r}, which does not contain 'hello'")
        return 1
    print(f"{TARGET} says {text!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

And the wrapper. `--json` on stdout is what makes this a pipe rather than a
screen-scrape: `jq` selects the one line that carries the outcome and the exit code.

```sh file=workspace/summarise.sh
#!/bin/sh
# One task, one line of output: the summary event carries an explicit exit code, so a
# script never has to infer one from prose. Needs jq.
#
#   ./summarise.sh "add a docstring to check.py"
set -eu

# One line, because the waive command has to survive being read back out of this file
# by tests/examples/corpus.py: a jq filter wrapped across lines leaves the shell
# tokeniser inside an unterminated quote.
FILTER='select(.type == "summary") | "\(.outcome) exit=\(.exit_code)"'

waive run --json --yes "$1" | jq -r "$FILTER"
```

## Variations

`jq` is not a dependency of Waive, so the wrapper is not run by the tests:

```bash doc reason=illustrative
sh summarise.sh "add a docstring to check.py"
```

`waive watch` re-runs the agent whenever the files matching a glob change. `{files}` in
the prompt is replaced with what changed. It does not terminate, so it is documented
rather than run:

```bash doc reason=long-running
waive watch '**/*.py' --prompt 'the tests for {files} may need updating' --yes
```

Verified by `test_the_json_stream_is_one_object_per_line_ending_in_a_summary`,
`test_the_shipped_wrapper_runs_a_real_ramp_command`,
`test_until_retries_until_the_command_passes`,
`test_the_attempt_budget_ends_the_run_with_exit_1`,
`test_an_attached_image_reaches_the_request_with_thinking_off`.
