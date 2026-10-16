"""Tool registry, schema generation and service-gate tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from ramp.config.schema import PermissionConfig, PermissionRuleConfig, ToolConfig
from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.concurrency import FileStateCache
from ramp.permission.manager import PermissionManager, RecordingHandler
from ramp.tool.base import ServiceGate, ToolBase, ToolContext, ToolResult
from ramp.tool.registry import ToolRegistry
from ramp.tool.schema import model_to_json_schema


class EchoInput(BaseModel):
    text: str = Field(description="Text to echo")
    times: int = Field(default=1, ge=1, le=5, description="Repetitions")


class EchoTool(ToolBase[EchoInput]):
    name = "echo"
    description = "Echo text back"
    input_model = EchoInput

    async def run(self, args: EchoInput, context: ToolContext) -> ToolResult:
        return ToolResult(content=" ".join([args.text] * args.times))


class DangerousInput(BaseModel):
    path: str


class DangerousTool(ToolBase[DangerousInput]):
    name = "dangerous"
    description = "Requires permission"
    permission_action = "bash"
    input_model = DangerousInput

    def resource_for(self, args: DangerousInput) -> str | None:
        return args.path

    async def run(self, args: DangerousInput, context: ToolContext) -> ToolResult:
        return ToolResult(content=f"ran on {args.path}")


class ExplodingInput(BaseModel):
    pass


class ExplodingTool(ToolBase[ExplodingInput]):
    name = "exploding"
    description = "Raises an unstructured exception"
    input_model = ExplodingInput

    async def run(self, args: ExplodingInput, context: ToolContext) -> ToolResult:
        raise RuntimeError("something went wrong internally")


def make_context(
    workspace: Path, manager: PermissionManager | None = None, **kwargs: object
) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=manager or PermissionManager(PermissionConfig(mode="auto")),
        file_state=FileStateCache(),
        **kwargs,  # type: ignore[arg-type]
    )


class TestSchemaGeneration:
    def test_strips_pydantic_title_noise(self) -> None:
        schema = model_to_json_schema(EchoInput)
        assert "title" not in schema
        assert all("title" not in prop for prop in schema["properties"].values())

    def test_keeps_descriptions_and_constraints(self) -> None:
        schema = model_to_json_schema(EchoInput)
        assert schema["properties"]["text"]["description"] == "Text to echo"
        assert schema["properties"]["times"]["minimum"] == 1
        assert schema["required"] == ["text"]

    def test_optional_collapses_instead_of_anyof_null(self) -> None:
        """anyOf [T, null] invites the model to send an explicit null."""

        class Optional(BaseModel):
            name: str | None = Field(default=None, description="Optional name")

        schema = model_to_json_schema(Optional)
        prop = schema["properties"]["name"]
        assert "anyOf" not in prop
        assert prop["type"] == "string"

    def test_nested_model_is_inlined_not_reffed(self) -> None:
        """$ref/$defs confuse some local servers' guided-decoding backends."""

        class Inner(BaseModel):
            value: int

        class Outer(BaseModel):
            inner: Inner

        schema = model_to_json_schema(Outer)
        assert "$defs" not in schema
        assert json.dumps(schema).count("$ref") == 0
        assert schema["properties"]["inner"]["properties"]["value"]["type"] == "integer"

    def test_empty_model_still_produces_an_object(self) -> None:
        schema = model_to_json_schema(ExplodingInput)
        assert schema["type"] == "object"
        assert schema["properties"] == {}


class TestRegistration:
    def test_register_and_lookup(self) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())
        assert "echo" in registry
        assert len(registry) == 1
        assert registry.get("echo") is not None

    def test_missing_declaration_fails_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="must declare"):

            class Broken(ToolBase[EchoInput]):  # type: ignore[misc]
                description = "no name"
                input_model = EchoInput

                async def run(self, args: EchoInput, context: ToolContext) -> ToolResult:
                    return ToolResult(content="")


class TestASTDiscovery:
    def test_discovers_and_imports_builtin_tools(self, tmp_path: Path) -> None:
        registry = ToolRegistry(cache_path=tmp_path / "disc.json")
        imported = registry.discover()
        assert imported, "should find the builtin tool modules"

    def test_cache_is_consulted_before_parsing(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The bug in the previous implementation: it parsed first, then checked."""
        import ramp.tool.registry as registry_module

        cache = tmp_path / "disc.json"
        ToolRegistry(cache_path=cache).discover()
        assert cache.is_file()

        parsed: list[Path] = []
        original = registry_module._contains_register_call

        def spy(path: Path) -> bool:
            parsed.append(path)
            return original(path)

        monkeypatch.setattr(registry_module, "_contains_register_call", spy)

        ToolRegistry(cache_path=cache).discover()
        assert parsed == [], "a cache hit must parse zero files"

    def test_changed_file_invalidates_the_cache(self, tmp_path: Path) -> None:
        cache = tmp_path / "disc.json"
        registry = ToolRegistry(cache_path=cache)
        registry.discover()

        payload = json.loads(cache.read_text())
        first = next(iter(payload["fingerprints"]))
        payload["fingerprints"][first] = [1, 1]
        cache.write_text(json.dumps(payload))

        # Should re-scan rather than trusting the stale fingerprint.
        assert ToolRegistry(cache_path=cache).discover()

    def test_corrupt_cache_is_survivable(self, tmp_path: Path) -> None:
        cache = tmp_path / "disc.json"
        cache.write_text("{not json")
        assert ToolRegistry(cache_path=cache).discover()

    def test_detects_both_bare_and_attribute_register_calls(self, tmp_path: Path) -> None:
        from ramp.tool.registry import _contains_register_call

        bare = tmp_path / "a.py"
        bare.write_text("register(Thing())\n")
        attribute = tmp_path / "b.py"
        attribute.write_text("registry.register(Thing())\n")
        neither = tmp_path / "c.py"
        neither.write_text("# mentions register in a comment only\nx = 1\n")

        assert _contains_register_call(bare)
        assert _contains_register_call(attribute)
        assert not _contains_register_call(neither), "comments must not count"

    def test_unparseable_module_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        from ramp.tool.registry import _contains_register_call

        broken = tmp_path / "broken.py"
        broken.write_text("def f(:\n")
        assert _contains_register_call(broken) is False


class TestExecution:
    async def test_runs_and_returns_content(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())

        result = await registry.execute("echo", {"text": "hi", "times": 2}, make_context(workspace))
        assert result.content == "hi hi"
        assert not result.is_error

    async def test_unknown_tool_lists_the_available_ones(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())

        result = await registry.execute("nope", {}, make_context(workspace))
        assert result.is_error
        assert "no tool named" in result.content
        assert "echo" in result.content, "tell the model what it can actually call"

    async def test_invalid_arguments_become_a_model_facing_error(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())

        result = await registry.execute("echo", {"times": 99}, make_context(workspace))
        assert result.is_error
        assert "invalid arguments" in result.content
        assert "text" in result.content, "name the offending field"

    async def test_unstructured_exception_is_caught_not_propagated(self, workspace: Path) -> None:
        """A tool bug must become a message the model can react to, not kill the turn."""
        registry = ToolRegistry()
        registry.register(ExplodingTool())

        result = await registry.execute("exploding", {}, make_context(workspace))
        assert result.is_error
        assert "RuntimeError" in result.content

    async def test_output_is_bounded_and_says_so(self, workspace: Path) -> None:
        class BigInput(BaseModel):
            pass

        class BigTool(ToolBase[BigInput]):
            name = "big"
            description = "Returns a lot"
            input_model = BigInput

            async def run(self, args: BigInput, context: ToolContext) -> ToolResult:
                return ToolResult(content="x" * 10_000)

        registry = ToolRegistry()
        registry.register(BigTool())
        context = make_context(workspace, max_result_chars=100)

        result = await registry.execute("big", {}, context)
        assert len(result.content) < 500
        assert "truncated" in result.content, "silent truncation misleads the model"
        assert result.metadata["truncated_chars"] == 9900


class TestPermissionIntegration:
    async def test_auto_policy_runs_without_prompting(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(DangerousTool())
        manager = PermissionManager(PermissionConfig(mode="auto"))

        result = await registry.execute(
            "dangerous", {"path": "/tmp/x"}, make_context(workspace, manager)
        )
        assert not result.is_error

    async def test_ask_policy_reaches_the_handler(self, workspace: Path) -> None:
        """The default dev preset asks for bash; it must actually prompt, not auto-deny."""
        registry = ToolRegistry()
        registry.register(DangerousTool())
        handler = RecordingHandler(answer=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)

        result = await registry.execute(
            "dangerous", {"path": "/tmp/x"}, make_context(workspace, manager)
        )

        assert not result.is_error
        assert len(handler.seen) == 1
        assert handler.seen[0].action == "bash"
        assert handler.seen[0].resource == "/tmp/x"

    async def test_declined_permission_becomes_a_tool_error(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(DangerousTool())
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=RecordingHandler(False))

        result = await registry.execute(
            "dangerous", {"path": "/tmp/x"}, make_context(workspace, manager)
        )
        assert result.is_error
        assert "declined" in result.content

    async def test_missing_handler_is_loud_and_denies(self, workspace: Path) -> None:
        """The exact wiring bug that made the previous attempt's bash tool unreachable."""
        registry = ToolRegistry()
        registry.register(DangerousTool())
        manager = PermissionManager(PermissionConfig(mode="dev"))
        assert not manager.has_handler

        result = await registry.execute(
            "dangerous", {"path": "/tmp/x"}, make_context(workspace, manager)
        )
        assert result.is_error
        assert "no prompt is available" in result.content

    async def test_denied_tools_are_hidden_from_the_schema(self, workspace: Path) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())
        registry.register(DangerousTool())
        manager = PermissionManager(
            PermissionConfig(
                mode="dev", rules=[PermissionRuleConfig(action="bash", policy="deny")]
            )
        )

        names = [t.name for t in registry.available(make_context(workspace, manager))]
        assert "echo" in names
        assert "dangerous" not in names, "never offer a tool that will always be refused"


class TestDisabledTools:
    def test_disabled_tools_are_hidden(self) -> None:
        registry = ToolRegistry(ToolConfig(disabled=["echo"]))
        registry.register(EchoTool())
        assert registry.available() == []


class TestServiceGate:
    def test_result_is_cached_within_the_ttl(self) -> None:
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return True

        gate = ServiceGate(ttl=30.0)
        gate.check("t", probe, now=0.0)
        gate.check("t", probe, now=10.0)
        assert calls == 1

        gate.check("t", probe, now=40.0)
        assert calls == 2

    def test_transient_failure_is_suppressed_within_the_grace_window(self) -> None:
        """A blip must not strip a tool the model was just told about."""
        gate = ServiceGate(ttl=0.0, grace=60.0)
        assert gate.check("t", lambda: True, now=0.0)

        assert gate.check("t", lambda: False, now=10.0), "recent success -> treat as a blip"

    def test_sustained_failure_eventually_removes_the_tool(self) -> None:
        gate = ServiceGate(ttl=0.0, grace=60.0)
        gate.check("t", lambda: True, now=0.0)
        assert not gate.check("t", lambda: False, now=100.0)

    def test_probe_that_raises_is_treated_as_unavailable(self) -> None:
        def broken() -> bool:
            raise OSError("no socket")

        gate = ServiceGate()
        assert gate.check("t", broken, now=0.0) is False

    def test_gated_tool_hidden_until_available(self) -> None:
        available = False

        class GatedInput(BaseModel):
            pass

        class GatedTool(ToolBase[GatedInput]):
            name = "gated"
            description = "Needs a service"
            input_model = GatedInput
            check_fn = staticmethod(lambda: available)

            async def run(self, args: GatedInput, context: ToolContext) -> ToolResult:
                return ToolResult(content="ok")

        registry = ToolRegistry(ToolConfig(check_ttl_seconds=0.0, check_grace_seconds=0.0))
        registry.register(GatedTool())

        assert registry.available() == []
        available = True
        registry.invalidate_gates()
        assert [t.name for t in registry.available()] == ["gated"]

    def test_browser_vanishes_when_chromium_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """check_fn was wired to the registry and no builtin set it. Offering browser
        on a box without Chromium is the delete-permission-with-no-tool shape."""
        monkeypatch.setattr("ramp.browser.probe.browser_available", lambda: False)
        registry = ToolRegistry(ToolConfig(check_ttl_seconds=0.0, check_grace_seconds=0.0))
        registry.discover()
        assert "browser" not in {t.name for t in registry.available()}
        assert "read_file" in {t.name for t in registry.available()}

    def test_browser_is_offered_when_chromium_is_there(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("ramp.browser.probe.browser_available", lambda: True)
        registry = ToolRegistry(ToolConfig(check_ttl_seconds=0.0, check_grace_seconds=0.0))
        registry.discover()
        assert "browser" in {t.name for t in registry.available()}


class TestToolResult:
    def test_error_result_carries_the_kind(self) -> None:
        result = ToolResult.error(ToolError(ToolErrorKind.NOT_FOUND, "missing"))
        assert result.is_error
        assert result.content == "[not_found] missing"

    def test_truncation_is_a_no_op_below_the_limit(self) -> None:
        result = ToolResult(content="short")
        assert result.truncated(100) is result
