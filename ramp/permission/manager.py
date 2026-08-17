"""Permission manager (ARCH.md §9).

Resolution order for an ``(action, resource)`` pair:

  1. a session grant remembered from an earlier "allow for this session"
  2. the most specific matching rule
  3. the preset policy for the active mode

A design point the previous implementation got wrong: when the policy is "ask" and no
interactive handler has been installed, that is a **programming error**, not a denial.
It shipped with the confirmation dialog constructed without a handler, so every "ask"
auto-denied -- and since the default ``dev`` preset asks for ``bash``, the terminal
tool could never run at all. Here that situation is logged loudly and the caller must
opt into non-interactive behaviour explicitly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ramp.config.preset import preset_policy
from ramp.config.schema import PermissionConfig, PermissionMode, PermissionPolicy
from ramp.permission.rules import PermissionRule, RuleSet
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class PermissionRequest:
    """What the user is being asked to approve."""

    action: str
    resource: str | None = None
    tool_name: str | None = None
    detail: str | None = None

    def describe(self) -> str:
        target = f" {self.resource}" if self.resource else ""
        via = f" (via {self.tool_name})" if self.tool_name else ""
        return f"{self.action}{target}{via}"


@dataclass(slots=True)
class PermissionDecision:
    allowed: bool
    policy: PermissionPolicy
    reason: str | None = None
    remembered: bool = False


class PermissionScope:
    """Grants remembered for the lifetime of one session."""

    def __init__(self) -> None:
        self._granted: set[tuple[str, str | None]] = set()
        self._denied: set[tuple[str, str | None]] = set()

    def remember(self, action: str, resource: str | None, allowed: bool) -> None:
        (self._granted if allowed else self._denied).add((action, resource))

    def lookup(self, action: str, resource: str | None) -> bool | None:
        for key in ((action, resource), (action, None)):
            if key in self._granted:
                return True
            if key in self._denied:
                return False
        return None

    def clear(self) -> None:
        self._granted.clear()
        self._denied.clear()

    def granted(self) -> list[tuple[str, str | None]]:
        """What has been approved for the rest of this session.

        A standing grant the user cannot see or revoke is a permission system that
        only appears to be one.
        """
        return sorted(self._granted, key=lambda pair: (pair[0], pair[1] or ""))

    def denied(self) -> list[tuple[str, str | None]]:
        return sorted(self._denied, key=lambda pair: (pair[0], pair[1] or ""))


# Returns (allowed, remember_for_session).
ConfirmHandler = Callable[[PermissionRequest], Awaitable[tuple[bool, bool]]]


class PermissionManager:
    """Decides whether a tool action may proceed."""

    def __init__(
        self,
        config: PermissionConfig | None = None,
        *,
        handler: ConfirmHandler | None = None,
        non_interactive: bool = False,
    ) -> None:
        config = config or PermissionConfig()
        self.mode: PermissionMode = config.mode
        self.rules = RuleSet(
            [
                PermissionRule(
                    action=r.action, policy=r.policy, path_pattern=r.path_pattern
                )
                for r in config.rules
            ]
        )
        self.scope = PermissionScope()
        self._handler = handler
        # When set, "ask" resolves to deny without prompting. For cron and headless
        # runs, where there is nobody to answer.
        self.non_interactive = non_interactive
        self._warned_no_handler = False
        # One prompt at a time. Parallel tool calls have always been able to reach here
        # together, and writing subagents make it routine: four of them hitting one
        # modal means four questions racing for one dialog, of which the user sees the
        # last and answers it for all of them. Serialising also makes "remember this"
        # work as written -- the second asker now finds the scope entry the first one
        # created, instead of asking a question that was already answered.
        self._ask_lock: asyncio.Lock | None = None

    def set_handler(self, handler: ConfirmHandler) -> None:
        self._handler = handler

    @property
    def has_handler(self) -> bool:
        return self._handler is not None

    def policy_for(self, action: str, resource: str | None = None) -> PermissionPolicy:
        """The configured policy, before any interactive step."""
        rule = self.rules.match(action, resource)
        if rule is not None:
            return rule.policy
        return preset_policy(self.mode, action)

    async def check(
        self,
        action: str,
        resource: str | None = None,
        *,
        tool_name: str | None = None,
        detail: str | None = None,
    ) -> PermissionDecision:
        """Resolve an action to an allow/deny, prompting if the policy says to ask."""
        remembered = self.scope.lookup(action, resource)
        if remembered is not None:
            return PermissionDecision(
                allowed=remembered,
                policy="auto" if remembered else "deny",
                reason=None if remembered else "denied earlier in this session",
                remembered=True,
            )

        policy = self.policy_for(action, resource)

        if policy == "auto":
            return PermissionDecision(allowed=True, policy=policy)

        if policy == "deny":
            return PermissionDecision(
                allowed=False,
                policy=policy,
                reason=f"{action} is denied by the {self.mode!r} permission policy",
            )

        return await self._ask(
            PermissionRequest(action=action, resource=resource, tool_name=tool_name, detail=detail)
        )

    async def _ask(self, request: PermissionRequest) -> PermissionDecision:
        if self._handler is None:
            if self.non_interactive:
                return PermissionDecision(
                    allowed=False,
                    policy="ask",
                    reason=(
                        f"{request.action} requires confirmation and this session is "
                        "non-interactive"
                    ),
                )
            # Not a normal denial -- something failed to wire up. Say so loudly, once,
            # because the symptom (a tool that silently never runs) is very confusing.
            if not self._warned_no_handler:
                self._warned_no_handler = True
                log.error(
                    "permission policy is 'ask' for %r but no confirmation handler is "
                    "installed; denying. This is a wiring bug -- the composition root "
                    "must call PermissionManager.set_handler().",
                    request.action,
                )
            return PermissionDecision(
                allowed=False,
                policy="ask",
                reason=f"{request.action} needs confirmation but no prompt is available",
            )

        # Created lazily: PermissionManager is built at import-adjacent time in some
        # paths, and asyncio.Lock binds to the running loop.
        if self._ask_lock is None:
            self._ask_lock = asyncio.Lock()

        async with self._ask_lock:
            # Someone may have answered this exact question while we queued.
            remembered = self.scope.lookup(request.action, request.resource)
            if remembered is not None:
                return PermissionDecision(
                    allowed=remembered,
                    policy="ask",
                    reason=None if remembered else "denied earlier in this session",
                    remembered=True,
                )
            allowed, remember = await self._handler(request)

        if remember:
            self.scope.remember(request.action, request.resource, allowed)

        return PermissionDecision(
            allowed=allowed,
            policy="ask",
            reason=None if allowed else f"the user declined to allow {request.describe()}",
        )

    def grant_for_session(self, action: str, resource: str | None = None) -> None:
        self.scope.remember(action, resource, True)


@dataclass(slots=True)
class RecordingHandler:
    """Test/headless handler that answers from a fixed script.

    Also used by ``ramp --yes`` to approve everything while still recording what was
    asked, so the transcript shows which actions needed confirmation.
    """

    answer: bool = True
    remember: bool = False
    seen: list[PermissionRequest] = field(default_factory=list)

    async def __call__(self, request: PermissionRequest) -> tuple[bool, bool]:
        self.seen.append(request)
        return self.answer, self.remember
