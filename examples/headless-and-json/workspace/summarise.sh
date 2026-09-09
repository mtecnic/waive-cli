#!/bin/sh
# One task, one line of output: the summary event carries an explicit exit code, so a
# script never has to infer one from prose. Needs jq.
#
#   ./summarise.sh "add a docstring to check.py"
set -eu

ramp run --json --yes "$1" \
  | jq -r 'select(.type == "summary")
           | "\(.outcome) exit=\(.exit_code) changed=\(.files_changed | length)"'
