"""Durable-inbox recovery, proven by killing the process.

The plan states: "start a turn, SIGKILL the process mid-tool-execution, restart,
assert the pending call is recovered. If this test cannot be written, the inbox is
decorative."

It was decorative in the previous implementation -- the table existed, the API existed,
a test existed, and ``has_pending``/``pending`` had zero call sites outside their own
file, so nothing was ever recovered. This test spawns a real subprocess, kills it with
SIGKILL (uncatchable, so no cleanup handler can fake success), and reopens the database
from a separate process.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from ramp.session.store import InboxStatus, SessionStore

# Writes a tool call to the inbox, signals readiness, then hangs forever.
VICTIM = """\
import asyncio, sys
from pathlib import Path
from ramp.session.store import SessionStore

async def main() -> None:
    store = SessionStore(Path(sys.argv[1]))
    await store.open()
    session = await store.create_session(session_id="victim", workdir="/tmp")

    # Recorded BEFORE the side effect, which is the whole point.
    await store.record_tool_call(
        session.id, "call-1", "write_file", {"path": "important.py"}
    )

    Path(sys.argv[2]).write_text("ready")
    await asyncio.sleep(300)  # die here, mid-"execution"

asyncio.run(main())
"""


@pytest.fixture
def victim_script(tmp_path: Path) -> Path:
    path = tmp_path / "victim.py"
    path.write_text(textwrap.dedent(VICTIM), encoding="utf-8")
    return path


async def test_tool_call_survives_sigkill_and_is_recovered(
    tmp_path: Path, victim_script: Path
) -> None:
    db = tmp_path / "sessions.db"
    ready = tmp_path / "ready"

    process = subprocess.Popen(
        [sys.executable, str(victim_script), str(db), str(ready)],
        cwd=Path(__file__).resolve().parent.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        for _ in range(100):
            if ready.exists():
                break
            await asyncio.sleep(0.1)
        else:
            _, stderr = process.communicate(timeout=5)
            pytest.fail(f"victim never became ready: {stderr.decode()[:500]}")

        # SIGKILL cannot be caught, so nothing can tidy up on the way out. Whatever
        # is in the database is what genuinely survived.
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:  # pragma: no cover - defensive
            process.kill()
            process.wait()

    assert process.returncode == -signal.SIGKILL

    # Reopen from this process, as a restart would.
    store = SessionStore(db)
    await store.open()
    try:
        pending = await store.pending_entries("victim")

        assert len(pending) == 1, "the interrupted call must survive the crash"
        entry = pending[0]
        assert entry.status is InboxStatus.EXECUTING
        assert entry.payload["name"] == "write_file"
        assert entry.payload["arguments"] == {"path": "important.py"}
    finally:
        await store.close()


async def test_recovery_settles_entries_so_they_are_not_offered_twice(
    tmp_path: Path,
) -> None:
    """A recovered call must not reappear on the next restart."""
    from ramp.agent.loop import AgentLoop

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        session = await store.create_session(session_id="s1")
        await store.record_tool_call(session.id, "c1", "terminal", {"command": "rm -rf x"})

        loop = AgentLoop(
            store=store,
            registry=None,  # type: ignore[arg-type]
            providers=None,  # type: ignore[arg-type]
            context_builder=None,  # type: ignore[arg-type]
            tool_context=None,  # type: ignore[arg-type]
        )

        recovered = await loop.recover("s1")
        assert len(recovered) == 1
        assert "terminal" in recovered[0]
        # The model that issued the call is told, not only the user's banner.
        told = [m.content or "" for m in await store.get_messages("s1")]
        assert any("stopped while these tool calls were running" in t and "terminal" in t for t in told)

        assert await loop.recover("s1") == [], "must not be reported a second time"
        assert len(await store.get_messages("s1")) == len(told), "and told only once"
        assert (await store.inbox_stats("s1"))["abandoned"] == 1
    finally:
        await store.close()


async def test_interrupted_calls_are_not_blindly_replayed(tmp_path: Path) -> None:
    """A half-finished write or shell command may have had real effects.

    Recovery reports what was interrupted rather than re-running it, because
    re-executing could double a side effect that already landed.
    """
    from ramp.agent.loop import AgentLoop

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        await store.create_session(session_id="s1")
        await store.record_tool_call("s1", "c1", "terminal", {})

        executed: list[str] = []

        class SpyRegistry:
            async def execute(self, *args: object, **kwargs: object) -> None:
                executed.append("ran")

        loop = AgentLoop(
            store=store,
            registry=SpyRegistry(),  # type: ignore[arg-type]
            providers=None,  # type: ignore[arg-type]
            context_builder=None,  # type: ignore[arg-type]
            tool_context=None,  # type: ignore[arg-type]
        )
        await loop.recover("s1")

        assert executed == [], "recovery must report, not re-execute"
    finally:
        await store.close()


async def test_clean_completion_leaves_nothing_pending(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        await store.create_session(session_id="s1")
        entry_id = await store.record_tool_call("s1", "c1", "read_file", {"path": "a"})
        await store.complete_entry(entry_id, result="contents")

        assert await store.pending_entries("s1") == []
    finally:
        await store.close()


# Writes a session and one permission decision, signals readiness, then hangs forever.
AUDIT_VICTIM = """\
import asyncio, sys
from pathlib import Path
from ramp.permission.manager import PermissionEvent
from ramp.session.store import SessionStore

async def main() -> None:
    store = SessionStore(Path(sys.argv[1]))
    await store.open()
    await store.create_session(session_id="victim", workdir="/tmp")
    await store.record_permission_event(PermissionEvent(
        session_id="victim", ts="2026-09-07T00:00:00+00:00", tool_name="terminal",
        action="bash", resource="rm -rf build", mode="dev", allowed=True,
        reason="user_allowed", prompted=True, findings=("destructive",), detail=None,
    ))
    Path(sys.argv[2]).write_text("ready")
    await asyncio.sleep(300)

asyncio.run(main())
"""


async def test_permission_row_survives_sigkill(tmp_path: Path) -> None:
    """The audit is written before the decision is returned, so a crash after an
    allow still shows the allow."""
    script = tmp_path / "audit_victim.py"
    script.write_text(textwrap.dedent(AUDIT_VICTIM), encoding="utf-8")
    db = tmp_path / "audit.db"
    ready = tmp_path / "audit-ready"

    process = subprocess.Popen(
        [sys.executable, str(script), str(db), str(ready)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            if process.poll() is not None or time.monotonic() > deadline:
                stderr = process.stderr.read() if process.stderr else b""
                pytest.fail(f"victim never became ready: {stderr.decode()[:500]}")
            await asyncio.sleep(0.05)
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()

    store = SessionStore(db)
    await store.open()
    try:
        rows = await store.permission_events("victim")
    finally:
        await store.close()
    assert len(rows) == 1 and rows[0].allowed and rows[0].findings == ("destructive",)
