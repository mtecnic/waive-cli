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

from ramp.config.write import (
    ConfigWriteError,
    key_lines,
    list_entry_lines,
    merge_list,
    remove_key,
    remove_list_entry,
    set_block,
    set_scalar,
)

SAMPLE = """\
# waive configuration -- hand written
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
        file `waive providers add --role` wrote on a fresh home did not load at all."""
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
        """Otherwise a second `waive scan --auto` leaves two `roles:` keys."""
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
        """What `waive scan --auto` followed by `/archive on` actually does."""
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


BOTH_DIALECTS = """\
model:
  # provider/model. The short name works; ramp resolves it to the full id.
  default: lan/stale-name
  # Tried in order if the primary is down or rate-limited.
  fallback_chain:
    - lan2/also-stale
  roles:
    main:
      - lan/actually-running
  reasoning: hybrid

providers:
  - name: lan
    url: http://192.0.2.24:8000
"""


class TestRemoveKey:
    """Removing a key is the one edit a user cannot eyeball afterwards."""

    def test_a_scalar_goes_with_the_comment_that_documents_it(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)

        assert remove_key(path, "model", "default") is True

        text = path.read_text()
        assert "default:" not in text
        assert "The short name works" not in text, "an orphan comment is worse than both"
        assert "reasoning: hybrid" in text
        assert "url: http://192.0.2.24:8000" in text

    def test_a_multi_line_value_goes_whole(self, tmp_path: Path) -> None:
        """`fallback_chain` is a list: stopping at the key line would strand its items."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)

        assert remove_key(path, "model", "fallback_chain") is True

        text = path.read_text()
        assert "fallback_chain" not in text
        assert "lan2/also-stale" not in text
        assert "lan/actually-running" in text, "the next key must survive"

    def test_everything_outside_the_span_survives_byte_for_byte(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)
        removed = key_lines(path, "model", "default")

        remove_key(path, "model", "default")

        expected = [ln for ln in BOTH_DIALECTS.splitlines() if ln not in removed]
        assert path.read_text().splitlines() == expected

    def test_the_roles_block_is_not_disturbed(self, tmp_path: Path) -> None:
        """The nested mapping is more indented than the keys around it."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)

        remove_key(path, "model", "default")
        remove_key(path, "model", "fallback_chain")

        loaded = yaml.safe_load(path.read_text())
        assert loaded["model"]["roles"] == {"main": ["lan/actually-running"]}
        assert loaded["model"]["reasoning"] == "hybrid"
        assert "default" not in loaded["model"]

    def test_an_absent_key_is_not_an_error(self, tmp_path: Path) -> None:
        """A migration removing four keys must not fail on the three a file never had."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)

        assert remove_key(path, "model", "subagent") is False
        assert path.read_text() == BOTH_DIALECTS

    def test_an_absent_section_and_an_absent_file_are_both_quiet(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)
        assert remove_key(path, "telemetry", "enabled") is False
        assert remove_key(tmp_path / "nothing.yaml", "model", "default") is False

    def test_key_lines_previews_without_touching_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_DIALECTS)

        preview = key_lines(path, "model", "fallback_chain")

        assert path.read_text() == BOTH_DIALECTS
        assert any("fallback_chain" in line for line in preview)
        assert any("lan2/also-stale" in line for line in preview)
        assert key_lines(path, "model", "subagent") == []

    def test_a_key_named_like_another_is_not_matched(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("model:\n  default_effort: high\n  reasoning: hybrid\n")

        assert remove_key(path, "model", "default") is False
        assert "default_effort: high" in path.read_text()

    def test_the_blank_line_before_the_next_section_survives(self, tmp_path: Path) -> None:
        """The separator is not the removed key's, so it stays.

        Asserted on a section that still has a key left, because a section emptied by the
        removal is itself removed -- see `TestAnEmptiedSectionGoesToo`.
        """
        path = tmp_path / "config.yaml"
        path.write_text(
            "model:\n  default: lan/x\n  reasoning: hybrid\n\nproviders:\n  - name: lan\n"
        )

        remove_key(path, "model", "default")

        assert path.read_text() == (
            "model:\n  reasoning: hybrid\n\nproviders:\n  - name: lan\n"
        )


NESTED_NAMES = """\
model:
  roles:
    main:
      - lan/a
    subagent:
      - lan/b
    mechanical:
      - lan/c
  reasoning: hybrid
"""


class TestASectionKeyIsNotItsNestedNamesake:
    """`model.roles` has children called `subagent` and `mechanical`.

    Those are exactly the names `model.subagent` and `model.mechanical` use, and every
    writer here found a key by matching `^(\\s+)key:` anywhere in the section body. So a
    write aimed at the section-level key landed on the nested one. Measured: a migration
    removing `model.subagent` and `model.mechanical` deleted two entire role chains out
    of a real config, and `set_scalar` left `subagent: lan/x` standing above its own
    list items -- not valid YAML at all.
    """

    def test_set_scalar_does_not_overwrite_a_nested_key(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(NESTED_NAMES)

        set_scalar(path, "model", "subagent", "lan/x")

        loaded = yaml.safe_load(path.read_text())
        assert loaded["model"]["roles"]["subagent"] == ["lan/b"], "the role chain survived"
        assert loaded["model"]["subagent"] == "lan/x"

    def test_remove_key_does_not_delete_a_nested_role(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(NESTED_NAMES)

        assert remove_key(path, "model", "mechanical") is False
        assert path.read_text() == NESTED_NAMES

        loaded = yaml.safe_load(path.read_text())
        assert set(loaded["model"]["roles"]) == {"main", "subagent", "mechanical"}

    def test_key_lines_previews_nothing_for_a_nested_namesake(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(NESTED_NAMES)

        assert key_lines(path, "model", "subagent") == []

    def test_the_real_section_level_key_is_still_found(self, tmp_path: Path) -> None:
        """The fix must not make the writers blind to the key they are actually for."""
        path = tmp_path / "config.yaml"
        path.write_text(NESTED_NAMES.replace("  reasoning:", "  subagent: lan/top\n  reasoning:"))

        assert key_lines(path, "model", "subagent") == ["  subagent: lan/top"]
        assert remove_key(path, "model", "subagent") is True

        loaded = yaml.safe_load(path.read_text())
        assert "subagent" not in loaded["model"]
        assert loaded["model"]["roles"]["subagent"] == ["lan/b"]


BOTH_STYLES = """\
# my config -- this comment must survive
providers:
  - name: lan
    url: http://192.0.2.24:8000
    timeout: 300
  # the little one
  - {name: lan2, url: "http://192.0.2.30:8000"}
  - {name: lan23, url: "http://192.0.2.23:8001"}   # switched off in March

model:
  roles:
    main:
      - lan/qwen
"""


class TestRemoveListEntry:
    """`merge_list` could only append, so a dead provider was permanent.

    A real config accumulated three endpoints whose hosts were gone, and the only
    remedy was hand-editing YAML: `waive scan --save` appends, `providers add` refuses a
    name that already maps elsewhere, and nothing anywhere could delete.
    """

    def test_a_block_style_entry_goes_whole(self, tmp_path: Path) -> None:
        """Stopping at the dash would strand `url:` and `timeout:` under the next item."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        assert remove_list_entry(path, "providers", name="lan") is True

        loaded = yaml.safe_load(path.read_text())
        assert [p["name"] for p in loaded["providers"]] == ["lan2", "lan23"]
        assert "timeout" not in path.read_text()

    def test_a_flow_style_entry_goes_whole(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        assert remove_list_entry(path, "providers", name="lan23") is True

        loaded = yaml.safe_load(path.read_text())
        assert [p["name"] for p in loaded["providers"]] == ["lan", "lan2"]
        assert "switched off in March" not in path.read_text()

    def test_the_comment_above_an_entry_goes_with_it(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        remove_list_entry(path, "providers", name="lan2")

        text = path.read_text()
        assert "the little one" not in text, "a comment describing a removed provider"
        assert "# my config -- this comment must survive" in text

    def test_everything_else_survives_byte_for_byte(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)
        removed = list_entry_lines(path, "providers", name="lan")

        remove_list_entry(path, "providers", name="lan")

        expected = [ln for ln in BOTH_STYLES.splitlines() if ln not in removed]
        assert path.read_text().splitlines() == expected

    def test_a_name_that_prefixes_another_is_not_matched(self, tmp_path: Path) -> None:
        """`lan` must not take `lan2` and `lan23` with it."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        remove_list_entry(path, "providers", name="lan")

        names = [p["name"] for p in yaml.safe_load(path.read_text())["providers"]]
        assert names == ["lan2", "lan23"]

    def test_it_can_be_addressed_by_url(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        assert remove_list_entry(path, "providers", url="http://192.0.2.30:8000") is True

        names = [p["name"] for p in yaml.safe_load(path.read_text())["providers"]]
        assert names == ["lan", "lan23"]

    def test_a_missing_entry_is_false_not_an_error(self, tmp_path: Path) -> None:
        """A prune removing several must not fail on one that has already gone."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        assert remove_list_entry(path, "providers", name="nowhere") is False
        assert path.read_text() == BOTH_STYLES

    def test_a_missing_section_or_file_is_quiet(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)
        assert remove_list_entry(path, "hooks", name="lan") is False
        assert remove_list_entry(tmp_path / "gone.yaml", "providers", name="lan") is False

    def test_it_refuses_to_guess_with_no_identity(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        with pytest.raises(ConfigWriteError):
            remove_list_entry(path, "providers")

    def test_the_model_section_after_the_list_is_untouched(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)

        remove_list_entry(path, "providers", name="lan23")

        loaded = yaml.safe_load(path.read_text())
        assert loaded["model"]["roles"]["main"] == ["lan/qwen"]

    def test_removal_and_merge_agree_on_identity(self, tmp_path: Path) -> None:
        """Same rule both ways, or an endpoint is un-removable and re-addable at once."""
        path = tmp_path / "config.yaml"
        path.write_text(BOTH_STYLES)
        entry = {"name": "lan2", "url": "http://192.0.2.30:8000"}

        remove_list_entry(path, "providers", url=entry["url"])
        merge_list(path, "providers", [entry])

        names = [p["name"] for p in yaml.safe_load(path.read_text())["providers"]]
        assert names.count("lan2") == 1


class TestMergeListStillGuardsTheScanPath:
    def test_merge_list_still_refuses_to_repoint_a_name(self, tmp_path: Path) -> None:
        """The guard a real bug produced, and the reason it must survive the CLI change.

        `waive providers add NAME --url NEW` now re-points, because that command names
        both halves and is someone saying "the box moved". `waive scan --save` calls
        `merge_list` directly with whatever it discovered, and a scan silently moving a
        name it did not choose is how every role ref once resolved to the wrong port.
        Only the explicit path changed; this one still refuses.
        """
        path = tmp_path / "config.yaml"
        path.write_text('providers:\n  - {name: lan, url: "http://192.0.2.24:8000"}\n')

        with pytest.raises(ConfigWriteError, match="already names a different url"):
            merge_list(path, "providers", [{"name": "lan", "url": "http://192.0.2.99:8000"}])

        assert "192.0.2.24" in path.read_text(), "the file was left alone"


class TestAnEmptiedSectionGoesToo:
    """The cascade a prune uncovered: an empty `key:` reads as `None` and fails validation.

    `Config.providers` wants a list and `Config.model` wants a mapping, so a bare
    `providers:` or `model:` makes the whole file unloadable — *"Input should be a valid
    dictionary"*. A tidy-up that leaves a config nothing can read is worse than the mess
    it removed. Found by pruning a two-provider file where both were silent: `providers:`
    emptied, and then `model:` emptied behind it once its only child was the role tree.
    """

    def test_removing_the_last_list_item_removes_the_key(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text('providers:\n  - {name: lan, url: "http://192.0.2.24:8000"}\n')

        remove_list_entry(path, "providers", name="lan")

        assert "providers:" not in path.read_text()
        assert yaml.safe_load(path.read_text()) in (None, {})

    def test_removing_the_last_key_removes_the_section(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("model:\n  default: lan/x\n")

        remove_key(path, "model", "default")

        assert "model:" not in path.read_text()

    def test_a_section_with_something_left_survives(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("model:\n  default: lan/x\n  reasoning: hybrid\n")

        remove_key(path, "model", "default")

        assert yaml.safe_load(path.read_text()) == {"model": {"reasoning": "hybrid"}}

    def test_a_comment_left_behind_is_not_deleted(self, tmp_path: Path) -> None:
        """A comment is ignored by YAML at any indent, so an orphan is untidy not broken
        -- and deleting a note somebody wrote is the more expensive mistake."""
        path = tmp_path / "config.yaml"
        path.write_text("# keep me\nproviders:\n  - {name: lan, url: \"http://192.0.2.24:8000\"}\n")

        remove_list_entry(path, "providers", name="lan")

        assert "# keep me" in path.read_text()

    def test_the_result_always_loads(self, tmp_path: Path) -> None:
        """The property that actually matters, asserted through the real loader."""
        import os

        from ramp.config.loader import load_config

        home = tmp_path / "home"
        home.mkdir()
        (home / "config.yaml").write_text(
            "model:\n  roles:\n    main:\n      - lan/qwen\n\n"
            'providers:\n  - {name: lan, url: "http://192.0.2.24:8000"}\n'
        )
        os.environ["RAMP_HOME"] = str(home)
        try:
            remove_list_entry(home / "config.yaml", "providers", name="lan")
            remove_key(home / "config.yaml", "model", "roles")
            config = load_config()
        finally:
            del os.environ["RAMP_HOME"]

        assert config.providers == []
        assert config.model.roles == {}
