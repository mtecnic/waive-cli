"""The version has one source.

It was copied by hand into pyproject.toml, ramp/__init__.py and CITATION.cff; hatchling
now reads it from the package, and the release workflow refuses a tag that disagrees.
"""

from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

import ramp

ROOT = Path(__file__).resolve().parent.parent


def test_the_installed_distribution_reports_the_package_version() -> None:
    assert metadata.version("ramp") == ramp.__version__


def test_pyproject_declares_the_version_dynamic() -> None:
    text = (ROOT / "pyproject.toml").read_text()
    assert 'dynamic = ["version"]' in text
    assert not re.search(r'^version = "', text, re.M), "the manifest must not carry a copy"


def test_the_citation_file_agrees() -> None:
    text = (ROOT / "CITATION.cff").read_text()
    match = re.search(r"^version: (.+)$", text, re.M)
    assert match and match.group(1).strip() == ramp.__version__
