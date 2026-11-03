"""Tool registry with AST-based self-discovery (ARCH.md §2).

Tools self-register at import time, so adding a tool means adding a file -- there is
no central manifest to forget to update. Discovery finds which files register anything
by parsing them, and memoises that on disk keyed by ``(mtime_ns, size)``.

The cache is consulted **before** any file is parsed. The previous implementation of
this project parsed every file unconditionally and compared the cache afterwards,
which meant the disk cache saved nothing at all -- the exact cost it existed to avoid
was paid on every startup.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib
import json
import time
from pathlib import Path
from typing import Any

from ramp import telemetry
from ramp.config.schema import ToolConfig
from ramp.error.classifier import classify_tool_exception
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ServiceGate, ToolBase, ToolContext, ToolResult
from ramp.tool.hooks import HookEvent
from ramp.tool.packs import resolve
from ramp.util.log import get_logger

log = get_logger(__name__)

CACHE_VERSION = 2
# Matched against ast.Call nodes: a module-level `register(...)` or `x.register(...)`.
REGISTER_FUNCTION = "register"
#: Builtins that honour ``web.enabled`` / ``web.consent``. ``check_fn`` cannot see
#: config (it is zero-arg), so ``available(context)`` hides them when the config
#: says the network search is off. ``context is None`` fails open: a schema preview
#: must not drop tools because nobody handed it a config.
_WEB_TOOL_NAMES = frozenset({"web_search", "web_fetch"})


def _hidden_by_web_config(tool: ToolBase[Any], context: ToolContext | None) -> bool:
    """Whether ``web.enabled`` / ``web.consent: deny`` have turned this builtin off."""
    if context is None or tool.name not in _WEB_TOOL_NAMES:
        return False
    web = context.web
    if web is None:
        config = context.config
        web = getattr(config, "web", None) if config is not None else None
    if web is None:
        return False
    if not getattr(web, "enabled", True):
        return True
    return getattr(web, "consent", None) == "deny"


class ToolRegistry:
    """Holds tools, filters them per context, and executes them."""

    def __init__(self, config: ToolConfig | None = None, cache_path: Path | None = None) -> None:
        self._tools: dict[str, ToolBase[Any]] = {}
        self._cache_path = cache_path
        self._config = ToolConfig()
        self._gate = ServiceGate()
        self._selection = resolve([], [])
        self.config = config or ToolConfig()

    @property
    def config(self) -> ToolConfig:
        return self._config

    @config.setter
    def config(self, value: ToolConfig) -> None:
        """Reassigning config must recompute what it derives.

        The composition root builds the process-wide registry first and applies the
        loaded config afterwards. When this was a plain attribute, the derived pack
        selection kept its construction-time value, so `--tools` was silently inert --
        the config said one thing and the registry did another.
        """
        self._config = value
        self._gate = ServiceGate(
            ttl=value.check_ttl_seconds, grace=value.check_grace_seconds
        )
        self._selection = resolve(value.packs, value.disabled)

    # --- registration --------------------------------------------------------------

    def register(self, tool: ToolBase[Any]) -> ToolBase[Any]:
        if tool.name in self._tools:
            log.debug("replacing already-registered tool %r", tool.name)
        self._tools[tool.name] = tool
        return tool

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> ToolBase[Any] | None:
        return self._tools.get(name)

    @property
    def all_tools(self) -> list[ToolBase[Any]]:
        return sorted(self._tools.values(), key=lambda t: t.name)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    # --- discovery -----------------------------------------------------------------

    def discover(self, package: str = "ramp.tool.builtin") -> list[str]:
        """Import every module in ``package`` that registers a tool.

        Returns the module names imported. Only files whose AST contains a
        ``register(...)`` call are imported, which keeps unrelated helper modules out
        of the import graph and avoids circular imports.

        Self-registration at import time necessarily targets the process-wide default
        registry, and ``sys.modules`` means each module executes only once per process
        -- so a second registry cannot obtain tools by re-importing. Discovery
        therefore populates the default registry and then copies from it. That keeps a
        standalone ``ToolRegistry()`` usable (tests, subagents with their own tool
        subsets) without making import-time registration depend on call order.
        """
        module = importlib.import_module(package)
        paths = [Path(p) for p in getattr(module, "__path__", [])]
        if not paths:
            return []

        directory = paths[0]
        files = sorted(p for p in directory.glob("*.py") if p.name != "__init__.py")

        registering = self._registering_modules(files)
        imported: list[str] = []
        for name in registering:
            full = f"{package}.{name}"
            try:
                importlib.import_module(full)
                imported.append(full)
            except Exception as exc:
                log.error("could not import tool module %s: %s", full, exc)

        default = default_registry()
        if default is not self:
            for tool in default.all_tools:
                self._tools.setdefault(tool.name, tool)

        return imported

    def _registering_modules(self, files: list[Path]) -> list[str]:
        """Module stems that contain a register() call, using the disk cache."""
        fingerprints = {str(p): _fingerprint(p) for p in files}

        cached = self._load_cache()
        if cached is not None and cached.get("fingerprints") == fingerprints:
            # Cache hit: no file is parsed at all. This is the whole point.
            log.debug("tool discovery cache hit (%d files)", len(files))
            return list(cached.get("modules", []))

        started = time.monotonic()
        modules = [p.stem for p in files if _contains_register_call(p)]
        elapsed = (time.monotonic() - started) * 1000
        log.debug("tool discovery parsed %d files in %.1fms", len(files), elapsed)

        self._store_cache({"fingerprints": fingerprints, "modules": modules})
        return modules

    def _load_cache(self) -> dict[str, Any] | None:
        if self._cache_path is None or not self._cache_path.is_file():
            return None
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
            return None
        return payload

    def _store_cache(self, payload: dict[str, Any]) -> None:
        if self._cache_path is None:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(
                json.dumps({"version": CACHE_VERSION, **payload}), encoding="utf-8"
            )
        except OSError as exc:
            log.warning("could not write tool discovery cache: %s", exc)

    # --- availability --------------------------------------------------------------

    def available(self, context: ToolContext | None = None) -> list[ToolBase[Any]]:
        """Tools visible to the model right now.

        Filters on the disabled list and on service gates. ``context`` is accepted so
        availability can be session-scoped (ARCH.md pattern #49): plan mode, missing
        handlers, hard-denied permission actions, and config that has turned the web
        builtins off. Mid-session pack switching is still unused.
        """
        visible: list[ToolBase[Any]] = []
        for tool in self.all_tools:
            if not self._selection.allows(tool.toolset, tool.name, tool.mutates):
                continue
            probe = type(tool).service_probe()
            if probe is not None and not self._gate.check(tool.name, probe):
                continue
            if (
                context is not None
                and context.read_only
                and tool.mutates
                and not tool.gates_itself_in_plan_mode
            ):
                continue
            # The inverse gate: a plan-only tool needs plan mode AND someone wired to
            # answer. `context is None` (schema preview with no session) hides it too.
            if tool.plan_only and (
                context is None or not context.read_only or context.plan_handler is None
            ):
                continue
            # A tool that needs a wired handler (ask_user) vanishes when nobody is
            # there to answer -- unattended runs, cron, subagents.
            if tool.requires_handler is not None and (
                context is None or getattr(context, tool.requires_handler, None) is None
            ):
                continue
            if context is not None and self._is_hard_denied(tool, context):
                continue
            if context is not None and not tool.offered(context):
                continue
            if _hidden_by_web_config(tool, context):
                continue
            visible.append(tool)
        return visible

    def _is_hard_denied(self, tool: ToolBase[Any], context: ToolContext) -> bool:
        action = tool.permission_action
        if action is None:
            return False
        return context.permission.policy_for(action) == "deny"

    def schemas(self, context: ToolContext | None = None) -> list[dict[str, Any]]:
        return [tool.json_schema(context) for tool in self.available(context)]

    def invalidate_gates(self, name: str | None = None) -> None:
        self._gate.invalidate(name)

    # --- execution -----------------------------------------------------------------

    async def execute(
        self, name: str, raw_args: dict[str, Any], context: ToolContext
    ) -> ToolResult:
        """`_execute`, measured: one `tool.call` span per call, whatever the outcome."""
        async with telemetry.span("tool.call", session=context.session_id, tool=name) as span:
            result = await self._execute(name, raw_args, context)
            span.set(
                ok=not result.is_error,
                error_kind=result.metadata.get("error_kind") if result.is_error else None,
                permission=(result.metadata.get("permission") or {}).get("policy")
                if isinstance(result.metadata.get("permission"), dict)
                else None,
            )
            if result.is_error:
                span.fail(result.metadata.get("error_kind") or "tool_error")
            await self._audit_self_refusal(name, result, context)
            return result

    async def _audit_self_refusal(
        self, name: str, result: ToolResult, context: ToolContext
    ) -> None:
        """Record a refusal the tool raised without asking the manager.

        The plan gate, the plan-only gate, protected paths, the read-only shell and the
        workspace boundary all refuse by raising, so none of them reached the audit and
        `waive audit --denied` showed nothing while plan mode was being refused into
        uselessness. A decision that went through `check_request` carries `permission`
        metadata and was already recorded; this is everything else.
        """
        if not result.is_error or "permission" in result.metadata:
            return
        if result.metadata.get("error_kind") != ToolErrorKind.PERMISSION_DENIED.value:
            return
        tool = self._tools.get(name)
        action = (tool.permission_action if tool is not None else None) or "tool"
        with contextlib.suppress(Exception):
            await context.permission.note_refusal(
                context.session_id,
                tool_name=name,
                action=action,
                detail=result.content[:500],
            )

    async def _execute(
        self, name: str, raw_args: dict[str, Any], context: ToolContext
    ) -> ToolResult:
        """Validate, permission-check and run a tool, always returning a ToolResult.

        Errors become results rather than exceptions: the loop feeds them back to the
        model as tool output so it can correct course, which is the whole point of
        structured tool errors.
        """
        tool = self._tools.get(name)
        if (
            tool is not None
            and context.read_only
            and tool.mutates
            and not tool.gates_itself_in_plan_mode
        ):
            return ToolResult.error(
                ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    f"{name} changes state and plan mode is active. Investigate and "
                    "propose a plan; the user will approve it before anything changes.",
                )
            )
        if (
            tool is not None
            and tool.plan_only
            and (not context.read_only or context.plan_handler is None)
        ):
            return ToolResult.error(
                ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    f"{name} is only available while planning"
                    + (
                        " -- the plan was already approved; carry it out."
                        if context.plan_handler is not None
                        else "."
                    ),
                )
            )

        if (
            tool is not None
            and tool.requires_handler is not None
            and getattr(context, tool.requires_handler, None) is None
        ):
            return ToolResult.error(
                ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    tool.handler_missing or f"{name} is unavailable here.",
                )
            )

        if tool is None:
            return ToolResult.error(
                ToolError(
                    ToolErrorKind.NOT_FOUND,
                    f"no tool named {name!r}. Available: "
                    + ", ".join(t.name for t in self.available(context)),
                )
            )

        try:
            args = tool.parse_args(raw_args)
        except ToolError as exc:
            return ToolResult.error(exc)

        # Hooks first: a `pre_tool` hook may rewrite the call or decide its permission
        # question, and what the permission check judges must be the call that runs.
        hooks = context.hooks
        hook_decision: str | None = None
        if hooks is not None:
            outcome = await hooks.run(
                HookEvent.PRE_TOOL, name, raw_args, session_id=context.session_id
            )
            if outcome.blocked:
                await context.permission.note_block(context.session_id, name, outcome.reason)
                result = ToolResult.error(
                    ToolError(ToolErrorKind.PERMISSION_DENIED, outcome.reason)
                )
                result.metadata["hook_blocked"] = "pre_tool"
                return result
            hook_decision = outcome.decision
            if outcome.updated_input is not None:
                raw_args = outcome.updated_input
                try:
                    args = tool.parse_args(raw_args)
                except ToolError as exc:
                    return ToolResult.error(exc)

        permission_meta: dict[str, Any] | None = None
        try:
            request = tool.permission_request_for(args, context)
        except ToolError as exc:
            return ToolResult.error(exc)
        if request is not None:
            if hook_decision is not None:
                decision = await context.permission.decided_by_hook(
                    request, hook_decision, session_id=context.session_id
                )
            else:
                decision = await context.permission.check_request(
                    request, session_id=context.session_id
                )
            permission_meta = {
                "action": request.action,
                "resource": request.resource,
                "policy": decision.policy,
                "allowed": decision.allowed,
                "remembered": decision.remembered,
                "findings": list(request.kinds),
                "reason": decision.reason_code,
                "prompted": decision.prompted,
            }
            if not decision.allowed:
                result = ToolResult.error(
                    ToolError(
                        ToolErrorKind.PERMISSION_DENIED,
                        decision.reason
                        or f"the user denied permission to {tool.permission_action}",
                    )
                )
                result.metadata["permission"] = permission_meta
                return result

        try:
            result = await tool.run(args, context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ToolResult.error(classify_tool_exception(exc))
        if permission_meta is not None:
            # What the loop publishes and the audit records: which findings were
            # asked about, and whether a standing grant answered.
            result.metadata["permission"] = permission_meta

        if hooks is not None and not result.is_error:
            outcome = await hooks.run(
                HookEvent.POST_TOOL, name, raw_args, result.content, session_id=context.session_id
            )
            if outcome.output:
                result = ToolResult(
                    content=f"{result.content}\n\n{outcome.output}",
                    display=result.display,
                    paths=list(result.paths),
                    metadata={**result.metadata, "hook_fired": "post_tool"},
                    is_error=result.is_error,
                )

        return _bound(result, context)


def _bound(result: ToolResult, context: ToolContext) -> ToolResult:
    """Keep a result within budget, spilling to disk rather than losing it.

    Truncation discards the part the model may actually need and gives it no way to
    ask for the rest; spilling keeps everything and hands back a path.
    """
    limit = context.max_result_chars
    if limit <= 0 or len(result.content) <= limit:
        return result

    store = context.output_store
    # A read OF a spill file must not spill again: session da74b6d1 read its own
    # spill, got a second (larger) spill pointer, and died chasing the regress.
    # Truncation with the offset hint is the honest bound for a file that already
    # exists on disk at a path the model knows.
    reads_spill = store is not None and any(
        _within_store(store, p) for p in result.paths
    )
    if store is not None and not reads_spill and store.should_spill(result.content, limit):
        return ToolResult(
            content=store.spill(result.content, tool="tool", limit=limit),
            display=result.display,
            paths=list(result.paths),
            metadata={**result.metadata, "spilled": True},
            is_error=result.is_error,
        )
    return result.truncated(limit)


def _within_store(store: Any, path: str) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(store.directory).resolve())
    except (OSError, ValueError):
        return False


def _fingerprint(path: Path) -> list[int]:
    try:
        stat = path.stat()
    except OSError:
        return [0, 0]
    return [stat.st_mtime_ns, stat.st_size]


def _contains_register_call(path: Path) -> bool:
    """Whether ``path`` contains a call to something named ``register``.

    Matches both ``register(x)`` and ``registry.register(x)``. Matching on the
    function name rather than a raw substring avoids treating a mention in a docstring
    or comment as a registration.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        log.warning("skipping unparseable tool module %s: %s", path, exc)
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == REGISTER_FUNCTION:
            return True
        if isinstance(func, ast.Attribute) and func.attr == REGISTER_FUNCTION:
            return True
    return False


_REGISTRY: ToolRegistry | None = None


def default_registry() -> ToolRegistry:
    """The process-wide registry builtin tools register into at import time.

    Import-time self-registration needs a fixed target, so this one global is
    unavoidable. Per-session state lives in ToolContext instead, so the registry
    itself stays shareable across sessions.
    """
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = ToolRegistry()
    return _REGISTRY


def set_default_registry(registry: ToolRegistry) -> None:
    """Replace the process-wide registry (composition root and tests)."""
    global _REGISTRY
    _REGISTRY = registry


def register(tool: ToolBase[Any]) -> ToolBase[Any]:
    """Register a tool with the default registry. Called at module import time."""
    return default_registry().register(tool)
