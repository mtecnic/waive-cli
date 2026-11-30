"""A command that runs on another machine over ssh, and whether it outlives the link.

`ssh box python train.py` runs the job on ``box`` -- but only for as long as this
connection lasts. When the connection goes, the remote shell takes a hangup and the job
with it: on a foreground timeout (Waive kills the ssh), on ctrl+k, and for a background
process when Waive exits and stops what it started. A training run lost that way had
been the user's for hours. The fix belongs on the remote side -- `tmux new -d`, `nohup
… &`, `setsid` -- and the model only learns it if it is told, so `advice` says so in
the tool result. It advises; it never refuses (loop hygiene, invariant 16).

The text is the harness's own: nothing from the command is echoed into it.
"""

from __future__ import annotations

import re

from ramp.tool.shell_parse import parse

#: ssh options that take a value, so the word after them is not the host.
_VALUED = frozenset("BbcDEeFIiJLlmOoPpQRSWw")

#: Ways a remote command can detach itself from the connection that started it.
_DETACHES = re.compile(
    r"\b(?:tmux|screen|nohup|setsid|disown|systemd-run|daemonize)\b"
    r"|\bdocker\s+(?:run|compose\s+up)\b[^|;&]*\s-d\b"
    r"|\bsbatch\b|\bqsub\b"
)

#: How long a foreground remote command runs before its result carries the advice.
LONG_SECONDS = 60.0


def remote_command(command: str) -> str | None:
    """The command ``command`` hands to a remote shell over ssh, or None.

    None for an interactive login (`ssh box`) and for anything that is not ssh.
    """
    for segment in parse(command).segments:
        words = segment.words
        if not words or segment.program != "ssh":
            continue
        rest = list(words[1:])
        index = 0
        while index < len(rest):
            word = rest[index]
            if word == "--":
                index += 1
                break
            if not word.startswith("-") or word == "-":
                break
            # `-p 22`, but `-p22` carries its value, and `-tt` is two flags.
            if word[-1] in _VALUED and len(word) == 2:
                index += 1
            index += 1
        operands = rest[index:]
        if len(operands) >= 2:
            return " ".join(operands[1:])
    return None


def detaches(remote: str) -> bool:
    """Whether ``remote`` starts its work so that it survives the connection closing."""
    return bool(_DETACHES.search(remote))


def advice(command: str, *, background: bool = False, seconds: float = 0.0,
           timed_out: bool = False, detached: bool = False) -> str:
    """What to tell the model about a remote job tied to this connection, or "".

    Said when it matters: for a background process at once, since it will die with
    Waive; for a foreground one when it timed out, was moved to the background, or ran
    long -- not on every `ssh box ls`.
    """
    remote = remote_command(command)
    if remote is None or detaches(remote):
        return ""
    if background or detached:
        when = (
            "when Waive exits, because it stops the background processes it started"
        )
    elif timed_out:
        when = "now: the timeout closed the connection, and the remote job went with it"
    elif seconds >= LONG_SECONDS:
        when = "the moment this connection closes -- a timeout, ctrl+k, or a dropped network"
    else:
        return ""
    return (
        "\n[remote] This runs on another machine over ssh, and it lives only as long as "
        f"this connection: it ends {when}. For a job that must outlive the session, "
        "start it detached on the remote side and come back for it, e.g. "
        "`ssh HOST 'tmux new -d -s NAME \"COMMAND > ~/NAME.log 2>&1\"'`, then follow "
        "`ssh HOST tail -F ~/NAME.log` as a background process and `process` "
        "action='watch' it."
    )


__all__ = ["LONG_SECONDS", "advice", "detaches", "remote_command"]
