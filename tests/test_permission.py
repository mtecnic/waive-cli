"""Permission rule matching and decision tests."""

from __future__ import annotations

import pytest

from ramp.config.schema import PermissionConfig, PermissionRuleConfig
from ramp.permission.manager import PermissionManager, PermissionRequest, RecordingHandler
from ramp.permission.rules import PermissionRule, RuleSet


class TestRuleMatching:
    def test_action_only_rule_matches_any_resource(self) -> None:
        rule = PermissionRule(action="bash", policy="deny")
        assert rule.matches("bash", None)
        assert rule.matches("bash", "/anything")
        assert not rule.matches("edit", None)

    def test_wildcard_action_matches_everything(self) -> None:
        assert PermissionRule(action="*", policy="deny").matches("bash", None)

    @pytest.mark.parametrize(
        ("pattern", "path", "expected"),
        [
            ("**/*.py", "src/main.py", True),
            ("**/*.py", "main.py", True),
            ("**/*.py", "src/deep/nested/a.py", True),
            ("**/*.py", "src/main.js", False),
            (".env*", ".env", True),
            (".env*", ".env.local", True),
            ("src/*.py", "src/a.py", True),
            ("**/node_modules/**", "a/node_modules/b/c.js", True),
        ],
    )
    def test_glob_patterns(self, pattern: str, path: str, expected: bool) -> None:
        rule = PermissionRule(action="edit", policy="deny", path_pattern=pattern)
        assert rule.matches("edit", path) is expected

    def test_pattern_rule_needs_a_resource(self) -> None:
        rule = PermissionRule(action="edit", policy="deny", path_pattern="*.py")
        assert not rule.matches("edit", None)


class TestSpecificity:
    def test_narrow_rule_beats_broad_one_regardless_of_order(self) -> None:
        """A broad allow must not defeat a narrow deny just by being declared later."""
        broad = PermissionRule(action="edit", policy="auto", path_pattern="**/*")
        narrow = PermissionRule(action="edit", policy="deny", path_pattern=".env*")

        for ordering in ([broad, narrow], [narrow, broad]):
            matched = RuleSet(ordering).match("edit", ".env")
            assert matched is not None
            assert matched.policy == "deny"

    def test_path_scoped_rule_beats_action_only_rule(self) -> None:
        rules = RuleSet(
            [
                PermissionRule(action="edit", policy="auto"),
                PermissionRule(action="edit", policy="deny", path_pattern="secrets/*"),
            ]
        )
        assert rules.match("edit", "secrets/key.pem").policy == "deny"  # type: ignore[union-attr]
        assert rules.match("edit", "src/a.py").policy == "auto"  # type: ignore[union-attr]

    def test_no_match_returns_none(self) -> None:
        assert RuleSet([PermissionRule(action="bash", policy="deny")]).match("edit", "a") is None


class TestPolicyResolution:
    def test_falls_back_to_the_preset(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="safe"))
        assert manager.policy_for("read") == "auto"
        assert manager.policy_for("delete") == "deny"

    def test_rule_overrides_the_preset(self) -> None:
        manager = PermissionManager(
            PermissionConfig(
                mode="safe", rules=[PermissionRuleConfig(action="delete", policy="auto")]
            )
        )
        assert manager.policy_for("delete") == "auto"


class TestDecisions:
    async def test_auto_allows_without_a_handler(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="auto"))
        decision = await manager.check("bash")
        assert decision.allowed

    async def test_deny_refuses_and_explains(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="safe"))
        decision = await manager.check("delete")
        assert not decision.allowed
        assert "denied by" in (decision.reason or "")

    async def test_ask_prompts_and_honours_approval(self) -> None:
        handler = RecordingHandler(answer=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        decision = await manager.check("bash", "/tmp/x", tool_name="terminal")

        assert decision.allowed
        assert handler.seen[0].tool_name == "terminal"

    async def test_ask_without_a_handler_denies_loudly(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="dev"))
        decision = await manager.check("bash")
        assert not decision.allowed
        assert "no prompt is available" in (decision.reason or "")

    async def test_non_interactive_denies_with_a_clear_reason(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="dev"), non_interactive=True)
        decision = await manager.check("bash")
        assert not decision.allowed
        assert "non-interactive" in (decision.reason or "")


class TestSessionMemory:
    async def test_remembered_approval_skips_the_prompt(self) -> None:
        handler = RecordingHandler(answer=True, remember=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        await manager.check("bash", "/tmp/x")
        second = await manager.check("bash", "/tmp/x")

        assert second.allowed
        assert second.remembered
        assert len(handler.seen) == 1, "should only ask once"

    async def test_without_remember_it_asks_every_time(self) -> None:
        handler = RecordingHandler(answer=True, remember=False)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        await manager.check("bash", "/tmp/x")
        await manager.check("bash", "/tmp/x")
        assert len(handler.seen) == 2

    async def test_remembered_denial_is_also_honoured(self) -> None:
        handler = RecordingHandler(answer=False, remember=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        await manager.check("bash", "/tmp/x")
        second = await manager.check("bash", "/tmp/x")

        assert not second.allowed
        assert len(handler.seen) == 1

    async def test_explicit_session_grant(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="dev"))
        manager.grant_for_session("bash")
        assert (await manager.check("bash", "/anything")).allowed

    def test_request_describes_itself_readably(self) -> None:
        request = PermissionRequest(action="edit", resource="src/a.py", tool_name="patch")
        assert request.describe() == "edit src/a.py (via patch)"
