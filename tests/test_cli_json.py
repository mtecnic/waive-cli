"""`--json` output has to survive a pipe.

Both of these commands advertise "one JSON object per line" and both printed through
Rich's `Console`, which soft-wraps at 80 columns whenever stdout is not a terminal --
which is exactly when a `--json` flag is used. A wrapped line is not a parse error a
human notices; it is a `jq` pipeline that fails on someone else's machine. `ramp usage
--json` had a second, louder fault: it asked a `slots=True` dataclass for its
`__dict__` and exited 1 with an AttributeError.

The contract these tests pin is the whole of it: every line of a `--json` command is a
JSON object, at any terminal width, with its values intact.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ramp.session.store import SessionStore, UsageRecord

#: Narrow enough that any row wraps. Rich reads COLUMNS when it cannot ask a terminal.
NARROW = "40"

LONG_MODEL = "lan/unsloth--Qwen3.8-27B-NVFP4-very-long-identifier"
LONG_RESOURCE = "src/deeply/nested/package/module/with/a/long/path/handler.py"


class _Event:
    """The shape `record_permission_event` reads, which is duck-typed."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.ts = datetime.now(UTC).isoformat()
        self.tool_name = "write_file"
        self.action = "edit"
        self.resource = LONG_RESOURCE
        self.mode = "dev"
        self.allowed = False
        #: A closed enum in the schema (a CHECK constraint), not free text.
        self.reason = "rule_match"
        self.prompted = True
        self.findings = ["protected_path"]
        self.detail = "matched the built-in deny set"


@pytest.fixture
async def seeded(isolated_home: Path) -> str:
    """A profile holding one completion and one permission decision."""
    from ramp.config.profile import ensure_profile

    (isolated_home / "config.yaml").write_text(
        "providers:\n  - name: test\n    url: http://test.invalid\n", encoding="utf-8"
    )
    paths = ensure_profile("default", home=isolated_home)
    store = SessionStore(paths.sessions_db)
    await store.open()
    try:
        session = await store.create_session(workdir="/tmp/x", profile="default")
        await store.record_usage(
            UsageRecord(
                session_id=session.id,
                ts=datetime.now(UTC).isoformat(),
                provider="lan",
                model=LONG_MODEL,
                role="main",
                prompt_tokens=61_537,
                completion_tokens=4_000,
                duration_ms=1234.5,
            )
        )
        await store.record_permission_event(_Event(session.id))
    finally:
        await store.close()
    return session.id


def _lines(output: str) -> list[dict[str, Any]]:
    """Every non-blank line parsed, so a wrap fails here and nowhere later."""
    parsed = []
    for number, line in enumerate(output.splitlines(), 1):
        if not line.strip():
            continue
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise AssertionError(f"line {number} is not JSON: {line!r} ({exc})") from None
    return parsed


class TestUsageJson:
    def test_a_row_is_one_parseable_object_even_when_narrow(
        self, seeded: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ramp.cli.main import app

        monkeypatch.setenv("COLUMNS", NARROW)
        result = CliRunner().invoke(app, ["usage", "--since", "all", "--by", "model", "--json"])

        assert result.exit_code == 0, result.output
        rows = _lines(result.output)
        assert len(rows) == 1
        assert rows[0]["key"] == f"lan/{LONG_MODEL}"
        assert rows[0]["prompt_tokens"] == 61_537
        assert rows[0]["requests"] == 1

    def test_every_grouping_stays_parseable(
        self, seeded: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ramp.cli.main import app

        monkeypatch.setenv("COLUMNS", NARROW)
        for by in ("model", "day", "session"):
            result = CliRunner().invoke(app, ["usage", "--since", "all", "--by", by, "--json"])
            assert result.exit_code == 0, f"--by {by}: {result.output}"
            assert len(_lines(result.output)) == 1, f"--by {by}"


class TestAuditJson:
    def test_a_record_is_one_parseable_object_even_when_narrow(
        self, seeded: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ramp.cli.main import app

        monkeypatch.setenv("COLUMNS", NARROW)
        result = CliRunner().invoke(app, ["audit", seeded, "--json"])

        assert result.exit_code == 0, result.output
        records = _lines(result.output)
        assert len(records) == 1
        assert records[0]["resource"] == LONG_RESOURCE
        assert records[0]["allowed"] is False
        assert records[0]["findings"] == ["protected_path"]

    def test_denied_only_still_parses(
        self, seeded: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ramp.cli.main import app

        monkeypatch.setenv("COLUMNS", NARROW)
        result = CliRunner().invoke(app, ["audit", seeded, "--denied", "--json"])

        assert result.exit_code == 0, result.output
        assert len(_lines(result.output)) == 1
