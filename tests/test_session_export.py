"""`waive sessions --export`: one session, as a bug report can carry it.

"What did it do?" was answerable only by resuming the session or opening the database.
The export is the lossless archive form, and it is masked, because it exists to be
pasted somewhere public.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ramp.session.message import Message, Role

KEY = "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4"


async def test_an_export_is_lossless_and_masked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from ramp.cli.main import _export_session
    from ramp.cli.runtime import Runtime

    runtime = await Runtime.create(workdir=tmp_path, home=tmp_path / "home")
    try:
        session = await runtime.store.create_session(session_id="abcdef0123456789", model="lan/qwen")
        await runtime.store.add_message(session.id, Message(role=Role.USER, content="fix the build"))
        await runtime.store.add_message(
            session.id,
            Message(role=Role.ASSISTANT, content=f"I set OPENAI_API_KEY={KEY} in .env", reasoning="thinking about it"),
        )
        await _export_session(runtime, "abcdef")
    finally:
        await runtime.aclose()

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    header, *messages = lines
    assert header["session"] == "abcdef0123456789" and header["messages"] == 2
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["reasoning"] == "thinking about it", "the archive form keeps what to_openai drops"
    exported = json.dumps(lines)
    assert KEY not in exported, "an export is meant to be pasted in public"
