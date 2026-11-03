"""examples/providers: adding endpoints, pointing roles at them, and the listing.

Only the config-writing path runs here. The network probe `waive providers add` makes
after writing is replaced at `ramp.cli.main._probe_provider`, the seam
`tests/test_providers_cli.py` uses, so the assertions are about what lands in
`~/.ramp/config.yaml` and what is printed -- never about a server answering.

The key is the point of two of these: `providers_key_env` exports a value that must
never appear in the output or the file, only the reference to it.
"""

from __future__ import annotations

import shlex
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
from tests.examples.corpus import Block, argv, assert_output, block, materialise, output

#: A value shaped like a key and belonging to nobody: the tests assert it is absent
#: from every byte ramp writes or prints.
providers_key_value = "or-v1-EXAMPLE-NOT-A-REAL-KEY"

#: What each documented address answers with. The README prints the model list the
#: probe returned, so the fake has to serve a different model per endpoint or the
#: output blocks would show one box's model under every other box's URL.
providers_serves = {
    "http://192.0.2.10:8000": ModelInfo(id="Qwen3.8-27B-NVFP4", context_window=262144),
    "http://192.0.2.11:8000": ModelInfo(id="qwen3.6-35b", context_window=131072),
    "https://openrouter.ai/api": ModelInfo(id="qwen/qwen3-235b-a22b", context_window=262144),
}


@pytest.fixture
def providers_probe(monkeypatch: pytest.MonkeyPatch) -> list[ProviderConfig]:
    """Stand in for the probe `providers add` makes; records what it was handed."""
    seen: list[ProviderConfig] = []

    async def probe(provider: ProviderConfig) -> tuple[bool, list[ModelInfo], str]:
        seen.append(provider)
        return True, [providers_serves[provider.url]], ""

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


def _shell_prelude(b: Block, home: Path) -> None:
    """Run the lines of a run block that are not the `waive` command.

    Only `cp` appears in this README, and it is executed rather than described: a
    setup step a reader is told to run and the test quietly does differently is the
    kind of drift these blocks exist to catch. `~/.ramp` resolves to the isolated
    home, which is what `RAMP_HOME` points at for the duration of the test.
    """
    for line in b.body.splitlines():
        tokens = shlex.split(line.strip())
        if not tokens or tokens[0] in ("waive", "ramp"):
            continue
        assert tokens[0] == "cp" and len(tokens) == 3, f"{b.location}: unhandled step {line!r}"
        source, target = (Path(t.replace("~/.ramp", str(home), 1)) for t in tokens[1:])
        shutil.copy(source, target)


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



def test_removing_a_provider_takes_its_role_refs_with_it(
    providers_home: Path, providers_probe: object
) -> None:
    """The README's own line. `merge_list` could only append, so this was impossible.

    A real config accumulated three endpoints whose hosts were gone and the only remedy
    was hand-editing YAML.
    """
    CliRunner().invoke(app, argv(block("providers", "add-lan")))
    CliRunner().invoke(app, argv(block("providers", "add-role")))

    result = CliRunner().invoke(app, argv(block("providers", "remove")))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "remove"), result.output)
    text = (providers_home / "config.yaml").read_text(encoding="utf-8")
    assert "192.0.2.11" not in text
    assert "lan2/" not in text, "the role ref went with the provider"

def test_the_hosted_listing_names_every_wire(
    providers_home: Path, providers_key_env: str
) -> None:
    listing = block("providers", "list-hosted")
    _shell_prelude(listing, providers_home)

    result = CliRunner().invoke(app, argv(listing))

    assert result.exit_code == 0, result.output
    assert_output(output("providers", "list-hosted"), result.output)
    assert providers_key_env not in result.output
    wires = {entry.get("api", "openai") for entry in _providers_in(providers_home).values()}
    assert wires == {"openai", "anthropic", "gemini", "bedrock"}, (
        "the README calls this four providers, one per wire"
    )
    for wire in sorted(wires):
        assert wire in result.output, f"the listing never names the {wire} wire"
