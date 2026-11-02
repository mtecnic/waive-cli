"""Permission rule matching and decision tests."""

from __future__ import annotations

import time

import pytest

from ramp.config.schema import PermissionConfig, PermissionRuleConfig
from ramp.permission.manager import PermissionManager, PermissionRequest, RecordingHandler
from ramp.permission.rules import PermissionRule, RuleSet, match_path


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

    @pytest.mark.parametrize(
        ("path", "pattern", "expected"),
        [
            ("/r/x/.git/hooks/pre-commit", "**/.git/hooks/**", True),
            ("/a/b/c", "**/b/c", True),
            ("/a/bb/c", "**/b/c", False),
            ("/a/b", "**/a/b", True),
            ("//a/b", "**/a/b", True),
            ("x/y/z", "**/y/z", True),
            ("x/y/z", "**/x/y/z", True),
            ("/", "**/a", False),
            ("a/b.pem", "**/*.pem", True),
            ("a/b.pem/x", "**/*.pem", False),
            # The suffixes are of the normalised path, which drops the trailing `/`.
            ("//x/", "**/*/x", True),
        ],
    )
    def test_a_double_star_tail_matches_any_suffix(self, path: str, pattern: str, expected: bool) -> None:
        assert match_path(path, pattern) is expected

    def test_a_long_path_against_a_star_tail_is_one_try(self) -> None:
        """A tail starting with `*` was tried against every suffix, each scanned to the end
        of the path: 2 s for `**/*.pem` -- the kind of pattern `permission.protect` takes --
        against 64,000 components. A suffix can match one only if the whole path does."""
        path = "/ws/" + "a/" * 64_000 + "x"
        started = time.monotonic()
        assert not match_path(path, "**/*.pem")
        assert match_path(path + ".pem", "**/*.pem")
        assert time.monotonic() - started < 0.5

    def test_a_long_path_is_matched_in_one_pass(self) -> None:
        """Every suffix was rebuilt as a Path, quadratic in the components: once a path
        past PATH_MAX was classified rather than refused, a long inline script read as a
        path held the event loop for minutes. 20,000 components take ~25 ms now; the old
        loop would take over a minute, so the bound below is slack, not a tuning."""
        path = "/ws/" + "a/" * 20_000 + "x"
        started = time.monotonic()
        assert not match_path(path, "**/.env")
        assert match_path(path, "**/a/x")
        assert time.monotonic() - started < 5.0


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


class TestFindings:
    """A shell-risk finding is a fact about this command that no rule or grant saw.

    Under `dev` a blanket `bash` grant covers finding-free commands only; under
    `auto` a finding asks unless `permission.accept_findings` names its kind; the deny
    tier (pinned access to a protected path) is refused whatever anyone says.
    """

    @staticmethod
    def request(*kinds: str, resource: str = "git push", policy: str = "ask") -> PermissionRequest:
        from ramp.permission.findings import Finding, FindingKind

        return PermissionRequest(
            action="bash",
            resource=resource,
            tool_name="terminal",
            findings=tuple(Finding(FindingKind(k), policy) for k in kinds),  # type: ignore[arg-type]
        )

    async def test_dev_with_a_blanket_bash_grant_still_asks_for_a_finding(self) -> None:
        handler = RecordingHandler(answer=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        manager.grant_for_session("bash")

        clean = await manager.check_request(self.request(resource="ls"))
        risky = await manager.check_request(self.request("publishes"))

        assert clean.allowed and clean.remembered
        assert risky.allowed and not risky.remembered
        assert [r.resource for r in handler.seen] == ["git push"]
        assert "publishes" in (handler.seen[0].prompt_detail or "")

    @pytest.mark.parametrize(
        "kinds",
        [("destructive",), ("publishes",), ("env_injection",), ("opaque_shell",), ("fetches_and_executes",), ("destructive", "publishes")],
    )
    async def test_auto_runs_every_ordinary_finding_unasked(self, kinds: tuple[str, ...]) -> None:
        """AUTO means never ask. It used to turn back into ASK for any finding, so
        `FOO=1 make`, `> out.txt` and `git push` all prompted after the switch."""
        handler = RecordingHandler(answer=False)
        manager = PermissionManager(PermissionConfig(mode="auto"), handler=handler)
        decision = await manager.check_request(self.request(*kinds))
        assert decision.allowed and not decision.prompted
        assert handler.seen == []

    @pytest.mark.parametrize("kinds", [("catastrophic",), ("destructive", "catastrophic"), ("protected_path",)])
    async def test_auto_still_asks_before_deleting_a_project(self, kinds: tuple[str, ...]) -> None:
        handler = RecordingHandler(answer=False)
        manager = PermissionManager(PermissionConfig(mode="auto"), handler=handler)
        decision = await manager.check_request(self.request(*kinds))
        assert not decision.allowed and decision.policy == "ask"
        assert handler.seen
        assert kinds[-1] in (handler.seen[0].prompt_detail or "")

    async def test_dev_still_asks_for_findings_a_rule_would_auto_allow(self) -> None:
        handler = RecordingHandler(answer=False)
        manager = PermissionManager(
            PermissionConfig(mode="dev", rules=[PermissionRuleConfig(action="bash", policy="auto")]),
            handler=handler,
        )
        decision = await manager.check_request(self.request("destructive"))
        assert not decision.allowed and handler.seen

    async def test_accept_findings_silences_only_the_listed_kinds(self) -> None:
        handler = RecordingHandler(answer=False)
        manager = PermissionManager(
            PermissionConfig(mode="auto", accept_findings=["catastrophic"]), handler=handler
        )
        assert (await manager.check_request(self.request("catastrophic"))).allowed
        assert not (await manager.check_request(self.request("catastrophic", "protected_path"))).allowed

    async def test_accept_all_silences_every_ask_tier_finding(self) -> None:
        manager = PermissionManager(
            PermissionConfig(mode="auto", accept_findings=["all"]), non_interactive=True
        )
        assert (await manager.check_request(self.request("destructive", "opaque_shell"))).allowed

    async def test_the_deny_tier_ignores_accept_findings_rules_and_grants(self) -> None:
        manager = PermissionManager(
            PermissionConfig(mode="auto", accept_findings=["all"]), non_interactive=True
        )
        manager.grant_for_session("bash")
        decision = await manager.check_request(self.request("protected_path", policy="deny", resource="cat .env"))
        assert not decision.allowed and decision.policy == "deny"
        assert "protected" in (decision.reason or "")

    async def test_always_this_remembers_the_findings_it_was_shown(self) -> None:
        handler = RecordingHandler(answer=True, remember=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        await manager.check_request(self.request("publishes"))
        same = await manager.check_request(self.request("publishes"))
        more = await manager.check_request(self.request("publishes", "destructive"))

        assert same.remembered
        assert not more.remembered and len(handler.seen) == 2

    async def test_a_grant_keyed_by_finding_kind_covers_that_kind(self) -> None:
        from ramp.permission.findings import Finding, FindingKind

        manager = PermissionManager(PermissionConfig(mode="dev"), non_interactive=True)
        manager.grant_for_session("bash", findings=(Finding(FindingKind.PUBLISHES),))
        assert (await manager.check_request(self.request("publishes", resource="gh pr create"))).allowed
        assert not (await manager.check_request(self.request("destructive", resource="rm -rf x"))).allowed

    async def test_a_remembered_denial_covers_every_finding(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="dev"), non_interactive=True)
        manager.scope.remember("bash", "git push", False)
        decision = await manager.check_request(self.request("publishes", "destructive"))
        assert not decision.allowed and decision.remembered

    async def test_a_rule_bash_auto_does_not_silence_findings(self) -> None:
        handler = RecordingHandler(answer=False)
        config = PermissionConfig(
            mode="dev", rules=[PermissionRuleConfig(action="bash", policy="auto")]
        )
        manager = PermissionManager(config, handler=handler)
        assert (await manager.check_request(self.request(resource="ls"))).allowed
        assert not (await manager.check_request(self.request("publishes"))).allowed
        assert handler.seen

    async def test_non_interactive_refusal_names_the_kind_and_the_knob(self) -> None:
        manager = PermissionManager(PermissionConfig(mode="dev"), non_interactive=True)
        decision = await manager.check_request(self.request("fetches_and_executes"))
        assert "fetches_and_executes" in (decision.reason or "")
        assert "accept_findings" in (decision.reason or "")

    async def test_serialised_asks_share_one_answer_with_findings(self) -> None:
        """Invariant 17, with findings in the key."""
        import asyncio

        handler = RecordingHandler(answer=True, remember=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        results = await asyncio.gather(
            manager.check_request(self.request("publishes")),
            manager.check_request(self.request("publishes")),
        )
        assert all(r.allowed for r in results)
        assert len(handler.seen) == 1

    def test_unknown_accept_findings_value_is_rejected(self) -> None:
        import pytest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            PermissionConfig(accept_findings=["destroy_everything"])

    def test_the_config_kinds_match_the_enum(self) -> None:
        from ramp.config.schema import FINDING_KINDS
        from ramp.permission.findings import FindingKind

        assert tuple(k.value for k in FindingKind) == FINDING_KINDS

