#!/bin/sh
# A waive session_end hook: append one line per finished session.
#
# session_end cannot block -- the session is already over -- so a non-zero exit here
# is logged and nothing else. RAMP_SESSION_ID and RAMP_HOOK_EVENT are in the
# environment of every hook; the payload is on stdin as well.
#
# Usage in ~/.ramp/config.yaml or .ramp.yaml (after `waive trust`):
#   hooks:
#     - event: session_end
#       command: "sh .ramp/hooks/notify.sh"
# $NOTIFY_LOG chooses the file; it defaults to one in the project rather than the
# home directory, so a misconfigured hook cannot write somewhere surprising.

set -eu
log="${NOTIFY_LOG:-ramp-sessions.log}"
printf 'session %s ended\n' "${RAMP_SESSION_ID:-unknown}" >> "$log"
