"""How an eval attempt went, read back out of the store.

103 of 105 eval attempts passed while the session store showed delegate failing 47% of
its calls. A corpus graded only on the end state cannot see a run that recovered from
ten failed calls, so `evals/run.py` now reads the attempt's conduct back too: the
parent's session and every subagent's, joined by the eval's unique workdir.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals.run import measure_conduct
from ramp.session.message import Message, Role, ToolCallRecord
from ramp.session.store import SessionStore, UsageRecord


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "sessions.db")
    await s.open()
    yield s
    await s.close()


async def _call(store: SessionStore, session_id: str, name: str, result: str, *, error: bool) -> None:
    call = ToolCallRecord(id=f"c{name}{len(result)}", name=name, arguments=json.dumps({}))
    await store.add_message(session_id, Message(role=Role.ASSISTANT, tool_calls=[call]))
    await store.add_message(
        session_id,
        Message(role=Role.TOOL, content=result, tool_call_id=call.id, is_error=error),
    )


async def test_subagent_sessions_count_toward_the_attempt(store: SessionStore, tmp_path: Path) -> None:
    workdir = tmp_path / "eval"
    parent = await store.create_session(workdir=str(workdir))
    child = await store.create_session(workdir=str(workdir), title="subagent")
    elsewhere = await store.create_session(workdir="/somewhere/else")

    await _call(store, parent.id, "delegate", "ok", error=False)
    await _call(store, parent.id, "todo", "[invalid_arguments] tasks.0: Input should be a valid string", error=True)
    await _call(
        store, child.id, "terminal",
        "[permission_denied] this is a read-only errand, so the shell is limited", error=True,
    )
    await _call(store, child.id, "terminal", "Exit code: 1 [no output]", error=True)
    await _call(store, elsewhere.id, "patch", "[invalid_arguments] nope", error=True)
    for session_id in (parent.id, child.id):
        await store.record_usage(UsageRecord(
            session_id=session_id, ts="2026-10-25T00:00:00", provider="lan", model="m",
            role="main", duration_ms=1500.0,
        ))

    conduct = await measure_conduct(store, workdir)

    assert conduct.tools_used == ["delegate", "terminal", "todo"]
    assert conduct.tool_calls == 4
    # The failing command is the work, not friction; another workdir is another run.
    assert conduct.tool_errors == 2
    assert conduct.errors_by_kind == {"invalid_arguments": 1, "permission_denied": 1}
    assert conduct.readonly_refusals == 1
    assert conduct.requests == 2
    assert conduct.model_seconds == 3.0


async def test_an_unknown_workdir_measures_nothing(store: SessionStore, tmp_path: Path) -> None:
    conduct = await measure_conduct(store, tmp_path / "never-ran")
    assert conduct.requests is None
    assert conduct.tool_calls == 0
