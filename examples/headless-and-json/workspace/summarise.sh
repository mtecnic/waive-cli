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
