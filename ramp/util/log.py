"""Logging setup.

Logs go to a file, never to stdout/stderr: the TUI owns the terminal, and a stray
log line corrupts the display. ``ramp --debug`` raises the level; the file location
is fixed so it can be tailed from another pane.
"""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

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
    handler.setFormatter(
        logging.Formatter(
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


def get_logger(name: str) -> logging.Logger:
    """Get a logger under the ``ramp`` namespace."""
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
