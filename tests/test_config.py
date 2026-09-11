"""Behavioural tests for the config layer.

These assert the *precedence order actually holds*, which is the only thing the
layering exists to guarantee.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ramp.config.loader import (
    deep_merge,
    find_project_config,
    global_config_path,
    load_config,
    profile_config_path,
)
from ramp.config.preset import preset_policy
from ramp.config.profile import ensure_profile, list_profiles
from ramp.config.schema import Config, ProviderConfig
from ramp.error.types import ConfigError


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


class TestPrecedence:
    def test_defaults_apply_with_no_files(self, workspace: Path) -> None:
        cfg = load_config(workdir=workspace)
        assert cfg.agent.max_iterations == 50
        assert cfg.permission.mode == "dev"
        assert cfg.providers == []

    def test_project_overrides_global(self, isolated_home: Path, workspace: Path) -> None:
        _write_yaml(global_config_path(isolated_home), {"agent": {"max_iterations": 10}})
        _write_yaml(workspace / ".ramp.yaml", {"agent": {"max_iterations": 20}})

        cfg = load_config(workdir=workspace, home=isolated_home)
        assert cfg.agent.max_iterations == 20

    def test_profile_overrides_global_and_project_overrides_profile(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        _write_yaml(global_config_path(isolated_home), {"agent": {"max_iterations": 10}})
        _write_yaml(
            profile_config_path("work", isolated_home), {"agent": {"max_iterations": 30}}
        )
        _write_yaml(workspace / ".ramp.yaml", {"profile": "work"})

        # Selecting the profile is executable (it chooses the MCP servers), so the
        # project must be trusted first; untrusted, the key is skipped.
        assert load_config(workdir=workspace, home=isolated_home).profile == "default"
        cfg = load_config(workdir=workspace, home=isolated_home, trusted=True)
        assert cfg.profile == "work"
        assert cfg.agent.max_iterations == 30

    def test_a_project_cannot_raise_the_permission_mode(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        _write_yaml(global_config_path(isolated_home), {"permission": {"mode": "dev"}})
        _write_yaml(workspace / ".ramp.yaml", {"permission": {"mode": "auto"}})
        assert load_config(workdir=workspace, home=isolated_home).permission.mode == "dev"

    def test_a_project_can_lower_the_permission_mode(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        _write_yaml(global_config_path(isolated_home), {"permission": {"mode": "dev"}})
        _write_yaml(workspace / ".ramp.yaml", {"permission": {"mode": "safe"}})
        assert load_config(workdir=workspace, home=isolated_home).permission.mode == "safe"

    def test_project_auto_rules_are_dropped_and_ask_rules_kept(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        _write_yaml(workspace / ".ramp.yaml", {"permission": {"rules": [
            {"action": "bash", "policy": "auto"},
            {"action": "edit", "policy": "ask", "path_pattern": "**/*.py"},
        ]}})
        rules = load_config(workdir=workspace, home=isolated_home).permission.rules
        assert [(r.action, r.policy) for r in rules] == [("edit", "ask")]

    def test_the_cli_still_raises_the_mode_above_a_project_file(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        """The user acting is not the project acting."""
        _write_yaml(workspace / ".ramp.yaml", {"permission": {"mode": "safe"}})
        cfg = load_config(
            workdir=workspace, home=isolated_home, cli_overrides={"permission": {"mode": "auto"}}
        )
        assert cfg.permission.mode == "auto"

    def test_env_beats_everything(
        self, isolated_home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ARCH.md puts env above CLI args; this pins that stated order."""
        _write_yaml(global_config_path(isolated_home), {"agent": {"max_iterations": 10}})
        _write_yaml(workspace / ".ramp.yaml", {"agent": {"max_iterations": 20}})
        monkeypatch.setenv("RAMP_AGENT__MAX_ITERATIONS", "99")

        cfg = load_config(
            workdir=workspace,
            home=isolated_home,
            cli_overrides={"agent": {"max_iterations": 40}},
        )
        assert cfg.agent.max_iterations == 99

    def test_cli_beats_project(self, isolated_home: Path, workspace: Path) -> None:
        _write_yaml(workspace / ".ramp.yaml", {"agent": {"max_iterations": 20}})
        cfg = load_config(
            workdir=workspace,
            home=isolated_home,
            cli_overrides={"agent": {"max_iterations": 40}},
        )
        assert cfg.agent.max_iterations == 40

    def test_sibling_keys_survive_partial_override(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        """A layer setting one nested key must not wipe its siblings."""
        _write_yaml(
            global_config_path(isolated_home),
            {"agent": {"max_iterations": 10, "doom_threshold": 7}},
        )
        _write_yaml(workspace / ".ramp.yaml", {"agent": {"max_iterations": 20}})

        cfg = load_config(workdir=workspace, home=isolated_home)
        assert cfg.agent.max_iterations == 20
        assert cfg.agent.doom_threshold == 7


class TestEnvLayer:
    @pytest.mark.parametrize(
        ("var", "raw", "path", "expected"),
        [
            ("RAMP_ARCHIVE__ENABLED", "true", "archive.enabled", True),
            ("RAMP_ARCHIVE__ENABLED", "false", "archive.enabled", False),
            ("RAMP_ARCHIVE__ENABLED", "yes", "archive.enabled", True),
            ("RAMP_DISCOVERY__TTL_SECONDS", "42", "discovery.ttl_seconds", 42),
            ("RAMP_DISCOVERY__PROBE_TIMEOUT", "1.5", "discovery.probe_timeout", 1.5),
            (
                "RAMP_DISCOVERY__SCAN_PORTS",
                "[8000, 8001]",
                "discovery.scan_ports",
                [8000, 8001],
            ),
        ],
    )
    def test_scalar_coercion(
        self,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        var: str,
        raw: str,
        path: str,
        expected: object,
    ) -> None:
        monkeypatch.setenv(var, raw)
        cfg: object = load_config(workdir=workspace)
        for part in path.split("."):
            cfg = getattr(cfg, part)
        assert cfg == expected

    def test_string_value_stays_a_string(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """YAML would happily turn some model names into other types; it must not."""
        monkeypatch.setenv("RAMP_MODEL__DEFAULT", "lan/qwen3.6-27b")
        cfg = load_config(workdir=workspace)
        assert cfg.model.default == "lan/qwen3.6-27b"

    def test_a_value_that_yaml_would_read_as_a_boolean(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`off` is one of `model.reasoning`'s four legal values AND a YAML 1.1 boolean.

        The env layer mapped it to `False` itself, so `RAMP_MODEL__REASONING=off` --
        the single most likely reason to reach for this variable -- reached the schema as
        a bool and refused to start. Found when an A/B run of exactly that could not
        launch.
        """
        monkeypatch.setenv("RAMP_MODEL__REASONING", "off")
        assert load_config(workdir=workspace).model.reasoning == "off"

    def test_a_boolean_field_still_takes_the_usual_words(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing was lost by handing raw strings to pydantic: it already accepts
        true/yes/on/1 and their negatives for a bool field."""
        for word, expected in (("true", True), ("yes", True), ("1", True),
                               ("false", False), ("no", False), ("off", False)):
            monkeypatch.setenv("RAMP_ARCHIVE__PUSH", word)
            assert load_config(workdir=workspace).archive.push is expected, word

    def test_a_list_still_parses(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Structured values announce themselves with a bracket, which is the only case
        that still needs YAML."""
        monkeypatch.setenv("RAMP_TELEMETRY__SINKS", "[jsonl, log]")
        assert load_config(workdir=workspace).telemetry.sinks == ["jsonl", "log"]

    def test_nested_path_via_double_underscore(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RAMP_AGENT__COMPACTION_THRESHOLD", "0.5")
        cfg = load_config(workdir=workspace)
        assert cfg.agent.compaction_threshold == 0.5

    def test_reserved_vars_are_not_config_keys(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RAMP_HOME relocates state; it must not become a config field and fail validation."""
        monkeypatch.setenv("RAMP_HOME", str(workspace / "home"))
        cfg = load_config(workdir=workspace)
        assert cfg.profile == "default"


class TestCorruptRecovery:
    def test_unparseable_global_config_is_backed_up_not_fatal(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        path = global_config_path(isolated_home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("agent: {this is: [not, valid", encoding="utf-8")

        cfg = load_config(workdir=workspace, home=isolated_home)

        assert cfg.agent.max_iterations == 50, "should fall back to defaults"
        backups = list(path.parent.glob("config.yaml.*.bak"))
        assert len(backups) == 1, "corrupt file should be preserved for recovery"
        assert not path.exists()

    def test_non_mapping_config_is_backed_up(self, isolated_home: Path, workspace: Path) -> None:
        path = global_config_path(isolated_home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("- just\n- a\n- list\n", encoding="utf-8")

        load_config(workdir=workspace, home=isolated_home)
        assert list(path.parent.glob("config.yaml.*.bak"))

    def test_unknown_key_is_a_hard_error(self, isolated_home: Path, workspace: Path) -> None:
        """Typos in config should be loud, not silently ignored."""
        _write_yaml(global_config_path(isolated_home), {"agnet": {"max_iterations": 10}})
        with pytest.raises(ConfigError):
            load_config(workdir=workspace, home=isolated_home)


class TestProjectDiscovery:
    def test_finds_config_in_parent_directory(self, workspace: Path) -> None:
        nested = workspace / "src" / "deep"
        nested.mkdir(parents=True)
        (workspace / ".ramp.yaml").write_text("agent: {max_iterations: 7}\n", encoding="utf-8")

        assert find_project_config(nested) == workspace / ".ramp.yaml"

    def test_stops_at_git_boundary(self, tmp_path: Path) -> None:
        """A .ramp.yaml above the repo root must not leak into the project."""
        outer = tmp_path / "outer"
        repo = outer / "repo"
        repo.mkdir(parents=True)
        (repo / ".git").mkdir()
        (outer / ".ramp.yaml").write_text("agent: {max_iterations: 7}\n", encoding="utf-8")

        assert find_project_config(repo) is None


class TestSchema:
    def test_provider_url_is_normalised(self) -> None:
        assert ProviderConfig(name="p", url="192.0.2.24:8000").url == "http://192.0.2.24:8000"
        assert ProviderConfig(name="p", url="http://x:1/").url == "http://x:1"

    def test_model_ref_splits_on_first_slash_only(self) -> None:
        """Real vLLM model IDs contain slashes, e.g. /app/models/unsloth--Qwen3.8-27B."""
        cfg = Config()
        provider, model = cfg.resolve_model_ref("lan/app/models/unsloth--Qwen3.8-27B-NVFP4")
        assert provider == "lan"
        assert model == "app/models/unsloth--Qwen3.8-27B-NVFP4"

    def test_model_ref_without_provider_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="provider/model"):
            Config().resolve_model_ref("llama3")


class TestDeepMerge:
    def test_lists_replace_rather_than_concatenate(self) -> None:
        merged = deep_merge({"providers": [{"name": "a"}]}, {"providers": [{"name": "b"}]})
        assert merged["providers"] == [{"name": "b"}]

    def test_nested_maps_merge(self) -> None:
        merged = deep_merge({"a": {"x": 1, "y": 2}}, {"a": {"y": 3}})
        assert merged == {"a": {"x": 1, "y": 3}}


class TestProfiles:
    def test_ensure_creates_full_tree(self, isolated_home: Path) -> None:
        paths = ensure_profile("work", isolated_home)
        assert paths.skills_dir.is_dir()
        assert paths.checkpoint_dir.is_dir()
        assert paths.sessions_db.parent.is_dir()

    def test_list_puts_default_first(self, isolated_home: Path) -> None:
        for name in ("zeta", "default", "alpha"):
            ensure_profile(name, isolated_home)
        assert list_profiles(isolated_home) == ["default", "alpha", "zeta"]


class TestPresets:
    def test_safe_denies_delete_dev_asks(self) -> None:
        assert preset_policy("safe", "delete") == "deny"
        assert preset_policy("dev", "delete") == "ask"
        assert preset_policy("auto", "bash") == "auto"

    def test_unknown_action_asks_rather_than_allows(self) -> None:
        assert preset_policy("auto", "launch_missiles") == "ask"


class TestUnrelatedEnvVars:
    """The environment is shared with everything else on the machine.

    A typo in a config *file* should be loud, but an unrelated RAMP_-prefixed variable
    exported by some other tool must not make ramp unstartable.
    """

    def test_an_unknown_env_var_is_ignored_not_fatal(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RAMP_DEBUG_TOOLS", "1")
        monkeypatch.setenv("RAMP_SOMETHING_ELSE", "yes")

        config = load_config(workdir=workspace)
        assert config.agent.max_iterations == 50

    def test_a_real_env_key_still_applies(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RAMP_UNRELATED", "x")
        monkeypatch.setenv("RAMP_AGENT__MAX_ITERATIONS", "7")

        assert load_config(workdir=workspace).agent.max_iterations == 7

    def test_a_typo_in_a_config_file_is_still_loud(
        self, isolated_home: Path, workspace: Path
    ) -> None:
        _write_yaml(global_config_path(isolated_home), {"agnet": {"max_iterations": 1}})
        with pytest.raises(ConfigError):
            load_config(workdir=workspace, home=isolated_home)


class TestTheConfigDumpNeverPrintsAKey:
    def test_a_plain_key_is_shown_as_set(self) -> None:
        from ramp.cli.main import _config_yaml
        from ramp.config.schema import Config, ProviderConfig

        config = Config(providers=[
            ProviderConfig(name="lan", url="http://192.0.2.10:8000", api_key="sk-proj-abcdefghijklmnopqrstuvwxyz012345"),
            ProviderConfig(name="env", url="http://192.0.2.11:8000", api_key="$ENV:LAN_KEY"),
        ])
        text = _config_yaml(config)
        assert "sk-proj-abcdefghijklmnopqrstuvwxyz012345" not in text
        assert "«set»" in text
        assert "from $LAN_KEY" in text

    def test_a_key_reference_reaches_the_endpoint_resolved(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from ramp.config.schema import Config, ProviderConfig
        from ramp.provider.registry import ProviderRegistry

        monkeypatch.setenv("LAN_KEY", "resolved-value-here")
        config = Config(providers=[ProviderConfig(name="env", url="http://192.0.2.11:8000", api_key="$ENV:LAN_KEY")])
        registry = ProviderRegistry(config, tmp_path / "cache")
        assert registry._endpoints["env"].api_key == "resolved-value-here"
        assert config.providers[0].api_key == "$ENV:LAN_KEY", "the config keeps the reference"
