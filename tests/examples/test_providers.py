"""examples/providers: adding endpoints, pointing roles at them, and the listing.

Only the config-writing path runs here. The network probe `ramp providers add` makes
after writing is replaced at `ramp.cli.main._probe_provider`, the seam
`tests/test_providers_cli.py` uses, so the assertions are about what lands in
`~/.ramp/config.yaml` and what is printed -- never about a server answering.

The key is the point of two of these: `providers_key_env` exports a value that must
never appear in the output or the file, only the reference to it.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.config.schema import ProviderConfig
from ramp.provider.endpoint import ModelInfo
from tests.examples.corpus import argv, assert_output, block, materialise, output

#: A value shaped like a key and belonging to nobody: the tests assert it is absent
#: from every byte ramp writes or prints.
providers_key_value = "or-v1-EXAMPLE-NOT-A-REAL-KEY"


@pytest.fixture
def providers_probe(monkeypatch: pytest.MonkeyPatch) -> list[ProviderConfig]:
    """Stand in for the probe `providers add` makes; records what it was handed."""
    seen: list[ProviderConfig] = []

    async def probe(provider: ProviderConfig) -> tuple[bool, list[ModelInfo], str]:
        seen.append(provider)
        return True, [ModelInfo(id="Qwen3.8-27B-NVFP4", context_window=262144)], ""

    monkeypatch.setattr("ramp.cli.main._probe_provider", probe)
    return seen


@pytest.fixture
def providers_key_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("OPENROUTER_API_KEY", providers_key_value)
    monkeypatch.setenv("GEMINI_API_KEY", providers_key_value)
    yield providers_key_value


@pytest.fixture
def providers_home(isolated_home: Path, tmp_path: Path) -> Path:
    """The example's `home/` copied into the isolated home."""
    materialise("providers", tmp_path / "providers-workspace", isolated_home)
    return isolated_home


def _providers_in(home: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    return {entry["name"]: entry for entry in data["providers"]}


def test_a_local_endpoint_is_a_name_and_a_url(
    isolated_home: Path, providers_probe: list[ProviderConfig]
) -> None:
    result = CliRunner().invoke(app, argv(block("providers", "add-lan")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "add-lan"), result.output)
    assert _providers_in(isolated_home)["lan"] == {
        "name": "lan",
        "url": "http://192.0.2.10:8000",
    }
    assert [p.name for p in providers_probe] == ["lan"]


def test_a_role_is_pointed_at_a_ref_without_losing_its_chain(
    isolated_home: Path, providers_probe: list[ProviderConfig]
) -> None:
    (isolated_home / "config.yaml").write_text(
        "model:\n  roles:\n    subagent:\n      - lan/Qwen3.8-27B-NVFP4\n", encoding="utf-8"
    )

    result = CliRunner().invoke(app, argv(block("providers", "add-role")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "add-role"), result.output)
    roles = yaml.safe_load((isolated_home / "config.yaml").read_text(encoding="utf-8"))["model"]["roles"]
    assert roles["subagent"] == ["lan2/qwen3.6-35b", "lan/Qwen3.8-27B-NVFP4"], (
        "the new primary goes in front; the rest of the chain stays"
    )


def test_a_hosted_preset_writes_a_reference_and_never_the_key(
    isolated_home: Path, providers_probe: list[ProviderConfig], providers_key_env: str
) -> None:
    result = CliRunner().invoke(app, argv(block("providers", "add-hosted")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "add-hosted"), result.output)
    assert _providers_in(isolated_home)["openrouter"] == {
        "name": "openrouter",
        "url": "https://openrouter.ai/api",
        "api_key": "$ENV:OPENROUTER_API_KEY",
    }
    written = (isolated_home / "config.yaml").read_text(encoding="utf-8")
    assert providers_key_env not in written and providers_key_env not in result.output


def test_the_listing_says_where_the_key_is_and_never_what_it_is(providers_home: Path) -> None:
    result = CliRunner().invoke(app, argv(block("providers", "list")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "list"), result.output)


def test_the_hosted_listing_names_every_wire(
    providers_home: Path, providers_key_env: str
) -> None:
    shutil.copy(providers_home / "config.hosted.yaml", providers_home / "config.yaml")

    result = CliRunner().invoke(app, argv(block("providers", "list-hosted")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "list-hosted"), result.output)
    assert providers_key_env not in result.output
    for wire in ("anthropic", "gemini", "bedrock"):
        assert wire in result.output, f"the listing never names the {wire} wire"
