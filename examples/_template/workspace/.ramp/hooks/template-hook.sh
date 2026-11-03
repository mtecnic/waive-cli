#!/bin/sh
# A waive pre_tool hook. The call arrives as JSON on stdin:
#   {"event": "pre_tool", "tool_name": "write_file", "arguments": {"path": "..."}, ...}
# Exit 2 refuses the call and the model reads the reason on stdout; exit 0 lets it
# through. The path is matched as text in the payload, so a write anywhere under
# secret/ is refused whichever tool carries it.
payload=$(cat)
case "$payload" in
    *'"path": "secret/'* | *'"path":"secret/'*)
        printf '{"reason": "secret/ is off limits to the agent; ask a person to change it"}\n'
        exit 2
        ;;
esac
exit 0
