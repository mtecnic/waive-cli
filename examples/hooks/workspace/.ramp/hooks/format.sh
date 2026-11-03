#!/bin/sh
# A Waive post_tool hook: strip trailing whitespace from the file just written.
#
# Waive substitutes {path} with the call's `path` argument, shell-quoted, so this
# script takes it as $1 rather than parsing the JSON payload on stdin. post_tool
# cannot block -- the write has already landed -- so a formatter belongs here and a
# refusal belongs in pre_tool.
#
# Usage in ~/.ramp/config.yaml or .ramp.yaml (after `waive trust`):
#   hooks:
#     - event: post_tool
#       tools: [write_file, patch]
#       command: "sh .ramp/hooks/format.sh {path}"

set -eu
path="${1:-}"
[ -n "$path" ] || exit 0
[ -f "$path" ] || exit 0

tmp="$path.format-hook"
sed 's/[[:space:]][[:space:]]*$//' "$path" > "$tmp"
mv "$tmp" "$path"
