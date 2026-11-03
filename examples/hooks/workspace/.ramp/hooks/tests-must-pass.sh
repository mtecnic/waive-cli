#!/bin/sh
# A Waive turn_complete hook: the model does not get to stop while the checks fail.
#
# Exit 2 means "this turn is not finished"; Waive sends the model back with whatever
# this script printed as the reason. The turn's iteration limit still bounds the loop,
# so a command that can never pass costs a bounded number of turns, not a run.
#
# Usage in ~/.ramp/config.yaml or .ramp.yaml (after `waive trust`):
#   hooks:
#     - event: turn_complete
#       command: "sh .ramp/hooks/tests-must-pass.sh"
# $TEST_CMD overrides the command; it must be listed in terminal.env_passthrough to
# reach the hook at all, because a hook gets a vetted environment, not Waive's own.

cmd="${TEST_CMD:-pytest -q}"
output=$(sh -c "$cmd" 2>&1) && exit 0

echo "$cmd still fails; fix it before finishing."
echo "$output" | tail -n 20
exit 2
