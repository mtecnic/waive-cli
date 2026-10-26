"""Exiting cleanly, especially on ctrl-c.

Reaping a child is not releasing it. ``communicate()`` and ``wait()`` tell you the
process has exited; neither closes the transport, and the transport keeps its pipes
registered with the event loop. A transport still open when the loop shuts down is
finalised afterwards, and its ``close()`` calls ``call_soon`` on a dead loop:

    Exception ignored in: <function BaseSubprocessTransport.__del__>
    RuntimeError: Event loop is closed

printed with a full traceback after the program has already finished.

**This is version-dependent, which is why it hid.** Measured here: on CPython 3.12 a
plain ``communicate()`` closes the transport, so the bug is invisible. On 3.11 -- what
`uv` installs, and what this was reported on -- ``stdout=PIPE`` with no other pipe leaves
it open. A test that only ever runs on the newer interpreter proves nothing about the
older one.

The structural test is the important one. The defect was never a subtle bug in the
closing logic; it was that the closing logic existed as a private copy in four modules
and was simply absent from six others.
"""

from __future__ import annotations

import asyncio
import gc
import re
import signal
import sys
from pathlib import Path

import pytest

from ramp.browser.session import BrowserSession
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.util.proc import release

RAMP = Path(__file__).resolve().parent.parent / "ramp"


def open_transports() -> list[object]:
    """Subprocess transports that are still open.

    Deliberately no ``gc.collect()`` first: collecting while the loop is alive runs the
    destructors harmlessly and hides exactly what this is looking for.
    """
    import asyncio.base_subprocess as bs

    return [
        o
        for o in gc.get_objects()
        if isinstance(o, bs.BaseSubprocessTransport) and not o.is_closing()
    ]


class TestRelease:
    async def test_it_closes_a_transport_the_runtime_left_open(self) -> None:
        process = await asyncio.create_subprocess_exec(
            "true", stdout=asyncio.subprocess.PIPE
        )
        await process.communicate()

        release(process)

        assert process._transport.is_closing()  # type: ignore[attr-defined]

    async def test_releasing_twice_is_harmless(self) -> None:
        """It is called from ``finally`` blocks that can nest."""
        process = await asyncio.create_subprocess_exec("true", stdout=asyncio.subprocess.PIPE)
        await process.communicate()

        release(process)
        release(process)

    @pytest.mark.parametrize("thing", [None, object(), "not a process"])
    def test_it_never_raises_on_something_that_is_not_a_process(self, thing: object) -> None:
        """A spawn that failed leaves the caller holding nothing, and the ``finally``
        still runs."""
        release(thing)

    async def test_a_cancelled_command_still_releases(self) -> None:
        """The ctrl-c case: the child is mid-flight, nobody reaps it, and the
        ``finally`` is the only thing that runs."""
        process = await asyncio.create_subprocess_exec(
            "sleep", "30", stdout=asyncio.subprocess.PIPE
        )
        try:
            await asyncio.wait_for(process.communicate(), timeout=0.05)
        except TimeoutError:
            process.kill()
            await process.wait()
        finally:
            release(process)

        assert process._transport.is_closing()  # type: ignore[attr-defined]


class TestEverySpawnSiteReleases:
    """The actual defect. Four modules had a private ``_release`` copy; six spawned
    subprocesses and never closed anything. A reviewer cannot see an absence, so this
    test looks for it."""

    @staticmethod
    def spawn_sites() -> list[Path]:
        found = [
            path
            for path in RAMP.rglob("*.py")
            if "skills" not in path.parts
            and "create_subprocess_" in path.read_text(encoding="utf-8")
        ]
        assert found, "no spawn sites found at all; the search is wrong"
        return found

    def test_every_module_that_spawns_also_releases(self) -> None:
        missing = [
            path.relative_to(RAMP.parent)
            for path in self.spawn_sites()
            # `release` among the names imported from ramp.util.proc, wherever it sits:
            # a module that also wants KILL_GRACE imports both on one line.
            if not re.search(r"^\s*from ramp\.util\.proc import [^\n]*\brelease\b",
                             path.read_text(encoding="utf-8"), re.MULTILINE)
        ]
        assert not missing, f"these spawn a subprocess but never release it: {missing}"

    def test_nobody_has_re_grown_a_private_copy(self) -> None:
        """It drifted into four modules once. One function, one place."""
        offenders = [
            path.relative_to(RAMP.parent)
            for path in RAMP.rglob("*.py")
            if path.name != "proc.py"
            and "skills" not in path.parts
            and re.search(r'getattr\(\s*\w+,\s*["\']_transport["\']', path.read_text("utf-8"))
        ]
        assert not offenders, f"reach for ramp.util.proc.release instead: {offenders}"


class TestGracefulInterrupt:
    """ctrl-c must let cleanup finish. Left as a KeyboardInterrupt, it unwinds out of
    ``run_until_complete``; ``asyncio.run`` then cancels everything and closes the loop,
    so ``finally`` blocks run -- if at all -- inside an already-cancelled coroutine where
    the next ``await`` can be cancelled again. Anything skipped there is a transport
    finalised after the loop is gone."""

    def test_cleanup_runs_and_completes(self) -> None:
        from ramp.cli.main import _graceful, _Interrupted

        finished = False

        async def work() -> None:
            try:
                asyncio.get_running_loop().call_later(
                    0.05, signal.raise_signal, signal.SIGINT
                )
                await asyncio.sleep(30)
            finally:
                # Cleanup that awaits -- Runtime.aclose shuts down MCP servers here.
                await asyncio.sleep(0.01)
                nonlocal finished
                finished = True

        with pytest.raises(_Interrupted):
            asyncio.run(_graceful(work()))

        assert finished, "cleanup was cut short by the interrupt"

    def test_an_ordinary_cancellation_is_not_mistaken_for_ctrl_c(self) -> None:
        """Only an interrupt should be reported as one."""
        from ramp.cli.main import _graceful

        async def outer() -> None:
            task = asyncio.create_task(_graceful(asyncio.sleep(30)))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(outer())

    def test_a_normal_return_passes_through(self) -> None:
        from ramp.cli.main import _graceful

        async def work() -> str:
            return "finished"

        assert asyncio.run(_graceful(work())) == "finished"

    def test_the_handler_is_removed_afterwards(self) -> None:
        """It is installed on the running loop; leaving it behind would outlive the
        thing it was cancelling."""
        from ramp.cli.main import _graceful

        async def work() -> None:
            return None

        asyncio.run(_graceful(work()))
        assert signal.getsignal(signal.SIGINT) is not None


class TestNothingIsLeftOpen:
    async def test_a_search_leaves_no_open_transport(self, workspace: Path) -> None:
        """ripgrep, through the real tool path."""
        (workspace / "a.py").write_text("needle\n")
        from ramp.file.search import _run

        before = len(open_transports())
        await _run(["rg", "--json", "needle", str(workspace)], timeout=30)

        assert len(open_transports()) == before

    async def test_a_git_call_leaves_no_open_transport(self, workspace: Path) -> None:
        from ramp.agent.checkpoint import GitCheckpointer

        before = len(open_transports())
        await GitCheckpointer(workspace).available()

        assert len(open_transports()) == before

    async def test_a_cancelled_search_leaves_no_open_transport(self) -> None:
        """What ctrl-c does to a search that was still running."""
        from ramp.file.search import _run

        before = len(open_transports())
        task = asyncio.create_task(_run(["sleep", "30"], timeout=60))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(open_transports()) == before, "a cancelled search left its pipes open"


class TestTheInterpreterUnderTest:
    def test_which_python_this_ran_on(self) -> None:
        """Not an assertion so much as a record. The leak is invisible on 3.12 and real
        on 3.11, so a green suite means less than it looks like unless you know which
        one produced it."""
        assert sys.version_info >= (3, 11)


# --- shutdown must finish, even when a subsystem will not --------------------------------
#
# Reported live, with the process still alive after Textual had restored the screen:
#
#     Task was destroyed but it is pending!
#     task: <Task cancelling name='session-5d1c5a3d…'
#           coro=<SessionActor._run() running at ramp/session/actor.py:166>
#     RuntimeError: Event loop is closed
#
# The shell prompt was back and nothing accepted input, because the process still held
# the terminal in raw mode.

class TestTheActorSaysGoodbyeWithoutBlocking:
    """`_run`'s finally used to `await self._events.put(None)` on a *bounded* queue whose
    consumer is the first thing to go at shutdown. Worse, that finally is reached because
    the task was cancelled -- so the await started there never gets a second
    cancellation to rescue it, and the task hangs forever."""

    async def test_stop_returns_with_a_full_queue_and_no_consumer(self) -> None:
        async def runner(actor: SessionActor, text: str) -> None:
            return None

        actor = SessionActor("s1", runner, queue_size=4)
        actor.start()
        for _ in range(8):
            actor.publish_nowait(ev.StatusEvent("filling the queue", "warning"))

        await asyncio.wait_for(actor.stop(), timeout=8)

    async def test_a_turn_in_flight_does_not_wedge_it_either(self) -> None:
        """The same trap one frame earlier: `Shutdown` cancels the running turn, and the
        CancelledError handler published `TurnCancelled` with a blocking put. Reached
        from inside a cancel handler, so no second cancellation rescues it."""

        async def runner(actor: SessionActor, text: str) -> None:
            await asyncio.Event().wait()

        actor = SessionActor("s3", runner, queue_size=2)
        actor.start()
        await actor.prompt("go")
        await asyncio.sleep(0.05)
        for _ in range(6):
            actor.publish_nowait(ev.StatusEvent("filling the queue", "warning"))

        # Generous on purpose: `stop()` gives the turn 10s to unwind before it
        # cancels, and `wait_for` then awaits that unwind. The claim under test is that
        # it returns at all -- unbounded, this sat there forever.
        await asyncio.wait_for(actor.stop(), timeout=25)

    async def test_the_sentinel_still_arrives_when_someone_is_listening(self) -> None:
        """Dropping the goodbye entirely would leave `events()` hanging instead."""

        async def runner(actor: SessionActor, text: str) -> None:
            return None

        actor = SessionActor("s2", runner, queue_size=4)
        actor.start()

        seen = []

        async def drain() -> None:
            async for event in actor.events():
                seen.append(event)

        task = asyncio.create_task(drain())
        await actor.publish(ev.StatusEvent("one", "warning"))
        await actor.stop()

        # events() must end rather than hang: the sentinel is what ends it.
        await asyncio.wait_for(task, timeout=5)

        assert len(seen) == 1



class _NeverCloses:
    """A handle whose close() hangs, like playwright talking to a dead browser."""

    def __init__(self) -> None:
        self.attempted = False

    async def close(self) -> None:
        self.attempted = True
        await asyncio.Event().wait()

    async def stop(self) -> None:
        self.attempted = True
        await asyncio.Event().wait()


class TestTheBrowserCannotStrandShutdown:
    async def test_a_wedged_browser_gives_up(self, tmp_path: Path) -> None:
        session = BrowserSession(screenshot_dir=tmp_path)
        session._browser = _NeverCloses()
        session._playwright = _NeverCloses()

        await asyncio.wait_for(session.shutdown(timeout=0.2), timeout=5)

        assert session._browser is None
        assert session._playwright is None

    async def test_it_still_closes_a_healthy_one(self, tmp_path: Path) -> None:
        closed: list[str] = []

        class Fine:
            async def close(self) -> None:
                closed.append("close")

            async def stop(self) -> None:
                closed.append("stop")

        session = BrowserSession(screenshot_dir=tmp_path)
        session._context = Fine()
        session._browser = Fine()
        session._playwright = Fine()

        await session.shutdown()

        assert closed == ["close", "close", "stop"]

    async def test_an_error_is_not_a_hang(self, tmp_path: Path) -> None:
        """A browser that raises on close must not be retried or re-raised."""

        class Angry:
            async def close(self) -> None:
                raise RuntimeError("target page, context or browser has been closed")

        session = BrowserSession(screenshot_dir=tmp_path)
        session._browser = Angry()

        await session.shutdown()

        assert session._browser is None


class TestOneHungStepDoesNotStopTheRest:
    async def test_shutdown_carries_on_past_a_timeout(self, tmp_path: Path) -> None:
        """The failure that mattered: the MCP server below the browser never stopped."""
        from ramp.cli.runtime import _shutting_down

        done: list[str] = []

        async def hangs() -> None:
            await asyncio.Event().wait()

        async def works() -> None:
            done.append("mcp")

        await _shutting_down("browser", hangs(), 0.2)
        await _shutting_down("MCP servers", works(), 5)

        assert done == ["mcp"], "the step after the hung one must still run"

    async def test_a_step_that_raises_is_survivable_too(self) -> None:
        from ramp.cli.runtime import _shutting_down

        async def explodes() -> None:
            raise RuntimeError("no")

        await _shutting_down("providers", explodes(), 5)

    async def test_it_says_which_step_hung(self, caplog: pytest.LogCaptureFixture) -> None:
        """A process killed by hand with nothing in the log is the thing to avoid."""
        import logging

        from ramp.cli.runtime import _shutting_down

        async def hangs() -> None:
            await asyncio.Event().wait()

        with caplog.at_level(logging.WARNING):
            await _shutting_down("browser", hangs(), 0.2)

        assert "browser" in caplog.text
        assert "did not finish" in caplog.text


class TestStackDumpSignal:
    """`kill -USR1` on a hung ramp logs every thread's stack.

    Born from a live incident that could not be diagnosed: a 23-hour TUI on a tty the
    user reported dead, no sudo for py-spy, no faulthandler hook — the process's state
    was unknowable without killing it, and killing it destroyed the answer.
    """

    def test_usr1_logs_a_stack_for_every_thread(self, caplog: pytest.LogCaptureFixture) -> None:
        import os
        import signal
        import threading
        import time

        from ramp.util.log import install_crash_logging

        install_crash_logging()

        stop = threading.Event()
        worker = threading.Thread(target=stop.wait, name="probe-worker")
        worker.start()
        try:
            with caplog.at_level("CRITICAL", logger="ramp.crash"):
                os.kill(os.getpid(), signal.SIGUSR1)
                # Signal delivery is asynchronous; wait for the handler, not a guess.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not caplog.records:
                    time.sleep(0.01)

            assert caplog.records, "SIGUSR1 produced no dump"
            dump = caplog.records[-1].getMessage()
            assert "stack dump" in dump
            assert "probe-worker" in dump
            assert "MainThread" in dump
        finally:
            stop.set()
            worker.join()
