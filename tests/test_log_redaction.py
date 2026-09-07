"""Nothing credential-shaped reaches the log file.

A `Formatter`, not a `Filter`: an httpx error that carries a URL with credentials puts
it in the traceback, which a filter on the record's message never sees.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from ramp.util import log as log_module
from ramp.util.secrets import add_known, clear_known

RAMP = Path(__file__).resolve().parent.parent / "ramp"


@pytest.fixture
def log_file(tmp_path: Path) -> Iterator[Path]:
    log_module.reset_logging_for_tests()
    target = tmp_path / "ramp.log"
    log_module.configure_logging(target, level=logging.DEBUG)
    try:
        yield target
    finally:
        log_module.reset_logging_for_tests()
        clear_known()


class TestTheFileHandler:
    def test_a_bearer_token_is_masked_in_the_message(self, log_file: Path) -> None:
        log_module.get_logger("test").warning(
            "request failed with Authorization: Bearer sk-proj-abcdefghijklmnopqrstuvwxyz012345"
        )
        text = log_file.read_text()
        assert "request failed" in text
        assert "sk-proj-abcdefghijklmnopqrstuvwxyz012345" not in text

    def test_a_traceback_is_masked_too(self, log_file: Path) -> None:
        try:
            raise RuntimeError("https://deploy:hunter2hunter2@git.example.com/repo.git refused")
        except RuntimeError:
            log_module.get_logger("test").exception("clone failed")
        text = log_file.read_text()
        assert "Traceback" in text
        assert "hunter2hunter2" not in text

    def test_a_configured_key_is_masked_whatever_its_shape(self, log_file: Path) -> None:
        add_known(["not-a-recognised-shape-at-all"])
        log_module.get_logger("test").info("using not-a-recognised-shape-at-all for lan")
        assert "not-a-recognised-shape-at-all" not in log_file.read_text()

    def test_ordinary_lines_are_untouched(self, log_file: Path) -> None:
        log_module.get_logger("test").info("MCP %s: %d tool(s)", "fs", 3)
        assert "MCP fs: 3 tool(s)" in log_file.read_text()


class TestNothingLogsARequest:
    """The structural half: the formatter masks shapes it knows, so the provider and
    MCP layers must not log the objects that carry keys in the first place."""

    SUSPECT = re.compile(r"log\.\w+\([^)]*\b(headers|payload|api_key|request\.json|auth)\b", re.S)

    def test_no_provider_or_mcp_log_call_names_headers_or_payloads(self) -> None:
        files = [*(RAMP / "provider").rglob("*.py"), RAMP / "mcp" / "client.py"]
        offenders = [
            str(path.relative_to(RAMP.parent))
            for path in files
            if self.SUSPECT.search(path.read_text(encoding="utf-8"))
        ]
        assert not offenders, f"these log something that can carry a key: {offenders}"
