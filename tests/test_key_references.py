"""`api_key` may be a reference the config file can safely carry."""

from __future__ import annotations

import sys

import pytest

from ramp.config.loader import ConfigError
from ramp.config.secrets import describe_key, resolve_api_key


class TestResolution:
    def test_plain_text_still_works(self) -> None:
        assert resolve_api_key("sk-plain") == ("sk-plain", "plain")
        assert resolve_api_key(None) == (None, "unset")

    def test_an_env_reference_resolves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_PROVIDER_KEY", "from-the-environment")
        assert resolve_api_key("$ENV:MY_PROVIDER_KEY") == ("from-the-environment", "env")

    def test_a_missing_env_reference_names_the_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MY_PROVIDER_KEY", raising=False)
        with pytest.raises(ConfigError, match="MY_PROVIDER_KEY"):
            resolve_api_key("$ENV:MY_PROVIDER_KEY")

    def test_a_keyring_reference_without_the_extra_names_the_install_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "keyring", None)
        with pytest.raises(ConfigError, match=r"ramp\[keyring\]"):
            resolve_api_key("$KEYRING:openai/me")

    def test_a_keyring_reference_reads_the_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        fake = SimpleNamespace(get_password=lambda service, user: "ring-value" if (service, user) == ("openai", "me") else None)
        monkeypatch.setitem(sys.modules, "keyring", fake)
        assert resolve_api_key("$KEYRING:openai/me") == ("ring-value", "keyring")
        with pytest.raises(ConfigError, match="keyring set openai other"):
            resolve_api_key("$KEYRING:openai/other")


class TestDescription:
    def test_it_never_prints_the_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert describe_key("sk-secret-value") == "«set»"
        assert describe_key(None) == "unset"
        monkeypatch.delenv("K", raising=False)
        assert describe_key("$ENV:K") == "from $K (unset)"
        monkeypatch.setenv("K", "v")
        assert describe_key("$ENV:K") == "from $K"
        assert describe_key("$KEYRING:svc/me") == "from keyring svc/me"
