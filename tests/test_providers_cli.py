"""`waive providers add`: a hosted provider in one command, the key never on the command
line, and a listing that says where the key is and never what it is."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.config.schema import Config, ProviderConfig
from ramp.provider.endpoint import ModelInfo
from ramp.provider.registry import ProviderRegistry

SAMPLE = """\
# my config -- comments must survive
model:
  roles:
    main:
      - lan/qwen
    mechanical:
      - lan/qwen

providers:
  - {name: lan, url: "http://192.0.2.24:8000"}   # the LAN box
"""


@pytest.fixture
def home(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (isolated_home / "config.yaml").write_text(SAMPLE, encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    return isolated_home


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> list[ProviderConfig]:
    """Stand in for the network probe; records what would have been probed."""
    seen: list[ProviderConfig] = []

    async def fake(provider: ProviderConfig) -> tuple[bool, list[ModelInfo], str]:
        seen.append(provider)
        return True, [ModelInfo(id="anthropic/claude-sonnet-4.5", context_window=200_000)], ""

    monkeypatch.setattr("ramp.cli.main._probe_provider", fake)
    return seen


def providers_in(home: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    return {p["name"]: p for p in data["providers"]}


class TestAdd:
    def test_a_preset_with_the_variable_exported_is_one_word(
        self, home: Path, probe: list[ProviderConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
        result = CliRunner().invoke(app, ["providers", "add", "openrouter"])
        assert result.exit_code == 0, result.output

        entry = providers_in(home)["openrouter"]
        assert entry == {
            "name": "openrouter",
            "url": "https://openrouter.ai/api",
            "api_key": "$ENV:OPENROUTER_API_KEY",
        }
        assert "sk-or-secret" not in result.output
        assert "from $OPENROUTER_API_KEY" in result.output
        assert "serves 1 model" in result.output
        assert probe[0].api_key == "$ENV:OPENROUTER_API_KEY"
        text = (home / "config.yaml").read_text()
        assert "# my config -- comments must survive" in text and "# the LAN box" in text

    def test_an_unset_variable_is_referenced_and_flagged(
        self, home: Path, probe: list[ProviderConfig]
    ) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "openrouter", "--yes"])
        assert result.exit_code == 0, result.output
        assert providers_in(home)["openrouter"]["api_key"] == "$ENV:OPENROUTER_API_KEY"
        assert "export OPENROUTER_API_KEY" in result.output

    def test_key_reads_stdin_and_makes_the_file_private(
        self, home: Path, probe: list[ProviderConfig]
    ) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "openrouter", "--key"], input="sk-or-pasted\n")
        assert result.exit_code == 0, result.output
        assert providers_in(home)["openrouter"]["api_key"] == "sk-or-pasted"
        assert "sk-or-pasted" not in result.output
        assert "«set»" in result.output
        mode = stat.S_IMODE(os.stat(home / "config.yaml").st_mode)
        assert mode == 0o600

    def test_a_native_wire_preset_records_its_api(
        self, home: Path, probe: list[ProviderConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        result = CliRunner().invoke(app, ["providers", "add", "anthropic"])
        assert result.exit_code == 0, result.output
        entry = providers_in(home)["anthropic"]
        assert entry["api"] == "anthropic" and entry["url"] == "https://api.anthropic.com"

    def test_an_unknown_name_needs_a_url(self, home: Path, probe: list[ProviderConfig]) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "mybox"])
        assert result.exit_code == 2
        assert "--url" in result.output

        result = CliRunner().invoke(app, ["providers", "add", "mybox", "--url", "http://192.0.2.9:8000"])
        assert result.exit_code == 0, result.output
        assert providers_in(home)["mybox"] == {"name": "mybox", "url": "http://192.0.2.9:8000"}

    def test_the_same_name_at_another_url_is_re_pointed(
        self, home: Path, probe: list[ProviderConfig]
    ) -> None:
        """This used to be refused, and the refusal was aimed at the wrong caller.

        `merge_list` still raises "already names a different url", and must: a *scan*
        that wrote a name against one url while roles resolved against another is how
        every ref once pointed at the wrong port, and `waive scan --save` goes straight
        through that guard. See `test_merge_list_still_refuses_to_repoint_a_name`.

        But `providers add lan --url <new>` names both halves explicitly -- it is someone
        saying "this box moved" -- and refusing it left no way to record that short of
        hand-editing YAML. Remove then merge: the same write in two steps.
        """
        result = CliRunner().invoke(app, ["providers", "add", "lan", "--url", "http://192.0.2.99:8000"])
        assert result.exit_code == 0, result.output
        assert providers_in(home)["lan"]["url"] == "http://192.0.2.99:8000"
        assert sum(1 for name in providers_in(home) if name == "lan") == 1

    def test_adding_it_twice_writes_nothing(self, home: Path, probe: list[ProviderConfig]) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "lan", "--url", "http://192.0.2.24:8000"])
        assert result.exit_code == 0, result.output
        assert "already configured" in result.output
        assert len(probe) == 1, "still probed"

    def test_the_same_url_under_another_name_writes_nothing(
        self, home: Path, probe: list[ProviderConfig]
    ) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "box", "--url", "http://192.0.2.24:8000/"])
        assert result.exit_code == 0, result.output
        assert "already configured as lan" in result.output
        assert "box" not in providers_in(home)
        assert probe[0].name == "lan"

    def test_role_puts_the_model_first_and_keeps_the_rest(
        self, home: Path, probe: list[ProviderConfig], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENROUTER_API_KEY", "x")
        result = CliRunner().invoke(
            app,
            ["providers", "add", "openrouter", "--role", "main", "--model", "anthropic/claude-sonnet-4.5"],
        )
        assert result.exit_code == 0, result.output
        roles = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert roles["main"] == ["openrouter/anthropic/claude-sonnet-4.5", "lan/qwen"]
        assert roles["mechanical"] == ["lan/qwen"], "other roles untouched"
        assert "main now runs openrouter/anthropic/claude-sonnet-4.5 first" in result.output

    def test_role_without_a_model_is_a_usage_error(self, home: Path, probe: list[ProviderConfig]) -> None:
        result = CliRunner().invoke(app, ["providers", "add", "openrouter", "--role", "main"])
        assert result.exit_code == 2
        assert "--model" in result.output
        assert "openrouter" not in providers_in(home)

    def test_an_unreachable_provider_is_still_written(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def down(provider: ProviderConfig) -> tuple[bool, list[ModelInfo], str]:
            return False, [], "connection refused"

        monkeypatch.setattr("ramp.cli.main._probe_provider", down)
        result = CliRunner().invoke(app, ["providers", "add", "mybox", "--url", "http://192.0.2.9:8000"])
        assert result.exit_code == 0, result.output
        assert "not reachable yet: connection refused" in result.output
        assert "mybox" in providers_in(home)


class TestList:
    def test_shows_where_the_key_is_never_what(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (home / "config.yaml").write_text(
            SAMPLE
            + '  - {name: hosted, url: "https://api.example.com", api_key: "sk-live-secret"}\n'
            + '  - {name: env, url: "https://env.example.com", api_key: "$ENV:NOPE_KEY"}\n'
        )
        monkeypatch.delenv("NOPE_KEY", raising=False)
        result = CliRunner().invoke(app, ["providers", "list"])
        assert result.exit_code == 0, result.output
        assert "sk-live-secret" not in result.output
        assert "«set»" in result.output
        assert "from $NOPE_KEY (unset)" in result.output
        assert "192.0.2.24" in result.output


class TestKeyedListing:
    async def test_an_openai_wire_with_a_key_lists_through_the_endpoint(
        self, tmp_path: Path
    ) -> None:
        """OpenAI's own /v1/models is 401 without the key. The shared unauthenticated
        probe reported "auth required" for a provider that was fully configured."""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.headers.get("authorization") != "Bearer sk-test":
                return httpx.Response(401, json={"error": "no"})
            return httpx.Response(200, json={"data": [{"id": "gpt-x", "context_length": 128000}]})

        config = Config(providers=[ProviderConfig(name="hosted", url="https://api.example.com", api_key="sk-test")])
        registry = ProviderRegistry(config, tmp_path)
        registry._endpoints["hosted"]._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            models = await registry.models_for("hosted")
        finally:
            await registry.aclose()
        assert [m.id for m in models] == ["gpt-x"]
        assert models[0].context_window == 128000
        assert seen and seen[0].url.path == "/v1/models"

    async def test_a_lan_box_without_a_key_still_uses_the_shared_probe(self, tmp_path: Path) -> None:
        config = Config(providers=[ProviderConfig(name="lan", url="http://192.0.2.24:8000")])
        registry = ProviderRegistry(config, tmp_path)
        calls: list[str] = []

        async def fake_discover(url: str, **kwargs: Any) -> Any:
            calls.append(url)
            from ramp.provider.cache import DiscoveryResult

            return DiscoveryResult(address=url, healthy=True, models=[ModelInfo(id="q", context_window=1)])

        registry._discovery.discover = fake_discover  # type: ignore[method-assign]
        try:
            await registry.models_for("lan")
        finally:
            await registry.aclose()
        assert calls == ["http://192.0.2.24:8000"]


BOTH_DIALECTS_HOME = """\
# my config -- comments must survive
model:
  # the old key, left behind
  default: lan/gone-from-this-box
  fallback_chain:
    - lan/also-gone
  roles:
    main:
      - lan/qwen
    subagent:
      - lan/qwen
    mechanical:
      - lan/qwen

providers:
  - {name: lan, url: "http://192.0.2.24:8000"}   # the LAN box
"""


class TestMigratingOffTheOldDialect:
    """Two dialects in one file, and the dead one looked authoritative.

    `role_chain` ignores the pre-`roles` keys once `roles:` names the role, so on a real
    config `model.default` named `unsloth--Qwen3.8-27B-NVFP4` -- gone from every box --
    while turns ran `Qwen3.8-27B`. Nothing reported it: `stale_refs` is fed from
    `role_chain` on purpose, so a superseded ref was never even a candidate.
    """

    @pytest.fixture
    def home(self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        (isolated_home / "config.yaml").write_text(BOTH_DIALECTS_HOME, encoding="utf-8")
        return isolated_home

    def test_migrate_removes_the_dead_keys_and_keeps_the_comments(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["config", "migrate", "--yes"])

        assert result.exit_code == 0, result.output
        text = (home / "config.yaml").read_text(encoding="utf-8")
        assert "default:" not in text
        assert "fallback_chain" not in text
        assert "# my config -- comments must survive" in text
        assert "# the LAN box" in text

    def test_routing_is_identical_afterwards(self, home: Path) -> None:
        """A migration that changed which model ran would be a much worse thing."""
        before = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]

        CliRunner().invoke(app, ["config", "migrate", "--yes"])

        after = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert after == before

    def test_declining_writes_nothing(self, home: Path) -> None:
        original = (home / "config.yaml").read_text(encoding="utf-8")

        result = CliRunner().invoke(app, ["config", "migrate"], input="n\n")

        assert result.exit_code == 0
        assert (home / "config.yaml").read_text(encoding="utf-8") == original

    def test_it_says_so_when_there_is_nothing_to_do(self, home: Path) -> None:
        CliRunner().invoke(app, ["config", "migrate", "--yes"])

        result = CliRunner().invoke(app, ["config", "migrate", "--yes"])

        assert result.exit_code == 0
        assert "already migrated" in result.output

    def test_explain_names_the_inert_keys_without_failing(self, home: Path) -> None:
        """Advisory, never a veto (invariant 16): dead ink is not a broken command."""
        result = CliRunner().invoke(app, ["config", "--explain"])

        assert result.exit_code == 0, result.output
        assert "set but never read" in result.output
        assert "model.default" in result.output

    def test_a_legacy_only_config_is_not_nagged(self, isolated_home: Path) -> None:
        """With no `roles:` block those keys ARE the routing -- the false alarm to avoid."""
        (isolated_home / "config.yaml").write_text(
            "model:\n  default: lan/qwen\n\nproviders:\n"
            '  - {name: lan, url: "http://192.0.2.24:8000"}\n',
            encoding="utf-8",
        )

        result = CliRunner().invoke(app, ["config", "--explain"])

        assert result.exit_code == 0
        assert "set but never read" not in result.output


WITH_DEAD = """\
# hand-written, this comment must survive
model:
  roles:
    main:
      - lan/qwen
      - gone/model
    subagent:
      - gone/model
    mechanical:
      - lan/qwen

providers:
  - name: lan
    url: http://192.0.2.24:8000
    timeout: 300
  - {name: gone, url: "http://192.0.2.99:8000"}
  - {name: openrouter, url: "https://openrouter.ai/api"}
"""


class TestRemovingAProvider:
    """`merge_list` only appends, so a dead provider was permanent.

    A real config accumulated three endpoints whose hosts were gone: `scan --save`
    appends, `providers add` refused the name, and nothing could delete. The remedy was
    hand-editing YAML.
    """

    @pytest.fixture
    def home(self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        (isolated_home / "config.yaml").write_text(WITH_DEAD, encoding="utf-8")
        return isolated_home

    def test_it_removes_the_provider_and_keeps_the_comments(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["providers", "remove", "gone", "--yes"])

        assert result.exit_code == 0, result.output
        text = (home / "config.yaml").read_text(encoding="utf-8")
        assert "192.0.2.99" not in text
        assert "# hand-written, this comment must survive" in text
        assert providers_in(home).keys() == {"lan", "openrouter"}

    def test_it_strips_the_dead_refs_from_every_role(self, home: Path) -> None:
        CliRunner().invoke(app, ["providers", "remove", "gone", "--yes"])

        roles = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert roles["main"] == ["lan/qwen"]
        assert "subagent" not in roles, "a role left with nothing is omitted, not empty"
        assert roles["mechanical"] == ["lan/qwen"]

    def test_it_does_not_re_rank_what_is_left(self, home: Path) -> None:
        """The user deleted an endpoint; they did not ask for new routing."""
        CliRunner().invoke(app, ["providers", "remove", "gone", "--yes"])

        roles = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert roles["main"][0] == "lan/qwen", "the surviving primary stayed the primary"

    def test_it_says_when_a_role_is_left_with_nothing(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["providers", "remove", "gone", "--yes"])

        assert "subagent has no models left" in result.output

    def test_an_unknown_name_exits_one(self, home: Path) -> None:
        before = (home / "config.yaml").read_text(encoding="utf-8")

        result = CliRunner().invoke(app, ["providers", "remove", "nowhere", "--yes"])

        assert result.exit_code == 1
        assert (home / "config.yaml").read_text(encoding="utf-8") == before

    def test_it_refuses_rather_than_deletes_without_yes(self, home: Path) -> None:
        """No tty and no --yes: this edits a hand-written file and there is no undo."""
        before = (home / "config.yaml").read_text(encoding="utf-8")

        result = CliRunner().invoke(app, ["providers", "remove", "gone"])

        assert result.exit_code == 1
        assert (home / "config.yaml").read_text(encoding="utf-8") == before
        assert "--yes" in result.output

    def test_it_shows_the_lines_it_would_remove(self, home: Path) -> None:
        result = CliRunner().invoke(app, ["providers", "remove", "gone"])

        assert "192.0.2.99" in result.output


class TestRepointingAMovedBox:
    @pytest.fixture
    def home(self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        (isolated_home / "config.yaml").write_text(WITH_DEAD, encoding="utf-8")
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        return isolated_home

    def test_a_name_that_moved_is_re_pointed(self, home: Path, probe: list) -> None:
        """`merge_list` raised "rename one of them", so a moved box was unfixable.

        The guard is right -- writing a name against one url while roles resolve against
        another pointed every ref at the wrong port once -- but it left no way to record
        that a machine had changed address short of editing YAML.
        """
        result = CliRunner().invoke(
            app, ["providers", "add", "lan", "--url", "http://192.0.2.77:9000", "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert providers_in(home)["lan"]["url"] == "http://192.0.2.77:9000"
        assert len([p for p in providers_in(home) if p == "lan"]) == 1

    def test_it_says_that_the_box_moved(self, home: Path, probe: list) -> None:
        result = CliRunner().invoke(
            app, ["providers", "add", "lan", "--url", "http://192.0.2.77:9000", "--yes"]
        )

        assert "moves" in result.output

    def test_the_other_providers_are_untouched(self, home: Path, probe: list) -> None:
        CliRunner().invoke(
            app, ["providers", "add", "lan", "--url", "http://192.0.2.77:9000", "--yes"]
        )

        assert providers_in(home)["openrouter"]["url"] == "https://openrouter.ai/api"


class TestPruningWhatNoLongerAnswers:
    """Opt-in, names every provider, defaults to no.

    A host that is merely switched off looks exactly like one that is gone, so this
    cannot be the default behaviour of a scan.
    """

    @pytest.fixture
    def home(self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        (isolated_home / "config.yaml").write_text(WITH_DEAD, encoding="utf-8")
        return isolated_home

    def _offer(self, home: Path) -> Any:
        from ramp.cli.main import _offer_prune
        from ramp.config.loader import load_config

        return _offer_prune, load_config()

    def test_a_hosted_provider_is_never_offered(self, home: Path) -> None:
        """The bug caught on a real config: it offered to delete a configured API key.

        A LAN scan cannot reach openrouter.ai, so every hosted provider is "silent" by
        construction. Pruning one is not removing a dead endpoint, it is deleting
        something this command has no way to have an opinion about.
        """
        offer, config = self._offer(home)

        offer(config, [], True)

        assert "openrouter" in providers_in(home), "a hosted key was nearly deleted"

    def test_a_silent_local_provider_is_pruned(self, home: Path) -> None:
        offer, config = self._offer(home)

        offer(config, [], True)

        assert "gone" not in providers_in(home)

    def test_a_provider_that_answered_survives(self, home: Path) -> None:
        from ramp.provider.cache import DiscoveryResult

        offer, config = self._offer(home)
        live = [DiscoveryResult(address="http://192.0.2.24:8000", healthy=True)]

        offer(config, live, True)

        assert "lan" in providers_in(home)
        assert "gone" not in providers_in(home)

    def test_without_yes_it_writes_nothing(self, home: Path) -> None:
        before = (home / "config.yaml").read_text(encoding="utf-8")
        offer, config = self._offer(home)

        offer(config, [], False)

        assert (home / "config.yaml").read_text(encoding="utf-8") == before

    def test_the_dead_refs_go_with_them(self, home: Path) -> None:
        from ramp.provider.cache import DiscoveryResult

        offer, config = self._offer(home)
        live = [DiscoveryResult(address="http://192.0.2.24:8000", healthy=True)]

        offer(config, live, True)

        roles = yaml.safe_load((home / "config.yaml").read_text())["model"]["roles"]
        assert all("gone/" not in ref for chain in roles.values() for ref in chain)
        assert roles["main"] == ["lan/qwen"]

    def test_pruning_everything_leaves_a_config_that_still_loads(self, home: Path) -> None:
        """`set_block` with an empty mapping writes `roles:` with no body.

        YAML reads that as `None` and pydantic rejects it -- `model.roles Input should be
        a valid dictionary` -- so a prune that removed every local provider left a config
        that would not load at all, which is much worse than the state it was fixing. An
        absent `roles:` is valid: `role_chain` falls through, and with nothing configured
        `resolve` picks implicitly from the first provider.
        """
        from ramp.config.loader import load_config

        offer, config = self._offer(home)

        offer(config, [], True)

        reloaded = load_config()
        assert reloaded.model.roles == {}
        assert "roles:" not in (home / "config.yaml").read_text()
