# Design: the duration parser

Approved before implementation. The writer may not edit this file, and the hook in
`~/.ramp/config.yaml` is what makes that true rather than hoped for.

## What it does

`parse_duration(text)` turns `"90s"`, `"5m"`, `"2h"` into whole seconds.

## Acceptance criteria

1. `parse_duration("90s") == 90`
2. `parse_duration("5m") == 300`
3. `parse_duration("2h") == 7200`
4. A missing or unknown suffix raises `ValueError` naming the input.

## Failure modes this design does not cover

- Fractional durations (`"1.5h"`): out of scope; the criteria say whole seconds.
- The guard matches path prefixes as text in the tool arguments, so a program the
  agent runs that writes into `design/` from the inside is not caught. The gate is
  against the agent's own edits, not against arbitrary code it starts.
