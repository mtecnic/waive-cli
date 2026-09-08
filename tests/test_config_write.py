"""Writing config back without destroying the file around it.

`ramp/config/write.py` exists because `yaml.safe_load` then `yaml.safe_dump` silently
throws away every comment and reshuffles every key -- someone flipping a toggle would not
expect to lose the notes explaining the rest of their configuration. That is the whole
contract, and until now nothing asserted it.

The sample below is the shipped config's shape: comments above keys, comments *inside*
sections, flow mappings in a list, and blank lines separating sections. Each of those is
a thing a round-trip loses.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ramp.config.write import ConfigWriteError, merge_list, set_block, set_scalar

SAMPLE = """\
# ramp configuration -- hand written
permission:
  # safe = ask before editing | dev = auto-edit | auto = no prompts
  mode: dev

providers:
  - {name: lan, url: "http://192.0.2.24:8000"}
  - {name: lan2, url: "http://192.0.2.30:8000", api_key: secret}

model:
  # the big box
  default: lan/unsloth--Qwen3.8-27B-NVFP4
  reasoning: hybrid

archive:
  enabled: false
"""

TREE = {
    "main": ["lan/big", "lan39/mid"],
    "subagent": ["lan39/mid", "lan2/small"],
    "mechanical": ["lan2/small"],
}


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(SAMPLE)
    return path


def comments(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith("#")]


class TestSetBlock:
    def test_a_nested_mapping_lands_under_its_section(self, config_file: Path) -> None:
        set_block(config_file, "model", "roles", TREE)
        loaded = yaml.safe_load(config_file.read_text())

        assert loaded["model"]["roles"] == TREE
        assert loaded["model"]["default"] == "lan/unsloth--Qwen3.8-27B-NVFP4"

    def test_an_empty_chain_is_a_list_not_null(self, config_file: Path) -> None:
        """A bare `subagent:` is YAML null and `roles.subagent` must be a list, so the
        file `ramp providers add --role` wrote on a fresh home did not load at all."""
        set_block(config_file, "model", "roles", {"main": ["lan/qwen"], "subagent": []})
        loaded = yaml.safe_load(config_file.read_text())

        assert loaded["model"]["roles"] == {"main": ["lan/qwen"], "subagent": []}

    def test_every_comment_survives(self, config_file: Path) -> None:
        """The reason this module is 200 lines of line-walking instead of two of yaml."""
        before = comments(config_file.read_text())
        set_block(config_file, "model", "roles", TREE)

        assert comments(config_file.read_text()) == before

    def test_nothing_outside_the_written_key_moves(self, config_file: Path) -> None:
        set_block(config_file, "model", "roles", TREE)
        after = config_file.read_text()

        for line in SAMPLE.splitlines():
            assert line in after.splitlines(), line

    def test_rewriting_replaces_rather_than_appends(self, config_file: Path) -> None:
        """Otherwise a second `ramp scan --auto` leaves two `roles:` keys."""
        set_block(config_file, "model", "roles", TREE)
        set_block(config_file, "model", "roles", {"main": ["lan/only"]})
        text = config_file.read_text()

        assert text.count("roles:") == 1
        assert yaml.safe_load(text)["model"]["roles"] == {"main": ["lan/only"]}
        assert "lan39/mid" not in text, "the old chain is gone, not orphaned"

    def test_a_following_section_is_untouched(self, config_file: Path) -> None:
        set_block(config_file, "model", "roles", TREE)
        set_block(config_file, "model", "roles", {"main": ["lan/only"]})

        assert yaml.safe_load(config_file.read_text())["archive"] == {"enabled": False}

    def test_a_missing_section_is_created(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("permission:\n  mode: dev\n")
        set_block(path, "model", "roles", TREE)

        loaded = yaml.safe_load(path.read_text())
        assert loaded["model"]["roles"] == TREE
        assert loaded["permission"]["mode"] == "dev"

    def test_a_missing_file_is_created(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        set_block(path, "model", "roles", TREE)

        assert yaml.safe_load(path.read_text())["model"]["roles"] == TREE

    def test_an_unreadable_file_raises_rather_than_writing(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.mkdir()
        with pytest.raises(ConfigWriteError):
            set_block(path, "model", "roles", TREE)


class TestMergeList:
    def test_new_entries_are_appended(self, config_file: Path) -> None:
        merge_list(config_file, "providers", [{"name": "lan39", "url": "http://10.0.0.39:8000"}])
        providers = yaml.safe_load(config_file.read_text())["providers"]

        assert [p["name"] for p in providers] == ["lan", "lan2", "lan39"]

    def test_an_entry_already_there_is_not_duplicated(self, config_file: Path) -> None:
        merge_list(config_file, "providers", [{"name": "lan", "url": "http://192.0.2.24:8000"}])
        providers = yaml.safe_load(config_file.read_text())["providers"]

        assert [p["name"] for p in providers] == ["lan", "lan2"]

    def test_a_known_url_under_a_different_name_is_not_re_added(
        self, config_file: Path
    ) -> None:
        """A scan names endpoints itself, so it must not re-add one the operator named."""
        merge_list(config_file, "providers", [{"name": "lan24", "url": "http://192.0.2.24:8000"}])

        assert "lan24" not in config_file.read_text()

    def test_existing_entries_keep_fields_a_scan_knows_nothing_about(
        self, config_file: Path
    ) -> None:
        """Rewriting the list from what was discovered would drop the api_key silently."""
        merge_list(config_file, "providers", [{"name": "lan39", "url": "http://10.0.0.39:8000"}])
        providers = yaml.safe_load(config_file.read_text())["providers"]

        assert providers[1]["api_key"] == "secret"

    def test_comments_survive(self, config_file: Path) -> None:
        before = comments(config_file.read_text())
        merge_list(config_file, "providers", [{"name": "lan39", "url": "http://10.0.0.39:8000"}])

        assert comments(config_file.read_text()) == before

    def test_a_missing_key_is_created(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("permission:\n  mode: dev\n")
        merge_list(path, "providers", [{"name": "lan", "url": "http://10.0.0.1:8000"}])

        assert yaml.safe_load(path.read_text())["providers"][0]["name"] == "lan"

    def test_a_taken_name_with_a_different_url_raises(self, config_file: Path) -> None:
        """Silently skipping the entry is the bug: the roles a scan writes next would
        reference a provider whose URL never landed in the file, and every session
        would resolve those refs against the wrong endpoint."""
        before = config_file.read_text()
        with pytest.raises(ConfigWriteError, match="lan"):
            merge_list(
                config_file, "providers", [{"name": "lan", "url": "http://192.0.2.24:9999"}]
            )
        assert config_file.read_text() == before

    def test_nothing_to_add_writes_nothing(self, config_file: Path) -> None:
        before = config_file.read_text()
        merge_list(config_file, "providers", [])

        assert config_file.read_text() == before


class TestTheyComposeWithSetScalar:
    def test_all_three_writers_on_one_file(self, config_file: Path) -> None:
        """What `ramp scan --auto` followed by `/archive on` actually does."""
        merge_list(config_file, "providers", [{"name": "lan39", "url": "http://10.0.0.39:8000"}])
        set_block(config_file, "model", "roles", TREE)
        set_scalar(config_file, "archive", "enabled", True)

        loaded = yaml.safe_load(config_file.read_text())
        assert [p["name"] for p in loaded["providers"]] == ["lan", "lan2", "lan39"]
        assert loaded["model"]["roles"] == TREE
        assert loaded["archive"]["enabled"] is True
        assert loaded["permission"]["mode"] == "dev"
        assert comments(config_file.read_text()) == comments(SAMPLE)

    def test_the_result_loads_as_a_real_config(self, config_file: Path) -> None:
        """A file that parses as YAML but not as a Config is still broken."""
        from ramp.config.schema import Config

        merge_list(config_file, "providers", [{"name": "lan39", "url": "http://10.0.0.39:8000"}])
        set_block(config_file, "model", "roles", TREE)

        config = Config(**yaml.safe_load(config_file.read_text()))
        assert config.model.role_chain("subagent") == ["lan39/mid", "lan2/small"]
        assert {p.name for p in config.providers} == {"lan", "lan2", "lan39"}
