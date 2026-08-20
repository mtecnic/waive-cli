"""A crash that leaves no trace is a crash you get to debug twice.

ramp died mid-turn twice in one morning. Both times `ramp.log` simply stopped -- no
error, no traceback, nothing to say the process had gone. The only copy was on a
terminal that had since been cleared, because there was no `sys.excepthook`, no
`threading.excepthook` and no asyncio exception handler anywhere in the codebase.

A TUI is the worst possible place to read a traceback and the first place one lands.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from ramp.util.log import install_crash_logging


@pytest.fixture
def hooks_restored() -> Iterator[None]:
    """These are process-global. Put them back, or the rest of the suite inherits them."""
    excepthook, thread_hook = sys.excepthook, threading.excepthook
    policy_new_loop = asyncio.get_event_loop_policy().new_event_loop
    try:
        yield
    finally:
        sys.excepthook = excepthook
        threading.excepthook = thread_hook
        asyncio.get_event_loop_policy().new_event_loop = policy_new_loop  # type: ignore[method-assign]


class TestACrashReachesTheLog:
    async def test_a_task_nobody_awaited_is_recorded(
        self, hooks_restored: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """How a TUI usually dies: the exception never reaches the main thread at all,
        so `sys.excepthook` alone would never have seen it."""
        install_crash_logging()
        loop = asyncio.get_running_loop()

        handler = loop.get_exception_handler()
        assert handler is not None, "the running loop must be given the handler"

        with caplog.at_level(logging.CRITICAL):
            handler(
                loop,
                {
                    "message": "Task exception was never retrieved",
                    "exception": ValueError("the exception that used to vanish"),
                },
            )

        assert "used to vanish" in caplog.text
        assert "never retrieved" in caplog.text

    def test_the_main_thread_hook_logs_and_still_reports(
        self, hooks_restored: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        seen: list[str] = []
        sys.excepthook = lambda kind, value, tb: seen.append(str(value))

        install_crash_logging()

        with caplog.at_level(logging.CRITICAL):
            sys.excepthook(ValueError, ValueError("boom"), None)

        assert "boom" in caplog.text, "the log must get it"
        assert seen == ["boom"], "and the previous hook must still run"

    def test_ctrl_c_is_not_a_crash(
        self, hooks_restored: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Interrupting on purpose should not fill the log with tracebacks."""
        sys.excepthook = lambda kind, value, tb: None
        install_crash_logging()

        with caplog.at_level(logging.CRITICAL):
            sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)

        assert caplog.text == ""

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_worker_thread_is_covered_too(
        self, hooks_restored: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Textual runs work on threads, and their exceptions bypass sys.excepthook."""
        install_crash_logging()

        def explode() -> None:
            raise RuntimeError("thread went bang")

        with caplog.at_level(logging.CRITICAL):
            worker = threading.Thread(target=explode, name="worker")
            worker.start()
            worker.join()

        assert "thread went bang" in caplog.text
        assert "worker" in caplog.text


class TestItWritesWhereYouCanFindIt:
    def test_the_traceback_lands_in_the_log_file(
        self, hooks_restored: None, tmp_path: Path
    ) -> None:
        """caplog proves the record was emitted; this proves it reaches the file the
        user would actually go and read."""
        from ramp.util import log as log_module

        target = tmp_path / "ramp.log"
        log_module._CONFIGURED = False
        try:
            log_module.configure_logging(target, level=logging.INFO)
            install_crash_logging()
            sys.excepthook(ValueError, ValueError("written to disk"), None)
        finally:
            handler_owner = logging.getLogger("ramp")
            for handler in list(handler_owner.handlers):
                handler.flush()

        assert "written to disk" in target.read_text()
        assert "Traceback" in target.read_text() or "ValueError" in target.read_text()
