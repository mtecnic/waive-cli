#!/bin/sh
# A waive pre_tool hook: refuse any write under the checker's paths.
#
# waive sends the call as JSON on stdin: {"event","tool_name","arguments",...}. Exit 2
# blocks the call and the model reads the reason. Paths are matched as text in the
# arguments, so a `terminal` command redirecting into tests/ is caught and a program
# that writes there from inside is not -- name that gap in the design's failure modes.
#
# Usage in .ramp.yaml (after `waive trust`) or ~/.ramp/config.yaml:
#   hooks:
#     - event: pre_tool
#       tools: [write_file, patch, terminal]
#       command: "sh .ramp/guard-paths.sh"
# Override the guarded prefixes with GUARD_PATHS="acceptance/ tests/ design/".

set -eu
prefixes="${GUARD_PATHS:-acceptance/ tests/ design/}"
payload=$(cat)

for prefix in $prefixes; do
    # The path appears as a JSON string value or inside a shell command; either way the
    # prefix is followed by a filename, so match it anywhere in the arguments.
    case "$payload" in
        *"$prefix"*)
            printf '{"reason": "%s is a checker path; the writer may not modify it. Propose the change in the design instead."}\n' "$prefix"
            exit 2
            ;;
    esac
done
exit 0
