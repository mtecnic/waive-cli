"""Logging setup.

Logs go to a file, never to stdout/stderr: the TUI owns the terminal, and a stray
log line corrupts the display. ``waive --debug`` raises the level; the file location
is fixed so it can be tailed from another pane.

**Crashes go to the file too.** They did not, and it cost two debugging sessions: ramp
died mid-turn, the log simply stopped with no error in it, and the only copy of the
traceback was on a terminal that had already been cleared. A TUI is the worst place to
read a crash and the first place it lands, so both the interpreter hook and asyncio's
handler are wired to the log as well.
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import sys
import threading
from pathlib import Path
from types import TracebackType
from typing import Any

from ramp.util.secrets import RedactingFormatter

_CONFIGURED = False

DEFAULT_LOG_PATH = Path.home() / ".ramp" / "ramp.log"


def configure_logging(
    path: Path | None = None,
    level: int = logging.INFO,
    max_bytes: int = 5 * 1024 * 1024,
    backups: int = 3,
) -> Path:
    """Install the rotating file handler. Idempotent."""
    global _CONFIGURED

    target = path or DEFAULT_LOG_PATH
    if _CONFIGURED:
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        target, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
    )
    # Credential-shaped values and ramp's own configured keys are masked on the way
    # into the file, tracebacks included. See ramp/util/secrets.py.
    handler.setFormatter(
        RedactingFormatter(
            "%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    root = logging.getLogger("ramp")
    root.setLevel(level)
    root.addHandler(handler)
    root.propagate = False

    # httpx logs every request at INFO, which drowns the file during streaming.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    _CONFIGURED = True
    return target


class JsonFormatter(RedactingFormatter):
    """One JSON object per line, still redacted: the parent formats the text, and the
    text is what the regexes run over, so a key in a message or a traceback is
    masked before it is wrapped."""

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        telemetry = getattr(record, "telemetry", None)
        if isinstance(telemetry, dict):
            payload["telemetry"] = telemetry
        if record.exc_info:
            payload["exception"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, default=str)


def set_log_format(fmt: str) -> None:
    """Swap the file handler's formatter: `text` or `json`. The config is loaded after
    the handler exists, so the format is applied here rather than at configure time."""
    root = logging.getLogger("ramp")
    for handler in root.handlers:
        if isinstance(handler, logging.handlers.RotatingFileHandler):
            if fmt == "json":
                handler.setFormatter(JsonFormatter("%(message)s"))
            else:
                handler.setFormatter(
                    RedactingFormatter(
                        "%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S",
                    )
                )


def get_logger(name: str) -> logging.Logger:
    """Get a logger under the ``waive`` namespace."""
    if not name.startswith("ramp"):
        name = f"ramp.{name}"
    return logging.getLogger(name)


def reset_logging_for_tests() -> None:
    """Drop handlers so a test can reconfigure to a tmp path."""
    global _CONFIGURED
    root = logging.getLogger("ramp")
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    _CONFIGURED = False


def install_crash_logging() -> None:
    """Make sure an unhandled exception reaches the log, wherever it is raised.

    Three doors, because a crash can come through any of them and only the first is
    obvious:

    - `sys.excepthook` -- the main thread.
    - `threading.excepthook` -- worker threads, which Textual uses.
    - the asyncio exception handler -- a task that died with nobody awaiting it, which
      is how a TUI usually goes: the exception never reaches the main thread at all.

    Each still does what it did before as well, so a traceback the user could already
    see is not swallowed by being logged.

    And a fourth door for the failure that raises nothing: `kill -USR1 <pid>` dumps
    every thread's stack to the crash log. A ramp that looks hung -- terminal restored
    but the shell never handed back, a TUI that stopped painting -- currently cannot be
    diagnosed at all on a box without sudo: `py-spy` needs ptrace, and by the time
    anyone asks what it was doing, killing it has destroyed the answer. One signal,
    one stack per thread, no restart needed.
    """
    log = logging.getLogger("ramp.crash")

    _install_stack_dump(log)

    previous_hook = sys.excepthook

    def on_exception(
        kind: type[BaseException], value: BaseException, tb: TracebackType | None
    ) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            log.critical("unhandled exception", exc_info=(kind, value, tb))
        previous_hook(kind, value, tb)

    sys.excepthook = on_exception

    previous_thread_hook = threading.excepthook

    def on_thread_exception(args: threading.ExceptHookArgs) -> None:
        # `exc_value` is optional in the type stub, so narrow before logging.
        if args.exc_value is not None and not issubclass(args.exc_type, SystemExit):
            log.critical(
                "unhandled exception in thread %s",
                args.thread.name if args.thread else "?",
                exc_info=args.exc_value,
            )
        previous_thread_hook(args)

    threading.excepthook = on_thread_exception

    def on_loop_exception(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        log.critical(
            "unhandled exception in the event loop: %s",
            context.get("message", ""),
            exc_info=exc if exc is not None else False,
        )
        loop.default_exception_handler(context)

    _install_loop_handler(on_loop_exception)


def _install_loop_handler(handler: Any) -> None:
    """Attach to the running loop if there is one, else to the next one created."""
    try:
        asyncio.get_running_loop().set_exception_handler(handler)
        return
    except RuntimeError:
        pass

    policy = asyncio.get_event_loop_policy()
    original = policy.new_event_loop

    def new_event_loop() -> asyncio.AbstractEventLoop:
        loop = original()
        loop.set_exception_handler(handler)
        return loop

    policy.new_event_loop = new_event_loop  # type: ignore[method-assign]


def _install_stack_dump(log: logging.Logger) -> None:
    """`kill -USR1` logs every thread's current stack. Best-effort by design.

    Not `faulthandler.register` -- that writes to a raw fd, and the crash log is the
    one place a hung ramp is guaranteed to be watchable from another terminal. Failure
    to install (no signals on this platform, non-main thread) is logged and ignored:
    a diagnostic must never take the program down with it.
    """
    import signal
    import traceback

    def dump(_signum: int, _frame: object) -> None:
        lines = ["stack dump (SIGUSR1):"]
        for thread_id, frame in sys._current_frames().items():
            name = next(
                (t.name for t in threading.enumerate() if t.ident == thread_id),
                str(thread_id),
            )
            lines.append(f"--- thread {name} ---")
            lines.extend(line.rstrip() for line in traceback.format_stack(frame))
        log.critical("%s", "\n".join(lines))

    try:
        signal.signal(signal.SIGUSR1, dump)
    except (ValueError, OSError, AttributeError) as exc:
        log.debug("stack-dump signal not installed: %s", exc)
