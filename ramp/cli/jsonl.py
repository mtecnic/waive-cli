"""`waive run --json`: the event stream as newline-delimited JSON on stdout.

One object per line with a stable ``type``, deltas included by default so a consumer
can stream the text, ``--reasoning`` to include thinking, ``--quiet`` to keep only the
structural events. A ``session`` object opens the stream and a ``summary`` closes it
with an explicit ``exit_code``, so a scripter never has to infer one. Everything human
goes to stderr.

``turn_complete.text`` is authoritative: the actor drops a delta outright when nothing
has drained the queue within two seconds, so the concatenated deltas are not a
guaranteed complete text. Modelled on pi's `--mode json` (docs/json.md).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TextIO

from ramp.cli.headless import EventConsumer
from ramp.session import events as ev
from ramp.session.events import to_wire

#: How an outcome maps to a process exit code. 2 is typer's own usage error.
EXIT_CODES: dict[str, int] = {"ok": 0, "error": 1, "iteration_limit": 3, "cancelled": 130}


def outcome_for(
    *,
    complete: ev.TurnComplete | None,
    errored: bool,
    cancelled: bool = False,
    until_ok: bool | None = None,
) -> tuple[str, int]:
    """The run's outcome and exit code, from what the consumer observed."""
    if cancelled:
        outcome = "cancelled"
    elif errored or complete is None or until_ok is False:
        outcome = "error"
    elif complete.hit_iteration_limit:
        outcome = "iteration_limit"
    else:
        outcome = "ok"
    return outcome, EXIT_CODES[outcome]


@dataclass
class JsonRenderer(EventConsumer):
    """Writes each event as one JSON line. Never through rich: it wraps and highlights."""

    out: TextIO = field(default_factory=lambda: sys.stdout)
    show_reasoning: bool = False
    quiet: bool = False
    #: Line number in this stream, from 0. A consumer that sees a gap knows it lost a
    #: line; one that sees a repeat knows it reconnected.
    seq: int = 0

    def handle(self, event: ev.SessionEvent) -> None:
        if isinstance(event, ev.ReasoningDeltaEvent) and not self.show_reasoning:
            return
        if self.quiet and isinstance(event, (ev.TextDeltaEvent, ev.ReasoningDeltaEvent)):
            return
        self.emit(to_wire(event))

    def emit(self, obj: dict[str, Any]) -> None:
        """One line, flushed: `| jq -c` reads it the moment it exists. Every line
        carries `seq` and `ts` (UTC, milliseconds) after its own fields."""
        line = {**obj, "seq": self.seq, "ts": datetime.now(UTC).isoformat(timespec="milliseconds")}
        self.seq += 1
        self.out.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        self.out.flush()

    def summary(self, *, turns: int, until_ok: bool | None = None) -> tuple[str, int]:
        """Close the stream with the outcome and its exit code; returns both."""
        outcome, code = outcome_for(
            complete=self.last_complete,
            errored=self.last_error is not None,
            cancelled=self.last_cancelled,
            until_ok=until_ok,
        )
        complete = self.last_complete
        self.emit(
            {
                "type": "summary",
                "outcome": outcome,
                "exit_code": code,
                "text": self._final_text,
                "files_changed": list(self.last_files_changed),
                "iterations": complete.iterations if complete else 0,
                "turns": turns,
                "prompt_tokens": complete.prompt_tokens if complete else 0,
                "completion_tokens": complete.completion_tokens if complete else 0,
                "duration_ms": complete.duration_ms if complete else 0.0,
                "error": str(self.last_error.error) if self.last_error else None,
            }
        )
        return outcome, code


__all__ = ["EXIT_CODES", "JsonRenderer", "outcome_for"]
