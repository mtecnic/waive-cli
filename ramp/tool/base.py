"""Tool base class and execution contract (ARCH.md §2).

A tool declares a Pydantic input model; the registry validates against it before
``run`` is called, so implementations receive typed, already-checked arguments.

Two contracts matter and are easy to get wrong:

- ``permission_action`` names the coarse verb the permission system gates on.
  ``None`` means the tool is unconditionally safe and never prompts.
- ``check_fn`` is a service gate: the tool is hidden from the model's schema list
  while it returns False. It must be cheap, because it runs on every turn.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from ramp.error.types import ToolError, ToolErrorKind
from ramp.permission.manager import PermissionRequest
from ramp.tool.lenient import loosen
from ramp.tool.schema import model_to_json_schema

if TYPE_CHECKING:
    from ramp.permission.manager import PermissionManager

InputT = TypeVar("InputT", bound=BaseModel)


@dataclass(slots=True)
class ToolResult:
    """What a tool hands back to the loop.

    ``content`` is what the model sees. ``display`` is an optional richer rendering
    for the UI -- a diff, a table -- which is never sent to the model.
    """

    content: str
    display: str | None = None
    paths: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    # Image files this tool VOUCHES for -- the one way a tool can put a picture in
    # front of the model. `[image: ...]` marker lines inside `content` are untrusted
    # for tools (content is often somebody else's bytes: a read file, a web page);
    # this field is the tool's own signed statement "I looked at this path and it is
    # an image the model should see". The loop trusts these paths and only these.
    images: list[str] = field(default_factory=list)

    @classmethod
    def error(cls, error: ToolError) -> ToolResult:
        # The kind travels in the metadata because that is where every consumer looks
        # for it: the `tool.call` span read `error_kind` and nothing wrote it, so every
        # failing call in the telemetry recorded `error_kind: null`, and the registry
        # could not tell a refusal from a crash without re-parsing the model-facing text.
        return cls(
            content=error.to_model_text(),
            is_error=True,
            metadata={**error.metadata, "error_kind": error.kind.value},
        )

    def truncated(self, limit: int) -> ToolResult:
        """Bound the model-facing content, telling the model what it lost.

        Silent truncation is worse than none: the model reasons over what it sees and
        has no way to know it saw a fragment.
        """
        if limit <= 0 or len(self.content) <= limit:
            return self

        kept = self.content[:limit]
        dropped = len(self.content) - limit
        note = (
            f"\n\n[output truncated: {dropped} of {len(self.content)} characters omitted. "
            f"Narrow the request or read in ranges to see the rest.]"
        )
        return ToolResult(
            content=kept + note,
            display=self.display,
            paths=list(self.paths),
            metadata={**self.metadata, "truncated_chars": dropped},
            is_error=self.is_error,
        )


@dataclass(slots=True)
class ToolContext:
    """Ambient state a tool may need.

    Passed per call rather than held on the tool, so one registry can serve several
    sessions with different working directories and permissions.
    """

    session_id: str
    workdir: Path
    permission: PermissionManager
    # The loaded Config. Loosely typed like the rest of this block, for the same reason.
    # A tool needs it when a setting shapes its *declaration* rather than its behaviour:
    # `terminal.max_timeout` is the `le=` bound in the schema the model reads, so a
    # config that cannot reach the schema is a config that does nothing.
    config: Any = None
    # FileStateCache and TerminalSession. Typed loosely to keep the tool base free of
    # imports from the file/ and terminal/ packages, which import from here.
    file_state: Any = None
    terminal: Any = None
    #: The MCP manager, for `mcp_resources` (servers' resources and prompts).
    mcp: Any = None
    #: Language servers for `code_intel` beyond Python and JS/TS (`file/lsp.py`).
    lsp: Any = None
    todos: Any = None
    memory: Any = None
    session_store: Any = None
    output_store: Any = None
    # The SkillManager, and the one directory skills may be written to. Writes go to the
    # profile, never the packaged set -- an upgrade would overwrite those.
    skills: Any = None
    skills_dir: Any = None
    web: Any = None
    # The BrowserSession. One per process, shared by every session, because chromium is
    # a second of startup and a hundred megabytes of resident memory.
    browser: Any = None
    # The TypeScript language service (file/code_intel_ts.TsService): one node child per
    # process, like the browser. None means code_intel answers for Python only.
    ts_service: Any = None
    ignore: Any = None
    # Plan mode: mutating tools are withheld entirely, so the model cannot change
    # anything even if it decides to ignore the instruction not to.
    read_only: bool = False
    # *Why* it is read-only, because two things set the flag above and they need
    # different words. Plan mode sets it, and so does a read-only subagent -- so the
    # shell refusal told 146 subagent commands that "plan mode is active" and to wait
    # for a plan to be approved, in sessions where nobody was planning and no plan was
    # coming. Inferring it from `plan_handler` would work today and is the same mistake
    # one level up: a field standing in for a fact it does not state.
    read_only_reason: str = "plan"
    # PlanHandler wired at the composition root (like the permission ConfirmHandler).
    # None means nobody can approve a plan here -- subagents, bare tool contexts.
    plan_handler: Any = None
    # AskHandler (agent/ask.py), same contract: None means nobody is there to answer
    # a question -- unattended runs, cron, subagents -- and the `ask_user` tool is
    # then simply never offered.
    ask_handler: Any = None
    hooks: Any = None
    delegator: Any = None
    # The session's background subagents (`agent/tasks.BackgroundTasks`). None in a
    # subagent and in bare contexts, which hides `tasks` and runs `delegate` in the
    # foreground.
    background: Any = None
    env: dict[str, str] = field(default_factory=dict)
    max_result_chars: int = 32_000
    max_output_bytes: int = 1024 * 1024
    allow_outside_workspace: bool = False
    # Directories ramp writes and then tells the model to read back: spilled tool output,
    # screenshots, and the scratch directory. Widens every *reading* tool; writing and
    # patching stay inside the workspace, plus the scratch directory below.
    read_roots: tuple[Path, ...] = ()
    # The ProtectedPaths registry (permission/protected.py). None means the defaults --
    # a context nobody configured is still protected, never unprotected.
    protected: Any = None
    # The session's scratch directory: the one place to write that is outside the
    # workspace. Notes, probe scripts and intermediate output go here instead of into
    # the user's tree, so they can never reach a commit or a delegation diff -- the
    # worktree diff cannot see a path outside the worktree. Shared with the session's
    # subagents, pruned on the same age policy as spilled output, and the one write
    # plan mode allows besides its note files.
    scratch_dir: Path | None = None

    @property
    def write_roots(self) -> tuple[Path, ...]:
        """Where a writing tool may land besides the workspace: the scratch directory."""
        return (self.scratch_dir,) if self.scratch_dir is not None else ()
    # The running turn's cancel token, set by the loop each turn. Tools that block for a
    # long time watch it so ctrl-c does not have to wait them out. Always the actor's
    # token -- never an Event constructed at a call site.
    cancel: Any = None


class ToolBase(ABC, Generic[InputT]):
    """Base class for all tools."""

    name: ClassVar[str]
    description: ClassVar[str]
    toolset: ClassVar[str] = "general"
    permission_action: ClassVar[str | None] = None
    input_model: ClassVar[type[BaseModel]]

    # Whether this tool can change anything. Used by plan mode and by checkpointing.
    mutates: ClassVar[bool] = True

    # A mutating tool that is still offered in plan mode because it can uphold plan
    # mode's guarantee -- the project does not change -- per call, which the registry's
    # all-or-nothing gate cannot. A tool that opts in takes the whole obligation: the
    # registry stops checking on its behalf. Three tools carry it, each differently:
    # `terminal` refuses any command that writes (refusing all of them also refuses
    # `git log`, and a plan written without the project's history is a worse plan);
    # `write_file` and `patch` refuse everything but the note files in
    # `permission.plan_notes`, via `plan_gate.refuse_unless_plan_note`; `memory` checks
    # nothing, because its writes land in the profile directory and never the workspace.
    gates_itself_in_plan_mode: ClassVar[bool] = False

    # The inverse of the withhold: a tool that exists ONLY in plan mode. `exit_plan`
    # is the one setter -- proposing a plan for approval is meaningless anywhere else,
    # and offering it outside plan mode would put a "finish planning" button in a
    # session that never planned. The registry gates it on `read_only` AND a wired
    # `plan_handler`, which also keeps it out of read-only subagents.
    plan_only: ClassVar[bool] = False

    # Name of a ToolContext attribute that must be wired (non-None) for this tool to
    # exist at all -- `ask_user` names "ask_handler", `delegate` names "delegator".
    # The registry hides the tool from the schema when the attribute is None, so a
    # run with nobody in it is never offered a tool that would wait on a human
    # (invariant 16) and a subagent is never offered delegation it cannot have, and
    # an unwired handler can never silently deny (the exit_plan lesson, generalised).
    requires_handler: ClassVar[str | None] = None

    # What the model is told if it calls the tool anyway (hidden is not unreachable:
    # a model may emit any name). Each tool owns its wording because the useful
    # refusal says what to do instead, and that differs per tool.
    handler_missing: ClassVar[str | None] = None

    # Service gate: a zero-argument callable, or None for "always available".
    #
    # Typed as Any rather than ClassVar[Callable[[], bool] | None] because Python's
    # descriptor protocol turns a plain function assigned to a class attribute into a
    # method -- it would silently receive `self`. Declare it with `staticmethod(...)`
    # at the subclass, and see `_probe_for` below for the safe accessor.
    check_fn: ClassVar[Any] = None
    check_ttl: ClassVar[float] = 30.0

    # Set True by subclasses whose name/description/input_model are only known per
    # instance -- MCP tools, whose identity comes from a server at connect time. It
    # suppresses the class-definition-time declaration check below, and nothing else.
    dynamic_declaration: ClassVar[bool] = False

    def offered(self, context: Any) -> bool:
        """Whether to show this tool in this context at all. For a tool with nothing to
        act on (`mcp_resources` with no server offering resources)."""
        return True

    @classmethod
    def service_probe(cls) -> Callable[[], bool] | None:
        """The availability probe as a plain callable, or None."""
        probe = cls.__dict__.get("check_fn", cls.check_fn)
        if probe is None:
            return None
        if isinstance(probe, staticmethod):
            return probe.__func__
        return probe if callable(probe) else None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Catch a missing declaration at import time rather than at first use.
        if not getattr(cls, "__abstractmethods__", None) and not cls.dynamic_declaration:
            for required in ("name", "description", "input_model"):
                if not hasattr(cls, required):
                    raise TypeError(f"{cls.__name__} must declare {required!r}")

    @abstractmethod
    async def run(self, args: InputT, context: ToolContext) -> ToolResult:
        """Execute the tool. ``args`` is already validated against ``input_model``."""

    def parse_args(self, raw: dict[str, Any]) -> InputT:
        """Validate raw arguments, raising a model-facing error on failure.

        A string given for a list field is read as the list it meant first
        (`tool/lenient.py`): that shape alone cost delegate 8 of its 17 calls.
        """
        try:
            return self.input_model.model_validate(loosen(self.input_model, raw))  # type: ignore[return-value]
        except ValidationError as exc:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"invalid arguments for {self.name}: {_format_validation_error(exc)}",
                source=exc,
            ) from exc

    def json_schema(self, context: ToolContext | None = None) -> dict[str, Any]:
        """The OpenAI function-calling definition for this tool.

        Takes the context so a tool whose declaration depends on configuration can say
        so. Most do not and ignore it.
        """
        del context
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": model_to_json_schema(self.input_model),
            },
        }

    def permission_action_for(self, args: InputT, context: ToolContext) -> str | None:
        """The permission this specific call needs, or None if it needs none.

        Almost always the class attribute. `terminal` overrides it: plan mode implies
        the `safe` preset, where `bash` is "ask", so a planning agent running `git log`
        would raise a modal -- for a command the read-only gate has already proven has
        no effects. The permission system exists to gate effects; there are none to
        gate here.
        """
        return self.permission_action

    def resource_for(self, args: InputT) -> str | None:
        """The resource a permission check should be scoped to, if any.

        Tools that touch a path override this so rules can match on path patterns.
        """
        return None

    def permission_request_for(
        self, args: InputT, context: ToolContext
    ) -> PermissionRequest | None:
        """The permission request this call makes, or None when it needs none.

        The default composes `permission_action_for` and `resource_for`. `terminal`
        overrides it to attach the shell-risk findings, which is what turns a blanket
        `bash` grant into "finding-free commands only".
        """
        action = self.permission_action_for(args, context)
        if action is None:
            return None
        return PermissionRequest(
            action=action, resource=self.resource_for(args), tool_name=self.name
        )

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"


def _format_validation_error(exc: ValidationError) -> str:
    """Render Pydantic errors compactly enough for a model to act on."""
    parts = []
    for error in exc.errors()[:5]:
        location = ".".join(str(p) for p in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


class ServiceGate:
    """TTL-cached availability probe with transient-failure suppression.

    The grace window matters: without it a probe that blips False for one turn strips
    the tool from the schema mid-conversation, and the model -- which was just told the
    tool exists -- starts hallucinating around its absence.
    """

    def __init__(self, ttl: float = 30.0, grace: float = 60.0) -> None:
        self.ttl = ttl
        self.grace = grace
        self._cache: dict[str, tuple[float, bool]] = {}
        self._last_ok: dict[str, float] = {}

    def check(self, name: str, probe: Callable[[], bool], now: float | None = None) -> bool:
        now = now if now is not None else time.monotonic()

        cached = self._cache.get(name)
        if cached is not None and now - cached[0] < self.ttl:
            return cached[1]

        try:
            available = bool(probe())
        except Exception:
            available = False

        if available:
            self._last_ok[name] = now
        else:
            last_ok = self._last_ok.get(name)
            if last_ok is not None and now - last_ok < self.grace:
                # Recently healthy: treat as a blip rather than removing the tool.
                available = True

        self._cache[name] = (now, available)
        return available

    def invalidate(self, name: str | None = None) -> None:
        if name is None:
            self._cache.clear()
        else:
            self._cache.pop(name, None)
