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
import contextlib
import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ramp.config.preset import preset_policy
from ramp.config.schema import PermissionConfig, PermissionMode, PermissionPolicy
from ramp.permission.findings import AUTO_ASKS, Finding, FindingKind, kinds_of, render_glossary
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
    #: What the shell-risk classifier saw (`ramp/tool/shell_risk.py`). Static labels,
    #: never command text; rendered into the prompt and kept in the audit record.
    findings: tuple[Finding, ...] = ()
    #: The programs behind those findings (`Verdict.triggers`): what "always" on this
    #: prompt may cover beyond the exact command. `None` or empty keeps it exact.
    triggers: tuple[str, ...] | None = None

    def describe(self) -> str:
        target = f" {self.resource}" if self.resource else ""
        via = f" (via {self.tool_name})" if self.tool_name else ""
        kinds = f" [{', '.join(self.kinds)}]" if self.findings else ""
        return f"{self.action}{target}{via}{kinds}"

    @property
    def kinds(self) -> tuple[str, ...]:
        return kinds_of(self.findings)

    @property
    def prompt_detail(self) -> str | None:
        """The detail the handler shows: the caller's, plus one line per finding."""
        glossary = render_glossary(self.findings) if self.findings else ""
        if self.detail and glossary:
            return f"{self.detail}\n{glossary}"
        return self.detail or glossary or None


@dataclass(slots=True)
class PermissionDecision:
    allowed: bool
    policy: PermissionPolicy
    reason: str | None = None
    remembered: bool = False
    findings: tuple[Finding, ...] = ()
    #: Why, as one of REASONS -- the audit's vocabulary, not the prose in `reason`.
    reason_code: str = ""
    #: Whether a person was actually asked.
    prompted: bool = False


#: Findings whose program says what the risk is, so approving one `git checkout --`
#: may cover the next. Not the others: approving one `curl | bash` says nothing about
#: the next script, and an opaque command is one nobody could read.
WIDENABLE: frozenset[FindingKind] = frozenset({FindingKind.DESTRUCTIVE, FindingKind.PUBLISHES})

#: Every way a decision can be reached. The SQL CHECK in `session/store.py` lists the
#: same words; a test asserts the two cannot drift.
REASONS: tuple[str, ...] = (
    "preset_allow", "preset_deny", "rule_match", "session_grant", "user_allowed",
    "user_denied", "no_handler", "non_interactive", "risk_finding", "hook_blocked",
    "reviewer_veto",
)


@dataclass(slots=True)
class PermissionEvent:
    """One decision, as the audit records it. Written before the decision is returned."""

    session_id: str | None
    ts: str
    tool_name: str | None
    action: str
    resource: str | None
    mode: str
    allowed: bool
    reason: str
    prompted: bool
    findings: tuple[str, ...] = ()
    detail: str | None = None


#: Where decisions go. Set at the composition root; the manager never imports the store.
PermissionSink = Callable[[PermissionEvent], Awaitable[None]]


class PermissionScope:
    """Grants remembered for the lifetime of one session."""

    def __init__(self) -> None:
        # A grant remembers the findings it was shown: "always" on a prompt that named
        # `publishes` covers that command with that finding, and a blanket grant for an
        # action (`/approve bash`) covers only finding-free requests. A denial covers
        # every finding -- deny is the safe direction.
        self._granted: set[tuple[str, str | None, frozenset[Finding]]] = set()
        self._denied: set[tuple[str, str | None]] = set()
        # "Always" on a prompt that only a finding raised, keyed by the programs behind
        # it rather than the command text -- see `PermissionManager._widens`.
        self._kinds: set[tuple[str, frozenset[str], frozenset[Finding]]] = set()

    def remember_kind(
        self, action: str, triggers: tuple[str, ...], findings: tuple[Finding, ...]
    ) -> None:
        self._kinds.add((action, frozenset(triggers), frozenset(findings)))

    def lookup_kind(
        self, action: str, triggers: tuple[str, ...], findings: tuple[Finding, ...]
    ) -> bool:
        wanted = frozenset(findings)
        return any(
            granted_action == action and frozenset(triggers) <= programs and wanted <= covered
            for granted_action, programs, covered in self._kinds
        )

    def remember(
        self,
        action: str,
        resource: str | None,
        allowed: bool,
        findings: tuple[Finding, ...] = (),
    ) -> None:
        if allowed:
            self._granted.add((action, resource, frozenset(findings)))
        else:
            self._denied.add((action, resource))

    def lookup(
        self, action: str, resource: str | None, findings: tuple[Finding, ...] = ()
    ) -> bool | None:
        wanted = frozenset(findings)
        for key in ((action, resource), (action, None)):
            if key in self._denied:
                return False
            for granted_action, granted_resource, covered in self._granted:
                if (granted_action, granted_resource) == key and wanted <= covered:
                    return True
        return None

    def clear(self) -> None:
        self._granted.clear()
        self._denied.clear()
        self._kinds.clear()

    def granted(self) -> list[tuple[str, str | None, tuple[str, ...]]]:
        """What has been approved for the rest of this session, with the finding
        kinds each grant covers.

        A standing grant the user cannot see or revoke is a permission system that
        only appears to be one.
        """
        rows = [
            (action, resource, tuple(sorted(f.kind.value for f in covered)))
            for action, resource, covered in self._granted
        ]
        # A kind grant has no command to show, so it is listed by what it covers.
        rows += [
            (action, "any " + " or ".join(sorted(programs)), tuple(sorted(f.kind.value for f in covered)))
            for action, programs, covered in self._kinds
        ]
        return sorted(rows, key=lambda row: (row[0], row[1] or "", row[2]))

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
        self._mode: PermissionMode = config.mode
        # Called with (before, after) whenever the mode changes, so a front end can
        # settle a question it is showing that the new mode no longer asks.
        self._mode_listeners: list[Callable[[PermissionMode, PermissionMode], None]] = []
        self.accept_findings: frozenset[str] = frozenset(config.accept_findings)
        #: `permission.reviewer`, and the callable the runtime installs to ask the
        #: reviewer model: (request, session id) -> (allow, reason), or None when it
        #: could not answer -- in which case the decision stands as it was.
        self.reviewer_mode: str = config.reviewer
        self.reviewer: Callable[[PermissionRequest, str | None], Awaitable[tuple[bool, str] | None]] | None = None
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
        self._sink: PermissionSink | None = None
        # One prompt at a time. Parallel tool calls have always been able to reach here
        # together, and writing subagents make it routine: four of them hitting one
        # modal means four questions racing for one dialog, of which the user sees the
        # last and answers it for all of them. Serialising also makes "remember this"
        # work as written -- the second asker now finds the scope entry the first one
        # created, instead of asking a question that was already answered.
        self._ask_lock: asyncio.Lock | None = None

    @property
    def mode(self) -> PermissionMode:
        return self._mode

    @mode.setter
    def mode(self, value: PermissionMode) -> None:
        before, self._mode = self._mode, value
        if before != value:
            for listener in list(self._mode_listeners):
                with contextlib.suppress(Exception):
                    listener(before, value)

    def on_mode_change(self, listener: Callable[[PermissionMode, PermissionMode], None]) -> None:
        """Be told about every mode change. Queued questions re-decide by themselves
        (`_ask`); this is for the one already on screen."""
        self._mode_listeners.append(listener)

    def would_allow(self, request: PermissionRequest) -> bool:
        """Whether the current mode, rules and grants would let ``request`` run
        without asking -- the question a front end asks of an open dialog after the
        mode changed underneath it."""
        if request.action == "web_consent":
            return self.mode == "auto" and self._handler is not None and (
                self.scope.lookup(request.action, request.resource) is not False
            )
        outcome = self._resolve(request)
        return isinstance(outcome, PermissionDecision) and outcome.allowed

    def asking_findings(self, findings: tuple[Finding, ...]) -> tuple[Finding, ...]:
        """The findings that still stop an `auto` policy under the current mode.

        AUTO means never ask: only the kinds in `AUTO_ASKS` -- deleting a whole
        project, repository, home or disk, and a secret path the classifier could
        not pin -- survive it. Every other mode asks about every finding.
        """
        if self.mode == "auto":
            return tuple(f for f in findings if f.kind in AUTO_ASKS)
        return findings

    def set_handler(self, handler: ConfirmHandler) -> None:
        self._handler = handler

    def set_sink(self, sink: PermissionSink | None) -> None:
        """Where every decision is recorded. Bookkeeping: a failing sink never
        changes a decision, and it is awaited outside the ask lock."""
        self._sink = sink

    async def _emit(
        self,
        decision: PermissionDecision,
        request: PermissionRequest,
        session_id: str | None,
        mode: str | None = None,
    ) -> None:
        if self._sink is None:
            return
        event = PermissionEvent(
            session_id=session_id,
            ts=datetime.now(UTC).isoformat(),
            tool_name=request.tool_name,
            action=request.action,
            resource=request.resource,
            mode=mode or self.mode,
            allowed=decision.allowed,
            reason=decision.reason_code,
            prompted=decision.prompted,
            findings=request.kinds,
            detail=decision.reason,
        )
        with contextlib.suppress(Exception):
            await self._sink(event)

    async def note_refusal(
        self,
        session_id: str | None,
        tool_name: str,
        action: str,
        detail: str,
        resource: str | None = None,
    ) -> None:
        """A tool refused a call on its own -- the plan gate, a protected path, the
        read-only shell -- without ever asking the manager.

        Those refusals were invisible to `waive audit`, which is the instrument built to
        answer "what is being refused": finding the plan-mode shell failure that had
        been killing plan mode for a fortnight took a full-text scan of `messages`.

        The code is `preset_deny` because it is the mode's policy refusing, and because
        `permission_events.reason` carries a CHECK constraint and this schema has no
        ALTER path -- a new code would insert on a fresh database and raise on every
        existing one. What kind of refusal it was rides in `action` and `detail`.
        """
        await self._emit(
            PermissionDecision(
                allowed=False, policy="deny", reason=detail, reason_code="preset_deny"
            ),
            PermissionRequest(action=action, resource=resource, tool_name=tool_name),
            session_id,
        )

    async def note_block(self, session_id: str | None, tool_name: str, reason: str) -> None:
        """A pre-tool hook blocked a call. Recorded like a denial: until now a hook
        block was invisible in every record."""
        await self._emit(
            PermissionDecision(allowed=False, policy="deny", reason=reason, reason_code="hook_blocked"),
            PermissionRequest(action="hook", resource=None, tool_name=tool_name),
            session_id,
        )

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
        session_id: str | None = None,
    ) -> PermissionDecision:
        """Resolve an action to an allow/deny, prompting if the policy says to ask."""
        return await self.check_request(
            PermissionRequest(action=action, resource=resource, tool_name=tool_name, detail=detail),
            session_id=session_id,
        )

    def accepts(self, findings: tuple[Finding, ...]) -> bool:
        """Whether `permission.accept_findings` lets these run unasked."""
        return "all" in self.accept_findings or all(
            f.kind.value in self.accept_findings for f in findings
        )

    async def check_request(
        self, request: PermissionRequest, *, session_id: str | None = None
    ) -> PermissionDecision:
        """Resolve a request and record the decision. Order: the deny tier, the
        session scope, rules and presets -- with a finding turning `auto` into `ask`
        unless accepted -- then the prompt.

        The deny tier comes first and nothing lifts it: pinned access to a protected
        path is refused whatever the mode, the rules or the standing grants say. The
        record is written before the decision is returned, like the inbox row before
        a tool runs: a crash after an allow still shows the allow.
        """
        # The mode the question was asked under, taken before any prompt. The dialog's
        # "Auto mode" answer turns the dial while the question is open, and reading the
        # mode afterwards logged six ordinary `dev` prompts as `auto` ones -- which is
        # exactly the question the audit exists to answer.
        mode = self.mode
        decision = await self._decide(request, session_id)
        decision = await self._reviewed(request, decision, session_id)
        await self._emit(decision, request, session_id, mode)
        return decision

    def _reviews(self, request: PermissionRequest) -> bool:
        return (
            self.reviewer is not None
            and self.reviewer_mode != "off"
            and self.mode == "auto"
            and bool(request.findings)
        )

    async def _reviewed(
        self, request: PermissionRequest, decision: PermissionDecision, session_id: str | None
    ) -> PermissionDecision:
        """A flagged command AUTO allowed unasked, read once more by the reviewer model.

        Only allowances the mode made on its own: a person's answer or a standing
        grant is never second-guessed, and a refusal needs no review."""
        if not (decision.allowed and not decision.prompted and not decision.remembered and self._reviews(request)):
            return decision
        assert self.reviewer is not None
        verdict = await self.reviewer(request, session_id)
        if verdict is None:
            return decision
        allow, why = verdict
        if allow:
            return dataclasses.replace(decision, reason=f"reviewer: {why}" if why else decision.reason)
        if self.reviewer_mode == "advise":
            return dataclasses.replace(decision, reason=f"reviewer would refuse: {why}")
        return PermissionDecision(
            allowed=False,
            policy="deny",
            reason=(
                f"a reviewer model refused this command: {why}. Do it another way, or "
                "explain to the user why it is needed."
            ),
            findings=request.findings,
            reason_code="reviewer_veto",
        )

    async def confirm(
        self, request: PermissionRequest, *, session_id: str | None = None
    ) -> PermissionDecision:
        """Ask, whatever the mode says, and record it like any other decision.

        For questions that are not about how autonomous to be -- sending search queries
        to someone else's server is one -- so `auto` must not answer them. A grant made
        earlier this session still answers without a prompt.

        The one exception is interactive AUTO: the user turned on "never ask", and a
        consent question is still a question. It answers for this session only --
        nothing is saved, so stepping back down asks again -- and an unattended run
        (cron, headless) still refuses, because nobody there turned any dial.
        """
        mode = self.mode
        if (
            mode == "auto"
            and self._handler is not None
            and self.scope.lookup(request.action, request.resource) is not False
        ):
            decision = PermissionDecision(
                allowed=True, policy="auto", reason_code="preset_allow"
            )
        else:
            decision = await self._ask(request)
        await self._emit(decision, request, session_id, mode)
        return decision

    async def decided_by_hook(
        self, request: PermissionRequest, decision: str, *, session_id: str | None = None
    ) -> PermissionDecision:
        """A `pre_tool` hook's answer, recorded like any other decision.

        `allow` skips the question -- never the deny tier: a hook cannot open a pinned
        secret, as no rule or grant can. `ask` puts the question to the user whatever
        the mode says. Anything else falls through to the normal decision."""
        mode = self.mode
        if decision == "allow" and not any(f.policy == "deny" for f in request.findings):
            outcome = PermissionDecision(
                allowed=True, policy="auto", findings=request.findings, reason_code="rule_match",
                reason="allowed by a pre_tool hook",
            )
        elif decision == "ask" and not any(f.policy == "deny" for f in request.findings):
            outcome = await self._ask(request, force=True)
        else:
            outcome = await self._decide(request)
        await self._emit(outcome, request, session_id, mode)
        return outcome

    async def _decide(
        self, request: PermissionRequest, session_id: str | None = None
    ) -> PermissionDecision:
        outcome = self._resolve(request)
        if isinstance(outcome, PermissionDecision):
            return outcome
        if self._reviews(request):
            # The question still goes to the person -- with a second opinion on it.
            assert self.reviewer is not None
            verdict = await self.reviewer(request, session_id)
            if verdict is not None:
                word = "would allow" if verdict[0] else "would refuse"
                note = f"Reviewer model {word} this: {verdict[1]}"
                request = dataclasses.replace(
                    request, detail=f"{request.detail}\n{note}" if request.detail else note
                )
        return await self._ask(request, widen=outcome)

    def _resolve(self, request: PermissionRequest) -> PermissionDecision | bool:
        """Everything short of asking: a decision, or -- when only a person can
        answer -- whether "always" on that question may widen (`_widens`)."""
        action, resource, findings = request.action, request.resource, request.findings
        if any(f.policy == "deny" for f in findings):
            return PermissionDecision(
                allowed=False,
                policy="deny",
                reason=(
                    f"{action} {resource or ''} touches a protected path (secrets, keys, "
                    "git internals or Waive's own config) and is refused in every mode; "
                    "permission.unprotect widens the set"
                ).replace("  ", " "),
                findings=findings,
                reason_code="risk_finding",
            )

        remembered = self.scope.lookup(action, resource, findings)
        if remembered is not None:
            return PermissionDecision(
                allowed=remembered,
                policy="auto" if remembered else "deny",
                reason=None if remembered else "denied earlier in this session",
                remembered=True,
                findings=findings,
                reason_code="session_grant" if remembered else "user_denied",
            )

        rule = self.rules.match(action, resource)
        policy = rule.policy if rule is not None else preset_policy(self.mode, action)
        from_rule = rule is not None
        widen = False
        asking = self.asking_findings(findings)
        if policy == "auto" and asking and not self.accepts(asking):
            # A rule or preset is a statement about the action; a finding is a fact
            # about this command the rule never saw.
            policy = "ask"
            widen = self._widens(request)
            if widen and self.scope.lookup_kind(action, request.triggers or (), findings):
                return PermissionDecision(
                    allowed=True,
                    policy="auto",
                    remembered=True,
                    findings=findings,
                    reason_code="session_grant",
                )

        if policy == "auto":
            return PermissionDecision(
                allowed=True,
                policy=policy,
                findings=findings,
                reason_code="rule_match" if from_rule else "preset_allow",
            )

        if policy == "deny":
            return PermissionDecision(
                allowed=False,
                policy=policy,
                reason=f"{action} is denied by the {self.mode!r} permission policy",
                findings=findings,
                reason_code="rule_match" if from_rule else "preset_deny",
            )

        return widen

    @staticmethod
    def _widens(request: PermissionRequest) -> bool:
        """Whether "always" here may cover this *kind* of command, not only this text.

        Only when the action alone would have run -- a finding is the whole reason for
        the question -- and every finding is one whose program names the risk. An exact
        command key almost never matched again: of 208 prompts on record, 203 were for
        distinct commands, and in `auto` mode a remembered answer was reused zero times,
        so "always" asked again for the next `git checkout -- <another file>`.
        """
        return bool(request.triggers) and all(f.kind in WIDENABLE for f in request.findings)

    @staticmethod
    def _with_scope_note(request: PermissionRequest) -> PermissionRequest:
        """The question, saying what "always" will cover -- it is wider than the command
        on screen, and a grant nobody was told about is not one they gave."""
        programs = " or ".join(f"`{p}`" for p in request.triggers or ())
        note = (
            f'"Always this" covers any {programs} flagged {", ".join(request.kinds)}, '
            "for this session"
        )
        return dataclasses.replace(
            request, detail=f"{request.detail}\n{note}" if request.detail else note
        )

    async def _ask(
        self, request: PermissionRequest, *, widen: bool = False, force: bool = False
    ) -> PermissionDecision:
        if self._handler is None:
            if self.non_interactive:
                named = f" ({', '.join(request.kinds)})" if request.findings else ""
                hint = (
                    "; set permission.accept_findings to run commands with this finding "
                    "unattended"
                    if request.findings
                    else ""
                )
                return PermissionDecision(
                    allowed=False,
                    policy="ask",
                    reason=(
                        f"{request.action} requires confirmation{named} and this session "
                        f"is non-interactive{hint}"
                    ),
                    findings=request.findings,
                    reason_code="non_interactive",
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
                findings=request.findings,
                reason_code="no_handler",
            )

        # Created lazily: PermissionManager is built at import-adjacent time in some
        # paths, and asyncio.Lock binds to the running loop.
        if self._ask_lock is None:
            self._ask_lock = asyncio.Lock()

        async with self._ask_lock:
            # Someone may have answered this exact question -- or this kind -- while we
            # queued.
            remembered = self.scope.lookup(request.action, request.resource, request.findings)
            if remembered is None and widen and self.scope.lookup_kind(
                request.action, request.triggers or (), request.findings
            ):
                remembered = True
            if remembered is not None:
                return PermissionDecision(
                    allowed=remembered,
                    policy="ask",
                    reason=None if remembered else "denied earlier in this session",
                    remembered=True,
                    findings=request.findings,
                    reason_code="session_grant" if remembered else "user_denied",
                )
            # Or the mode changed while we queued: one "Auto mode" answer, or a
            # shift+tab, used to leave every question behind it still to be asked,
            # each under the mode it was raised in.
            if force:
                pass  # asked on purpose (a hook said `ask`): the mode does not answer it
            elif request.action == "web_consent":
                if self.mode == "auto" and self._handler is not None:
                    return PermissionDecision(allowed=True, policy="auto", reason_code="preset_allow")
            else:
                settled = self._resolve(request)
                if isinstance(settled, PermissionDecision) and settled.allowed:
                    return settled
            allowed, remember = await self._handler(
                self._with_scope_note(request) if widen else request
            )

        if remember:
            self.scope.remember(request.action, request.resource, allowed, request.findings)
            if allowed and widen:
                self.scope.remember_kind(request.action, request.triggers or (), request.findings)

        return PermissionDecision(
            allowed=allowed,
            policy="ask",
            reason=None if allowed else f"the user declined to allow {request.describe()}",
            findings=request.findings,
            reason_code="user_allowed" if allowed else "user_denied",
            prompted=True,
        )

    def grant_for_session(
        self, action: str, resource: str | None = None, findings: tuple[Finding, ...] = ()
    ) -> None:
        """A standing grant. Without ``findings`` it covers only finding-free
        requests; with them, requests whose findings are all among those named."""
        self.scope.remember(action, resource, True, findings)


@dataclass(slots=True)
class RecordingHandler:
    """Test/headless handler that answers from a fixed script.

    Also used by ``waive --yes`` to approve everything while still recording what was
    asked, so the transcript shows which actions needed confirmation.
    """

    answer: bool = True
    remember: bool = False
    seen: list[PermissionRequest] = field(default_factory=list)

    async def __call__(self, request: PermissionRequest) -> tuple[bool, bool]:
        self.seen.append(request)
        return self.answer, self.remember
