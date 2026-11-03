#!/bin/sh
# A waive user_prompt hook: put the current branch in front of the model.
#
# Stdout that parses as a JSON object may carry "context", which waive appends to the
# turn's prompt for the model to read. Anything else on stdout is shown as the hook's
# output instead. Exit 2 here would refuse to start the turn at all.
#
# Usage in ~/.ramp/config.yaml or .ramp.yaml (after `waive trust`):
#   hooks:
#     - event: user_prompt
#       command: "sh .ramp/hooks/inject-context.sh"

branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null) || branch="not a git repository"
printf '{"context": "current branch: %s"}\n' "$branch"
