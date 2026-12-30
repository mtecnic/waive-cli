"""The agent loop (ARCH.md §3).

One turn: prompt -> model -> tools -> model -> ... -> final text. The shape is
unremarkable; the details are where agents fail.

What this implementation insists on, each of which was broken in the previous attempt:

- **Durability before side effects.** A tool call is written to the durable inbox
  before it executes and settled after. A crash between the two leaves a row that
  ``recover`` finds and reports, rather than a silent gap.
- **Real cancellation.** The cancel token comes from the actor and is checked at every
  await boundary, including inside the stream. Previously a fresh ``asyncio.Event()``
  was constructed at the call site, so nothing could ever set it.
- **Tool-call errors reach the model.** A call whose arguments failed to parse becomes
  a tool-result message explaining the problem, so the model can reissue it. It is
  never executed with silently-emptied arguments.
- **Execution in waves.** Calls in one assistant turn run in the order the model
  issued them, with one relaxation: a run of non-mutating calls (reads, searches,
  delegation) overlaps. A mutating call -- an edit, a shell command -- waits for
  everything before it and runs alone, so "write, then read it back" and "edit, then
  run the tests" mean what they say. Before this, all four ran at once, and a shell
  command that wrote a file lost the race to the read issued after it. Results are
  re-ordered to match the call order, because providers require tool-result messages
  to line up with their calls.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ramp import telemetry
from ramp.agent import notes
from ramp.agent.checkpoint import Checkpoint, GitCheckpointer
from ramp.agent.compaction import (
    CompactionEngine,
    CompactionTrigger,
    summary_message,
)
from ramp.agent.doom_loop import DEFAULT_THRESHOLDS, DoomLoopDetector
from ramp.agent.notes import doom_message
from ramp.agent.reasoning import (
    Effort,
    Reasoning,
    Step,
    thinking_kwargs,
    wants_thinking,
)
from ramp.context.builder import ContextBuilder
from ramp.error.classifier import stated_prompt, stated_window
from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind
from ramp.provider.endpoint import ChatRequest
from ramp.provider.registry import ProviderRegistry, ResolvedModel
from ramp.provider.stream import (
    Completion,
    CompletionDone,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallStarted,
)
from ramp.session import budget as budgeting
from ramp.session import demote
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.budget import Budget, schema_digest
from ramp.session.context import ESTIMATE_CHARS_PER_TOKEN
from ramp.session.images import attach as attach_images
from ramp.session.message import Message, Role, ToolCallRecord, to_openai_messages
from ramp.session.store import TRIMMED_FLAG, SessionStore, UsageRecord
from ramp.tool.base import ToolContext, ToolResult
from ramp.tool.hooks import HookEvent, HookOutcome
from ramp.tool.registry import ToolRegistry
from ramp.util.log import get_logger
from ramp.util.secrets import RESULT_RULES, redact

log = get_logger(__name__)

# Calls that could have shared a round with their neighbours. `browser` is deliberately
# absent: one page behind one lock, so batching it would be wrong, not merely wasteful.
# Edits are absent for the same reason -- sequencing them is the point.
BATCHABLE = frozenset(
    {"read_file", "list_dir", "search_files", "diagnostics", "session_search", "terminal"}
)

# Tools that never change anything, so they need no checkpoint.
READ_ONLY_TOOLS = frozenset(
    {"read_file", "list_dir", "search_files", "todo", "process", "diagnostics", "tasks"}
)

# The calls the survey advisory counts (see TurnStats.undelegated_reads). Deliberately
# narrower than READ_ONLY_TOOLS: `terminal` and `diagnostics` repeat by necessity in
# the edit loop, and counting them would fire the advisory on a turn that is editing
# perfectly well.
SURVEY_TOOLS = frozenset({"read_file", "search_files", "list_dir"})


class Cancelled(Exception):
    """Raised internally to unwind a turn that the user cancelled."""


def _clock() -> str:
    """Local wall-clock time, for the lines that mark a boundary in a long run.

    A turn that extends itself six times over an afternoon leaves six of these in the
    transcript, and what the reader wants from them is *when* -- to line the boundary up
    against a log, a build, or whatever else was happening on the machine at the time.
    """
    return datetime.now().strftime("%H:%M:%S")


#: How many times a turn resamples after a stream dies mid-answer. The provider layer
#: will not fail over once output has reached the caller (that would splice two
#: answers); this is the "let the loop retry cleanly" its comment promised, which
#: until now nothing did -- one dropped connection ended the whole turn.
MIDSTREAM_RETRIES = 2

#: How many times in a row a turn goes on after a reply was cut off by the response
#: limit before it made any tool call. Enough for a model to recover from one
#: over-long plan once it is told; few enough that one which can never fit its answer
#: does not spin. Counted from zero again after any reply that finishes.
CUT_OFF_CONTINUES = 2

#: A session's warm-up slower than this says which step took the time.
SLOW_WARM_SECONDS = 3.0
#: How long a prompt waits for the session to get ready before it goes ahead without
#: what is missing. A first prompt once waited forever behind a repo map of a folder
#: full of other people's projects.
READY_DEADLINE = 20.0


@dataclass(slots=True)
class TurnStats:
    iterations: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0
    extensions: int = 0
    # Overflow recovery is attempted once per turn: the endpoint refused a request the
    # local count said would fit, history was compacted or trimmed, and the request
    # was sent again. A second refusal in the same turn is surfaced, not retried.
    overflow_recovered: bool = False
    #: A refusal was answered by asking for the reserve instead of the free room.
    room_shrunk: bool = False
    # Whether the current sample has yielded anything. Recovery never happens after
    # output started: splicing a second attempt onto delivered text is the bug the
    # retry policy's factory signature exists to prevent.
    output_started: bool = False
    # Samples restarted this turn because the stream died after output began
    # (`MIDSTREAM_RETRIES`). Nothing from a dead sample is kept -- the completion never
    # arrived, so no message was stored and no tool ran -- so the retry starts clean.
    midstream_retries: int = 0
    # Consecutive rounds that issued exactly one batchable call. Across every archived
    # session 67% of tool-issuing rounds carried a single call; in the one that hit the
    # iteration ceiling six times it was 83%, with `max_parallel_tools` sitting at 4.
    solo_rounds: int = 0
    # Read/search/list calls since the turn last delegated or landed an edit. Feeds
    # the survey advisory in notes.render: 8 of 15 read-heavy archived sessions never
    # delegated once (worst: 179 inline reads), and the reads that precede an edit are
    # the legitimate kind -- hence the reset on progress, not just on delegation.
    undelegated_reads: int = 0
    checkpoint: Checkpoint | None = None
    prompt: str = ""
    files_changed: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)

    @property
    def duration_ms(self) -> float:
        return (time.monotonic() - self.started) * 1000


@dataclass
class AgentLoop:
    """Runs turns for one session."""

    store: SessionStore
    registry: ToolRegistry
    providers: ProviderRegistry
    context_builder: ContextBuilder
    tool_context: ToolContext
    compaction: CompactionEngine | None = None
    checkpointer: GitCheckpointer | None = None
    model_ref: str | None = None
    #: Which role's fallback chain this loop fails over along. A subagent whose endpoint
    #: dies should land on a box other than the orchestrator's, and that is decided here
    #: -- `chain_for` reads the role back off the resolution.
    role: str = "main"
    #: `security.redact_tool_results`. Ramp's own configured keys are masked even when
    #: this is off; the switch covers the shape-based rules only.
    redact_results: bool = True
    max_iterations: int = 50
    max_extensions: int = 2
    auto_extend: bool = True
    reasoning: Reasoning = Reasoning.HYBRID
    #: How hard to think when thinking. Sent as a chat-template variable.
    effort: Effort = Effort.DEFAULT
    #: Ceiling on one response, reasoning included, and the room the budget sets aside
    #: for it. The two must agree or the accounting is fiction. 0 derives it from the
    #: endpoint's window, which is the only way one setting can serve a 65k box and a
    #: 262k one.
    max_response_tokens: int = 0
    #: Share of the budget past which old tool output is sent as a stub. Below the
    #: compaction threshold, so a session sheds bulk before it has to summarise.
    demote_threshold: float = 0.6
    demote_min_chars: int = 2_000
    demote_min_reclaim_tokens: int = 2_000
    #: Run once, before this loop's first request. Two jobs at one moment: let a
    #: background MCP connect land (the tool array is part of the cached prompt prefix)
    #: and report what this session can actually reach. Returns the line to publish and
    #: its level, or None when there is nothing to say. Wired at the composition root.
    preflight: Callable[[], Awaitable[tuple[str, str] | None]] | None = None
    #: Messages for the model that arrived while it was busy -- background subagent
    #: results and what the user typed mid-turn (`agent/tasks.Inbox`). Drained at the
    #: top of each iteration, the one point where no tool call is half-recorded.
    inbox: Any = None
    #: With nobody watching, a turn waits for its background subagents before it ends,
    #: so their results are not lost with the process and `--json` stays one run.
    await_background: bool = False
    #: What the last request actually carried, for the durable record.
    _last_facts: dict[str, str] = field(default_factory=dict, init=False)
    #: The `max_tokens` the last request asked for, so a cut-off can name its limit.
    _last_max_tokens: int = field(default=0, init=False, repr=False)
    #: Warm the server's prompt-prefix cache when the session opens: `auto` on local
    #: endpoints only (a hosted call costs money), `on` everywhere, `off`.
    prewarm: str = "off"
    #: The session's warm-up (`warm_up`), started once and awaited by the first turn.
    _warm: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    #: The prefix-cache warm-up, apart from `_warm`: no prompt waits for it, and one
    #: that arrives while it runs cancels it (`_get_ready`).
    _prewarm_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    #: The warm-up stages running now, for saying which one a prompt gave up on.
    _running: set[str] = field(default_factory=set, init=False, repr=False)
    _preflown: bool = field(default=False, init=False, repr=False)
    #: Model refs whose window has been reported to the user in this session.
    _windows_announced: set[str] = field(default_factory=set, init=False, repr=False)
    #: The tool-set digest of the previous request, to notice when the cached
    #: prompt prefix ends. Per loop, so it resets with the session.
    _last_tools_digest: str | None = field(default=None, init=False)
    #: Budget use at the last stubbing pass. The transcript must grow past this
    #: before another pass may break the cached prefix again.
    _demote_rearm: int = field(default=0, init=False)
    #: The provider's own count of a prefix of this conversation, from the last
    #: completion. Dropped by `measure` the moment the prefix stops matching.
    _anchor: budgeting.Anchor | None = field(default=None, init=False)
    #: Set when a tool call in the last round failed; read once by the next sample.
    _recovering: bool = field(default=False, init=False, repr=False)
    #: Resolved paths tools vouched for via `ToolResult.images` -- see `_vouched_images`.
    _image_vouches: set[str] = field(default_factory=set, init=False, repr=False)
    #: The approved plan, injected as a per-turn note while its seeded task list is
    #: unfinished. Set by `agent/plan.land`, restored on resume from the plans table,
    #: cleared here the moment the list completes.
    active_plan: str | None = field(default=None, init=False, repr=False)
    #: The plans-table row backing `active_plan`, so completion can mark it done.
    active_plan_id: int = field(default=0, init=False, repr=False)
    #: `session_start` fires on this loop's first turn; the loop is per session.
    _hooks_started: bool = field(default=False, init=False, repr=False)
    max_parallel_tools: int = 4
    #: Run lengths that earn a reminder, ascending. Escalating rather than a single
    #: number: a model that ignored the short nudge needs the specifics.
    doom_thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS
    doom_window: int = 8
    #: A detector shared across turns, set for the length of a goal or `--until` run
    #: (`persistent_doom`). None: each turn gets its own, as an interactive session
    #: wants -- the user's next message is a new subject.
    doom: DoomLoopDetector | None = None

    async def recover(self, session_id: str) -> list[str]:
        """Report tool calls interrupted by a crash, and settle them.

        Called when a session is resumed. Interrupted calls are *not* re-executed:
        a half-finished write or shell command may have had real effects, and blindly
        replaying it could double them. They are surfaced so the model can decide.
        """
        pending = await self.store.pending_entries(session_id)
        if not pending:
            return []

        descriptions: list[str] = []
        for entry in pending:
            if entry.kind.value == "tool_call":
                name = entry.payload.get("name", "?")
                descriptions.append(f"{name}({_short_args(entry.payload.get('arguments'))})")
            else:
                text = str(entry.payload.get("text", ""))[:80]
                descriptions.append(f"prompt: {text}")

        await self.store.abandon_entries([e.id for e in pending])
        log.warning("recovered %d interrupted inbox entries", len(descriptions))
        calls = [
            d for e, d in zip(pending, descriptions, strict=True) if e.kind.value == "tool_call"
        ]
        if calls:
            await self.store.add_message(session_id, notes.interrupted_message(calls))
        return descriptions

    async def _preflight(self, actor: SessionActor) -> None:
        """Settle what the first request will carry, and say what it can reach.

        Once per loop: the MCP wait is bounded, and paying its timeout on every turn
        would add it to each one. The readiness line is published rather than logged
        because the log is where three dead providers hid for a fortnight.
        """
        if self.preflight is None or self._preflown:
            return
        self._preflown = True
        note = await self.preflight()
        if note is None:
            return
        text, level = note
        await actor.publish(ev.StatusEvent(text, level))

    def warm_up(self, actor: SessionActor) -> asyncio.Task[None]:
        """Get the session ready now, rather than on the first prompt.

        Everything the first turn used to do before its first request -- the MCP wait,
        probing every provider, resolving the model, building the system prompt --
        depends on nothing the user types, and ran sequentially inside that turn while
        the screen looked idle. Started when the session opens, the first prompt waits
        only for what is left. Idempotent: one task, awaited by whoever needs it.
        """
        if self._warm is None:
            self._warm = asyncio.create_task(
                self._warm_up(actor), name=f"warm-up-{actor.session_id}"
            )
        return self._warm

    async def _warm_up(self, actor: SessionActor) -> None:
        session_id = actor.session_id
        started = time.monotonic()
        stages: dict[str, float] = {}

        async def timed(stage: str, work: Awaitable[Any]) -> Any:
            begun = time.monotonic()
            self._running.add(stage)
            try:
                return await work
            finally:
                self._running.discard(stage)
                stages[stage] = stages.get(stage, 0.0) + time.monotonic() - begun

        try:
            await actor.publish(ev.SessionPreparing(session_id, "checking models"))
            # In parallel: the model checks (MCP wait, every provider probed, roles
            # repaired) and the project read (snapshot, repo map) need nothing from
            # each other. Resolve waits for the first, because role repair can move it.
            await asyncio.gather(
                timed("checking models", self._preflight(actor)),
                timed("reading the project", self.context_builder.prepare()),
            )
            resolved = await timed(
                "checking models", self.providers.resolve(self.model_ref, role=self.role)
            )
            for text, level in self._window_warnings(resolved):
                await actor.publish(ev.StatusEvent(text, level))
            self.context_builder.served_model = resolved.ref
            self.context_builder.served_endpoint = resolved.endpoint.url
            system = await timed("reading the project", self.context_builder.build())
            if self._should_prewarm(resolved):
                # Its own task: the session is ready now, and a prompt must not queue
                # behind an optimisation on a server that may be busy or stuck.
                self._prewarm_task = asyncio.create_task(
                    self._warm_prefix(actor, resolved, system, started, stages),
                    name=f"prewarm-{session_id}",
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The first turn meets the same failure on its own path, with the error
            # handling that path has; warming up must never be the thing that breaks.
            log.info("warm-up stopped early: %s", exc)
        await self._say_ready(actor, started, stages)

    async def _warm_prefix(
        self,
        actor: SessionActor,
        resolved: ResolvedModel,
        system: str,
        started: float,
        stages: dict[str, float],
    ) -> None:
        session_id = actor.session_id
        begun = time.monotonic()
        try:
            await actor.publish(ev.SessionPreparing(session_id, "warming the model"))
            await self._prewarm(session_id, resolved, system)
        except asyncio.CancelledError:
            # A prompt arrived first and sends the same prefix itself.
            log.info("prewarm cancelled after %.1fs: a prompt arrived", time.monotonic() - begun)
            raise
        except Exception as exc:
            log.info("prewarm stopped early: %s", exc)
        stages["warming the model"] = time.monotonic() - begun
        await self._say_ready(actor, started, stages)

    async def _say_ready(
        self, actor: SessionActor, started: float, stages: dict[str, float]
    ) -> None:
        total = time.monotonic() - started
        summary = ", ".join(f"{name} {seconds:.1f}s" for name, seconds in stages.items())
        log.info("session ready in %.1fs (%s)", total, summary or "nothing to do")
        with contextlib.suppress(Exception):
            if total >= SLOW_WARM_SECONDS and stages:
                slowest = max(stages, key=lambda name: stages[name])
                await actor.publish(ev.StatusEvent(
                    f"ready in {total:.1f}s -- most of it {slowest} ({stages[slowest]:.1f}s); "
                    "`waive doctor` shows which provider is slow to answer",
                    "info",
                ))
            await actor.publish(ev.SessionPreparing(actor.session_id, "", round(total, 2)))

    async def _get_ready(self, actor: SessionActor) -> None:
        """What a turn waits for before its first request: the warm-up, but bounded.

        Never the prefix warm-up -- one still running is cancelled, since the turn's own
        request carries the same prefix. Past `READY_DEADLINE` the turn goes ahead
        without whatever is missing, and says which step it was: the model checks run
        again inside the turn, and the prompt is built without the repo map.
        """
        warm = self._warm
        if warm is not None and not warm.done():
            # `wait`, not `wait_for`: neither the deadline nor cancelling this turn may
            # cancel the warm-up, which keeps going for the turns after.
            done, _pending = await asyncio.wait({warm}, timeout=READY_DEADLINE)
            if not done:
                missing = " and ".join(sorted(self._running)) or "getting ready"
                log.warning("a prompt waited %.0fs on %s; going ahead", READY_DEADLINE, missing)
                self.context_builder.go_without_map()
                await actor.publish(ev.StatusEvent(
                    f"still {missing} after {READY_DEADLINE:.0f}s -- going ahead without it",
                    "warning",
                ))
        prewarm = self._prewarm_task
        if prewarm is not None and not prewarm.done():
            prewarm.cancel()

    async def rewarm(self, session_id: str) -> None:
        """Warm the prefix again while idle: servers evict prefixes nobody is using.
        Only once the session's own warm-up is done, and never raises. Runs as
        `_prewarm_task`, so a prompt that arrives meanwhile cancels it (`_get_ready`)."""
        if self._warm is None or not self._warm.done() or not self.context_builder.is_frozen:
            return
        if self._prewarm_task is not None and not self._prewarm_task.done():
            return
        try:
            resolved = await self.providers.resolve(self.model_ref, role=self.role)
            if not self._should_prewarm(resolved):
                return
            task = asyncio.create_task(
                self._prewarm(session_id, resolved, await self.context_builder.build()),
                name=f"rewarm-{session_id}",
            )
            self._prewarm_task = task
            await asyncio.wait({task})  # a turn cancelling it is not our cancellation
        except Exception as exc:
            log.debug("re-warm skipped: %s", exc)

    def _should_prewarm(self, resolved: ResolvedModel) -> bool:
        if self.prewarm == "on":
            return True
        if self.prewarm != "auto":
            return False
        from ramp.provider.hosts import is_local_address

        return is_local_address(resolved.endpoint.url)

    async def _prewarm(self, session_id: str, resolved: ResolvedModel, system: str) -> None:
        """Have the server cache the prompt's prefix before the first prompt arrives.

        The first real request opens with the same system prompt and tool schemas --
        10-20k tokens -- and a server with prefix caching (vLLM's default, llama.cpp's
        `cache_prompt`) prefills them once and keeps them. Sent the way `_sample` sends,
        thinking settings included, so the prefix is byte-identical; one token asked
        for, nothing stored in the conversation, one usage row as role `prewarm`.
        """
        schemas = self.registry.schemas(self.tool_context)
        thinking = wants_thinking(self.reasoning, Step.OPENING)
        request = ChatRequest(
            model=resolved.model_id,
            messages=to_openai_messages([Message(role=Role.USER, content=".")], system),
            tools=schemas or None,
            max_tokens=1,
            extra=dict(thinking_kwargs(thinking, self.effort)),
            session_id=session_id,
        )
        started = time.monotonic()
        try:
            async for event in self.providers.stream(request, resolved):
                if isinstance(event, CompletionDone):
                    await self._record_usage(
                        session_id, resolved, event.completion, started, role="prewarm"
                    )
        except LLMError as exc:
            log.info("prewarm skipped: %s", exc)

    async def run_turn(self, actor: SessionActor, prompt: str) -> None:
        """Execute one user turn to completion."""
        await self._get_ready(actor)
        await self._preflight(actor)
        session_id = actor.session_id
        stats = TurnStats(prompt=prompt[:200])
        cancel = actor.cancel_token
        if self.doom is not None:
            doom = self.doom
            doom.new_turn()
        else:
            doom = DoomLoopDetector(thresholds=self.doom_thresholds, window=self.doom_window)

        async with telemetry.span("turn", session=session_id) as turn_span:
            hooks = self.tool_context.hooks
            if hooks is not None:
                if not self._hooks_started:
                    self._hooks_started = True
                    await self._lifecycle_hook(actor, HookEvent.SESSION_START, session_id)
                outcome = await self._lifecycle_hook(
                    actor, HookEvent.USER_PROMPT, session_id, prompt=prompt
                )
                if outcome is not None and outcome.blocked:
                    # Nothing stored: the turn never started, and the transcript should
                    # not hold a prompt the model never saw.
                    await actor.publish(
                        ev.TurnComplete(session_id=session_id, text=outcome.reason, iterations=0)
                    )
                    return
                if outcome is not None and outcome.context:
                    prompt = f"{prompt}\n\n[user_prompt hook context]\n{outcome.context}"

            entry_id = await self.store.admit_prompt(session_id, prompt)
            await self.store.add_message(session_id, Message(role=Role.USER, content=prompt))

            try:
                complete = await self._run(actor, prompt, stats, doom, cancel)
                complete = await self._until_hooks_accept(actor, complete, stats, doom, cancel)
            except Cancelled:
                turn_span.set(outcome="cancelled", iterations=stats.iterations)
                # The reason, not just the fact: "cancelled by user (esc)" tells a later
                # reader of the record whether a stop was a key or something else.
                reason = getattr(actor, "cancel_reason", "") or "cancelled"
                await self.store.complete_entry(entry_id, result=reason)
                await actor.publish(ev.TurnCancelled(session_id, reason))
                return
            except LLMError as exc:
                turn_span.set(outcome="error", iterations=stats.iterations)
                turn_span.fail(exc.kind.value)
                await self.store.complete_entry(entry_id, result=str(exc), failed=True)
                await actor.publish(ev.ErrorEvent(exc, fatal=not exc.is_retryable))
                return
            except Exception as exc:
                # A bug in the harness -- the store, compaction, the context builder.
                # The actor reports it, but nobody settled the prompt row, so every
                # later resume found it `pending` and replayed a turn that had died.
                turn_span.set(outcome="error", iterations=stats.iterations)
                turn_span.fail(type(exc).__name__)
                with contextlib.suppress(Exception):
                    await self.store.complete_entry(
                        entry_id, result=f"{type(exc).__name__}: {exc}", failed=True
                    )
                raise
            finally:
                if self.compaction is not None:
                    await self.compaction.cancel_background()

            # Settle the durable row BEFORE the terminal event goes out. The old order
            # let a subagent's drainer see TurnComplete, tear the actor down, and leave
            # the row `pending` forever -- 20 stuck rows and four 10-second stop timeouts
            # in one week's log. The terminal event now means "everything, including the
            # bookkeeping, is done".
            turn_span.set(
                outcome="iteration_limit" if complete.hit_iteration_limit else "ok",
                iterations=complete.iterations,
                prompt_tokens=complete.prompt_tokens,
                completion_tokens=complete.completion_tokens,
                tool_calls=stats.tool_calls,
                files_changed=len(complete.files_changed),
            )
            await self.store.complete_entry(entry_id, result="ok")
            await actor.publish(complete)

    async def _lifecycle_hook(
        self, actor: SessionActor, event: HookEvent, session_id: str, **fields: Any
    ) -> HookOutcome | None:
        """Run a non-tool hook, announce it, and hand back what it said."""
        hooks = self.tool_context.hooks
        if hooks is None or not hooks.for_event(event, ""):
            return None
        outcome = await hooks.run(event, session_id=session_id, **fields)
        telemetry.event("hook", session=session_id, event=event.value, blocked=outcome.blocked)
        await actor.publish(
            ev.HookFiredEvent(
                event=event.value, tool_name="", blocked=outcome.blocked, output=outcome.output
            )
        )
        return outcome

    async def _until_hooks_accept(
        self,
        actor: SessionActor,
        complete: ev.TurnComplete,
        stats: TurnStats,
        doom: DoomLoopDetector,
        cancel: asyncio.Event,
    ) -> ev.TurnComplete:
        """A `turn_complete` hook that exits 2 sends the model back with its reason.

        "Do not stop until the tests pass" is the use. The reason becomes a user
        message in ramp's voice, the loop runs again, and the hook is asked again.
        Bounded by the iteration limit like every other loop: a turn that hit it is
        final whatever the hook says, or the hook and the model would trade the same
        failure forever.
        """
        while True:
            outcome = await self._lifecycle_hook(
                actor,
                HookEvent.TURN_COMPLETE,
                complete.session_id,
                text=complete.text,
                iterations=complete.iterations,
                files_changed=list(complete.files_changed),
                hit_iteration_limit=complete.hit_iteration_limit,
            )
            if outcome is None or not outcome.blocked or complete.hit_iteration_limit:
                return complete
            follow_up = f"[turn_complete hook]\n{outcome.reason}"
            # Announced, or the two attempts' text runs together in the transcript.
            await actor.publish(
                ev.StatusEvent(f"{_clock()} · a turn_complete hook sent the model back", "warning")
            )
            await self.store.add_message(
                complete.session_id, Message(role=Role.USER, content=follow_up, synthetic=True)
            )
            complete = await self._run(actor, follow_up, stats, doom, cancel)

    async def _run(
        self,
        actor: SessionActor,
        prompt: str,
        stats: TurnStats,
        doom: DoomLoopDetector,
        cancel: asyncio.Event,
    ) -> ev.TurnComplete:
        session_id = actor.session_id
        resolved = await self.providers.resolve(self.model_ref, role=self.role)
        for text, level in self._window_warnings(resolved):
            await actor.publish(ev.StatusEvent(text, level))
        # Before the build, which freezes on its first call. What the ref resolved to is
        # only known here, and it is the same for every later turn of the session.
        self.context_builder.served_model = resolved.ref
        self.context_builder.served_endpoint = resolved.endpoint.url
        system = await self.context_builder.build(prompt)

        final_text = ""
        usage: Budget | None = None
        hit_limit = False

        # A per-turn budget, not the configured ceiling. Extensions raise this one and
        # it dies with the turn; writing `self.max_iterations` would leak the extension
        # into every later turn of the session.
        budget = self.max_iterations
        # Replies cut off before any tool call, in a row (`CUT_OFF_CONTINUES`).
        cut_offs = 0
        # The first sample of a turn has to understand the request; after that it is
        # executing a plan, until something fails.
        step = Step.OPENING
        # So a long-running tool can watch it. `delegate` blocks the actor for as long as
        # its subagents run, which used to make ctrl-c a no-op for that whole window.
        self.tool_context.cancel = cancel

        while True:
            if stats.iterations >= budget:
                if not self._may_extend(stats):
                    hit_limit = True
                    final_text = (
                        f"Stopped after {stats.iterations} iterations without finishing "
                        f"at {_clock()}. "
                        "Ask me to continue if this was close, narrow the task, or "
                        "rerun with --extend to allow more."
                    )
                    # As STATUS, not just as the turn's text. A turn's text reaches the
                    # user as streamed deltas, and this sentence is composed here -- it
                    # has no deltas, headless never prints `TurnComplete.text`, and the
                    # summary line says only "50 steps · 1209.3s". Live on 2026-09-14 a
                    # run was cut off mid-repair and the user had no way to know: the
                    # explanation was written and dropped.
                    await actor.publish(ev.StatusEvent(final_text, "warning"))
                    # And durably, so the ceiling can be counted later. See
                    # `notes.ceiling_notice`: this was recorded nowhere at all.
                    await self.store.add_message(
                        session_id, notes.ceiling_notice(stats.iterations)
                    )
                    break
                # Silently. The model is never told a ceiling exists: told it had ten
                # rounds left, it stopped working and spent them tidying up instead.
                # The user sees this line; the model sees nothing.
                budget += self.max_iterations
                stats.extensions += 1
                await actor.publish(
                    ev.StatusEvent(
                        f"{_clock()} · {stats.iterations} iterations in; continuing",
                        "warning",
                    )
                )

            _check_cancel(cancel)
            stats.iterations += 1

            await self._drain_inbox(actor, session_id)
            history = await self.store.get_messages(session_id)
            # Rendered before measuring, not at the send site. The note is part of the
            # request -- a task list plus batching advice is a few hundred tokens -- so
            # costing the request without it under-reports every turn that carries one.
            self._retire_plan_if_done()
            note = notes.render(
                self.tool_context.todos,
                solo_rounds=stats.solo_rounds,
                undelegated_reads=stats.undelegated_reads,
                plan=self.active_plan,
            )
            usage = await self._measure(history, system, resolved, note=note)
            if not resolved.context_window_measured and resolved.endpoint.known_window(
                resolved.model_id
            ):
                # The turn began on a guessed window, and measuring just now stated the
                # real one (`/tokenize` carries `max_model_len`). Every threshold below
                # is a fraction of the window, so deciding them against the guess is
                # how a 1,048,576-token box compacted at 8,192.
                resolved = await self.providers.refresh(resolved)
                await actor.publish(ev.StatusEvent(
                    f"{resolved.ref}: the server states its window; now budgeting "
                    f"{resolved.context_window:,} tokens",
                    "info",
                ))
                usage = await self._measure(history, system, resolved, note=note)

            # Shed bulk before summarising. A stub keeps what the call was and names
            # the way back to the full text; compaction is the heavier instrument and
            # runs above it.
            if await self._maybe_demote(session_id, history, usage):
                history = await self.store.get_messages(session_id)
                usage = await self._measure(history, system, resolved, note=note)

            if await self._maybe_compact(actor, session_id, history, usage):
                history = await self.store.get_messages(session_id)
                usage = await self._measure(history, system, resolved, note=note)
            elif self.compaction is not None:
                self.compaction.schedule_prefix_summary(history, usage)

            # Last resort. Compaction can fail, or succeed and still not free enough;
            # either way, sending a request already known not to fit buys a round-trip
            # to be told so, and the loop then treats that error as a step to recover
            # from. Dropping the oldest messages is lossy and says so out loud.
            if not usage.fits():
                history, usage, _dropped = await self._trim_persisted(
                    actor, session_id, history, usage, system, resolved, note
                )

            await actor.publish(
                ev.TurnStart(session_id, stats.iterations, resolved.ref)
            )

            completion, history, usage = await self._sample_recovering(
                actor, session_id, resolved, system, history, usage, cancel, stats, note, step
            )
            # The next request is routine unless something below says otherwise.
            step = Step.ROUTINE

            assistant = Message(
                role=Role.ASSISTANT,
                content=completion.text,
                reasoning=completion.reasoning,
                # Who answered, not who was asked. After a failover these differ, and
                # a session with a dead primary once recorded every reply under the
                # primary's name while a fallback did all the work.
                model=completion.served_by or resolved.ref,
                tool_calls=[
                    ToolCallRecord(id=c.id, name=c.name, arguments=c.raw_arguments)
                    for c in completion.tool_calls
                ],
                tokens=completion.usage.completion_tokens if completion.usage else None,
                provider_state=dict(completion.provider_state),
            )
            stored = await self.store.add_message(session_id, assistant)
            # What produced this reply, for the facts the message cannot carry. The tool
            # set is not stable within a session -- service probes expire and permission
            # policy is live -- so a digest is the only way to see it change.
            if stored.id is not None:
                await self.store.record_request_facts(
                    stored.id,
                    self._last_facts,
                )

            if not completion.truncated:
                cut_offs = 0
            if not completion.tool_calls:
                if completion.truncated and cut_offs < CUT_OFF_CONTINUES:
                    # Not the end of the turn: the model ran out of room before it did
                    # anything, and it is the one party that does not know. Tell it,
                    # and let it try again in smaller steps.
                    cut_offs += 1
                    await self.store.add_message(
                        session_id, notes.cut_off_message(self._last_max_tokens)
                    )
                    await actor.publish(
                        ev.StatusEvent(
                            f"{_clock()} · the reply was cut off by the token limit; "
                            "asking for smaller steps",
                            "warning",
                        )
                    )
                    continue
                if await self._more_to_say(actor, cancel):
                    # Something arrived while it was answering -- a background result or
                    # a message from the user. Ending here would leave it unread until
                    # the next prompt; it is drained at the top of the next iteration.
                    continue
                final_text = completion.text
                if completion.truncated:
                    # Same shape as the ceiling above: the model's words arrived as
                    # deltas, this note did not, so appending it to the turn's text puts
                    # it somewhere no renderer looks.
                    final_text += "\n\n[response was cut off by the token limit]"
                    await actor.publish(
                        ev.StatusEvent(
                            "the response was cut off by the token limit; "
                            "raise model.max_response_tokens or ask for less at once",
                            "warning",
                        )
                    )
                break

            stop_text = await self._execute_calls(
                actor, session_id, completion.tool_calls, doom, cancel, stats
            )
            if stop_text is not None:
                final_text = stop_text
                break

            if self._recovering:
                step = Step.RECOVERING

        return ev.TurnComplete(
            session_id=session_id,
            text=final_text,
            iterations=stats.iterations,
            prompt_tokens=stats.prompt_tokens,
            completion_tokens=stats.completion_tokens,
            duration_ms=stats.duration_ms,
            context_used=usage.used if usage else 0,
            context_window=resolved.context_window,
            context_measured=usage.measured if usage else False,
            files_changed=list(stats.files_changed),
            hit_iteration_limit=hit_limit,
        )

    async def _trim_persisted(
        self,
        actor: SessionActor,
        session_id: str,
        history: list[Message],
        usage: Budget,
        system: str,
        resolved: ResolvedModel,
        note: str,
    ) -> tuple[list[Message], Budget, list[Message]]:
        """Drop the oldest messages until ``usage`` fits, and make it stick.

        Persisted, marker-first (mirrors compaction's summary-then-hide ordering: a
        crash between the two leaves a harmless duplicate marker, never
        silently-vanished rows). Without persistence the SAME rows were re-dropped
        every iteration while the model was told nothing -- observed climbing
        102%..123% on a subagent that also had no compaction engine.
        """
        history, dropped = budgeting.trim_to_fit(history, usage)
        if not dropped:
            return history, usage, []
        notice = budgeting.trim_notice(len(dropped))
        stored_notice = await self.store.add_message(session_id, notice)
        dropped_ids = [m.id for m in dropped if m.id is not None]
        await self.store.hide_messages(dropped_ids)
        await self.store.flag_messages(dropped_ids, TRIMMED_FLAG)
        history = [*history, stored_notice] if stored_notice else history
        await actor.publish(
            ev.StatusEvent(
                f"context full -- dropped {len(dropped)} old message(s) to fit", "warning"
            )
        )
        usage = await self._measure(history, system, resolved, note=note)
        return history, usage, dropped

    async def _sample_recovering(
        self,
        actor: SessionActor,
        session_id: str,
        resolved: ResolvedModel,
        system: str,
        history: list[Message],
        usage: Budget,
        cancel: asyncio.Event,
        stats: TurnStats,
        note: str,
        step: Step,
    ) -> tuple[Completion, list[Message], Budget]:
        """Sample, and if the endpoint refuses the prompt as too long, make room and
        try exactly once more.

        The local count said the request fit and the server said it did not, so the
        count is wrong by an unknown amount. Compaction frees the most; when there is
        no engine, or it freed nothing, the budget is marked over by the server's own
        numbers and the oldest messages are trimmed. Never after output has started,
        never twice in a turn. Modelled on pi's one-shot overflow recovery.
        """
        try:
            return await self._sample_resuming(actor, resolved, system, history, cancel, stats, note, step, usage), history, usage
        except LLMError as exc:
            if (
                exc.kind is not LLMErrorKind.CONTEXT_OVERFLOW
                or stats.overflow_recovered
                or stats.output_started
            ):
                raise
            # The prompt may fit and the reply size not: a server checks prompt plus
            # `max_tokens` against its window, and the room is computed from a count
            # that can run low. When the refusal's own numbers say the prompt fits with
            # the reserve beside it, asking for the reserve costs nothing; compacting
            # costs the conversation. So that first, once. Without those numbers there
            # is no telling which half overflowed, and compaction stays the answer.
            window = stated_window(str(exc))
            prompt = stated_prompt(str(exc))
            if (
                not stats.room_shrunk
                and self._last_max_tokens > usage.reserve
                and window is not None
                and prompt is not None
                and prompt + usage.reserve <= window
            ):
                stats.room_shrunk = True
                await actor.publish(
                    ev.StatusEvent(
                        "the endpoint refused the reply size; retrying with a smaller one",
                        "warning",
                    )
                )
                try:
                    return await self._sample(
                        actor, resolved, system, history, cancel, stats, note=note, step=step
                    ), history, usage
                except LLMError as again:
                    if again.kind is not LLMErrorKind.CONTEXT_OVERFLOW or stats.output_started:
                        raise
                    exc = again
            stats.overflow_recovered = True
            await actor.publish(
                ev.StatusEvent(
                    "the endpoint reported a context overflow; compacting and retrying once",
                    "warning",
                )
            )
            history, usage, freed = await self._recover_overflow(
                actor, session_id, history, usage, system, resolved, note, exc
            )
            if not freed:
                raise
        completion = await self._sample(
            actor, resolved, system, history, cancel, stats, note=note, step=step, usage=usage
        )
        return completion, history, usage

    async def _sample_resuming(
        self,
        actor: SessionActor,
        resolved: ResolvedModel,
        system: str,
        history: list[Message],
        cancel: asyncio.Event,
        stats: TurnStats,
        note: str,
        step: Step,
        usage: Budget | None = None,
    ) -> Completion:
        """`_sample`, resampled when a retryable error kills the stream after output
        started. Before output, the fallback chain already retries and fails over."""
        while True:
            try:
                return await self._sample(
                    actor, resolved, system, history, cancel, stats, note=note, step=step, usage=usage
                )
            except LLMError as exc:
                if not (
                    stats.output_started
                    and exc.is_retryable
                    and exc.kind is not LLMErrorKind.CONTEXT_OVERFLOW
                    and stats.midstream_retries < MIDSTREAM_RETRIES
                ):
                    raise
                stats.midstream_retries += 1
                await actor.publish(
                    ev.StatusEvent(
                        f"the model's stream failed mid-answer ({exc.kind.value}); the partial "
                        f"answer is discarded and the request sent again "
                        f"({stats.midstream_retries}/{MIDSTREAM_RETRIES})",
                        "warning",
                    )
                )
                # A short pause, cancellable: a box that just dropped a connection is
                # often mid-restart.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(cancel.wait(), timeout=float(stats.midstream_retries))
                _check_cancel(cancel)

    async def _recover_overflow(
        self,
        actor: SessionActor,
        session_id: str,
        history: list[Message],
        usage: Budget,
        system: str,
        resolved: ResolvedModel,
        note: str,
        error: LLMError,
    ) -> tuple[list[Message], Budget, bool]:
        """Free room after a refused request: compact, else trim. Returns whether
        anything was freed -- retrying with nothing freed reproduces the failure."""
        if self.compaction is not None:
            try:
                performed = await self._maybe_compact(
                    actor, session_id, history, usage, trigger=CompactionTrigger.OVERFLOW
                )
            except Exception as exc:  # the summariser itself can fail; trimming remains
                log.warning("compaction after an overflow failed: %s", exc)
                performed = False
            if performed:
                history = await self.store.get_messages(session_id)
                usage = await self._measure(history, system, resolved, note=note)
                return history, usage, True
        over = usage.assume_over(budgeting.overflow_shortfall(error.detail, usage.used))
        history, usage, dropped = await self._trim_persisted(
            actor, session_id, history, over, system, resolved, note
        )
        return history, usage, bool(dropped)

    # --- sampling ------------------------------------------------------------------

    @property
    def _vouched_images(self) -> frozenset[str]:
        """Paths tools have vouched for via `ToolResult.images` this loop.

        Collected in `_record_tool_message`, resolved so the comparison in
        `images._eligible` cannot be defeated by a relative spelling. Loop-lifetime,
        not persisted: on a fresh session the vouching tool call happens again if the
        model wants the picture again -- and `attach` only looks at the current turn
        anyway.
        """
        return frozenset(self._image_vouches)

    def _image_roots(self) -> list[Path]:
        """Directories whose image markers a *tool* is allowed to attach.

        Only ramp's own screenshot directory. Everything else a tool returns is content
        it read from somewhere -- and a file containing a marker line would otherwise
        make ramp fetch that path and send it to the endpoint for whoever wrote the file.
        """
        browser = getattr(self.tool_context, "browser", None)
        directory = getattr(browser, "screenshot_dir", None)
        return [directory] if directory is not None else []

    async def _sample(
        self,
        actor: SessionActor,
        resolved: ResolvedModel,
        system: str,
        history: list[Message],
        cancel: asyncio.Event,
        stats: TurnStats,
        note: str = "",
        with_tools: bool = True,
        step: Step = Step.ROUTINE,
        usage: Budget | None = None,
    ) -> Completion:
        # Images are carried through the store as marker lines and become real content
        # parts here, at the last possible moment. Doing it earlier would put a list in a
        # TEXT column and a base64 blob in the full-text index.
        messages, images = attach_images(
            to_openai_messages(history, system),
            trusted_roots=self._image_roots(),
            trusted_paths=self._vouched_images,
        )
        # After attachment, never before: `attach` treats the last user message as the
        # start of the current turn, so a note added first would move that boundary past
        # this turn's own screenshots and silently drop them.
        messages = notes.append(messages, note)

        # A reasoning model shown a picture spends its entire budget thinking and
        # returns `content: null` -- the same trap that made the next-prompt suggestion
        # silently produce nothing. Looking at an image is perception, not deliberation,
        # so a vision turn is never allowed to think whatever the mode says.
        thinking = wants_thinking(self.reasoning, step) and not images
        extra: dict[str, Any] = dict(thinking_kwargs(thinking, self.effort))
        schemas = self.registry.schemas(self.tool_context) if with_tools else None

        # Recorded here rather than re-derived by the caller: `step` has been advanced
        # by then, and a vision turn overrides the mode, so anything reconstructed
        # outside this function would sometimes be wrong.
        digest = schema_digest(schemas)
        # A changed tool set invalidates the provider's cached prefix: the array is
        # cached as one Anthropic breakpoint and is part of the byte prefix a local
        # server reuses. It changes legitimately -- plan mode withholds the mutating
        # tools, `ask_user` needs a wired handler -- but it changed mid-session in 31
        # of 167 recorded sessions and nothing said so. Said once, at the transition.
        if self._last_tools_digest is not None and digest != self._last_tools_digest:
            log.info(
                "tool set changed mid-session (%s -> %s); the cached prompt prefix "
                "ends here and is rebuilt on this request",
                self._last_tools_digest, digest,
            )
        self._last_tools_digest = digest
        self._last_facts = {
            "thinking": "on" if thinking else "off",
            "effort": self.effort.value,
            "tools": digest,
        }

        # Always sent: with none, a server applied its own default, the entire remaining
        # window, and at high effort that invited tens of thousands of tokens of reasoning
        # cut off mid-answer. But no longer only the reserve: that held every reply to a
        # quarter of the window however empty the rest was. The room this request leaves,
        # never less than the reserve; a reply that still runs out is told so and goes on
        # (`CUT_OFF_CONTINUES`), which is what bounds runaway reasoning now.
        max_tokens = (
            budgeting.response_room(usage, resolved.max_output, self.max_response_tokens)
            if usage is not None
            else self._response_ceiling(resolved)
        )
        self._last_max_tokens = max_tokens
        request = ChatRequest(
            model=resolved.model_id,
            messages=messages,
            tools=schemas or None,
            max_tokens=max_tokens,
            extra=extra,
            session_id=actor.session_id,
        )

        completion = None
        stats.output_started = False
        started = time.monotonic()
        async for event in _until_cancelled(self.providers.stream(request, resolved), cancel):
            _check_cancel(cancel)

            if isinstance(event, (TextDelta, ReasoningDelta, ToolCallStarted)):
                stats.output_started = True
            if isinstance(event, TextDelta):
                actor.publish_nowait(ev.TextDeltaEvent(event.text))
            elif isinstance(event, ReasoningDelta):
                actor.publish_nowait(ev.ReasoningDeltaEvent(event.text))
            elif isinstance(event, ToolCallStarted):
                # Name only: at stream time the arguments have not finished arriving.
                # A second, detailed one follows from `_run_call` once they have.
                actor.publish_nowait(ev.ToolCallStartEvent(event.id, event.name))
            elif isinstance(event, CompletionDone):
                completion = event.completion

        if completion is None:
            raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "the model returned nothing")

        if completion.usage is not None:
            stats.prompt_tokens = completion.usage.prompt_tokens
            stats.completion_tokens += completion.usage.completion_tokens
            # The provider just counted this exact history. Keep the number, so the
            # next measurement costs the tail that arrives after it instead of posting
            # the whole transcript to /tokenize again -- once per iteration, on a
            # transcript that reached a quarter of a million tokens.
            visible = sum(1 for m in history if not m.hidden)
            self._anchor = budgeting.Anchor(
                tokens=completion.usage.prompt_tokens,
                covers=visible,
                fingerprint=budgeting.fingerprint(history, visible),
            )
        await self._record_usage(actor.session_id, resolved, completion, started)

        return completion

    async def _record_usage(
        self, session_id: str, resolved: ResolvedModel, completion: Completion, started: float,
        *, role: str | None = None,
    ) -> None:
        """One row and one event per completion: who answered, what it cost, how long."""
        served = completion.served_by or resolved.ref
        provider, _, model = served.partition("/")
        usage = completion.usage
        record = UsageRecord(
            session_id=session_id,
            ts=datetime.now(UTC).isoformat(timespec="milliseconds"),
            provider=provider,
            model=model,
            role=role or self.role,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            cache_read_tokens=usage.cache_read_tokens if usage else 0,
            cache_write_tokens=usage.cache_write_tokens if usage else 0,
            reasoning_tokens=usage.reasoning_tokens if usage else 0,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            outcome="ok" if completion.finish_reason != "length" else "truncated",
        )
        await self.store.record_usage(record)
        telemetry.event(
            "usage",
            session=session_id,
            provider=provider,
            model=model,
            role=record.role,
            prompt_tokens=record.prompt_tokens,
            completion_tokens=record.completion_tokens,
            cache_read_tokens=record.cache_read_tokens,
            cache_write_tokens=record.cache_write_tokens,
            reasoning_tokens=record.reasoning_tokens,
            duration_ms=record.duration_ms,
            finish_reason=completion.finish_reason,
        )

    async def _drain_inbox(self, actor: SessionActor, session_id: str) -> None:
        """Store what arrived while the model was busy, ahead of the next request."""
        if self.inbox is None or not len(self.inbox):
            return
        for item in self.inbox.take():
            try:
                message = item.message if item.message is not None else await item.resolve()
            except Exception as exc:
                log.exception("could not deliver an inbox item")
                await actor.publish(ev.StatusEvent(f"could not deliver: {exc}", "error"))
                continue
            await self.store.add_message(session_id, message)
            if item.label:
                await actor.publish(ev.StatusEvent(f"{_clock()} · {item.label}", "info"))

    async def _more_to_say(self, actor: SessionActor, cancel: asyncio.Event) -> bool:
        """Whether the turn must go on instead of ending on this answer.

        Yes when the inbox holds something. And, with nobody watching
        (`await_background`), when background subagents are still running or a
        watched process has not fired: the turn waits, so a headless run does not exit
        with their work unread -- or kill a job it was told to see through.
        """
        if self.inbox is not None and len(self.inbox):
            return True
        background = getattr(self.tool_context, "background", None)
        if not self.await_background or background is None:
            return False
        running, watching = background.running, background.watching
        if not running and not watching:
            return False
        waiting_on = [
            f"{len(running)} background subagent(s)" if running else "",
            f"{len(watching)} watched process(es)" if watching else "",
        ]
        await actor.publish(
            ev.StatusEvent(
                f"{_clock()} · waiting for {' and '.join(w for w in waiting_on if w)}", "info"
            )
        )
        waiter = asyncio.ensure_future(background.settle())
        stop = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({waiter, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in (waiter, stop):
                pending.cancel()
            await asyncio.gather(waiter, stop, return_exceptions=True)
        _check_cancel(cancel)
        # Done callbacks run on the next loop pass; let them queue their results.
        await asyncio.sleep(0)
        return self.inbox is not None and bool(len(self.inbox))

    def _response_ceiling(self, resolved: ResolvedModel) -> int:
        """What one response may spend here: the configured number, or a derived one.

        Derived per endpoint rather than fixed, because the same session can fail over
        from a 262,144-token box to a 65,536-token one and a ceiling that fits the first
        leaves no conversation on the second.
        """
        if self.max_response_tokens > 0:
            return self.max_response_tokens
        return budgeting.response_ceiling(resolved.context_window, resolved.max_output)

    def _window_warnings(self, resolved: ResolvedModel) -> list[tuple[str, str]]:
        """What the user should know about this model's window, once per session.

        Both were log lines only, and both change what the agent can do: an unmeasured
        window is a guess the whole budget rests on, and a small one cannot fit a large
        file written in a single reply.
        """
        if resolved.ref in self._windows_announced:
            return []
        self._windows_announced.add(resolved.ref)
        notes: list[tuple[str, str]] = []
        if not resolved.context_window_measured:
            notes.append((
                f"{resolved.ref}: the server does not report its context window, so Waive "
                f"is assuming {resolved.context_window:,} tokens. Set `context_window` on "
                f"provider {resolved.provider!r} to the size the server really loads.",
                "warning",
            ))
        if resolved.window_basis and resolved.advertised_window:
            # Info, not a warning: a box that does not report its cache is ordinary
            # (Ollama, older vLLM). Said once so a reduced window is never silent.
            notes.append((
                f"{resolved.ref}: using {resolved.context_window:,} of its "
                f"{resolved.advertised_window:,}-token window -- {resolved.window_basis}.",
                "info",
            ))
        if self.max_response_tokens <= 0 and budgeting.small_window(resolved.context_window):
            notes.append((
                f"{resolved.ref}: a {resolved.context_window:,}-token window leaves "
                f"{self._response_ceiling(resolved):,} tokens per reply, so a large file "
                "written in one call may be cut off. 65,536 or more works best.",
                "warning",
            ))
        return notes

    async def _maybe_demote(
        self, session_id: str, history: list[Message], usage: Budget
    ) -> bool:
        """Send old tool output as a stub, when that buys enough to be worth it.

        The hysteresis is the whole design. Every rewrite of history ends the
        provider's cached prompt prefix -- the cache holds a byte prefix, and a
        changed message in the middle invalidates everything after it -- so a pass
        that reclaims a little costs more than it returns. Two guards: a pass must
        clear `demote_min_reclaim_tokens`, and after one runs the transcript must grow
        past the trigger again before another may. Between passes the render is
        deterministic, so the prefix is stable and the cache refills.
        """
        threshold = self.demote_threshold
        if threshold <= 0 or not usage.over(threshold):
            return False
        if usage.used <= self._demote_rearm:
            return False
        already = await self.store.stubbed_ids(session_id)
        proposal = demote.plan(
            history, min_chars=self.demote_min_chars, already=already
        )
        reclaimed = int(proposal.reclaimed_chars / ESTIMATE_CHARS_PER_TOKEN)
        if not proposal or reclaimed < self.demote_min_reclaim_tokens:
            # Re-arm anyway: nothing here is worth a cache break, and re-planning the
            # same history every iteration is the waste invariant 15 exists to stop.
            self._demote_rearm = usage.used + self.demote_min_reclaim_tokens
            return False
        await self.store.record_stubs(session_id, proposal.stubs)
        # Require the transcript to regrow roughly what this freed before another
        # pass may break the cache again. Setting the mark at the current size looks
        # right and is not: the next turn's own messages clear it immediately, which
        # a live run showed as five passes of one message each -- a cache break on
        # nearly every request, the exact cost this gate exists to avoid.
        self._demote_rearm = usage.used + max(reclaimed, self.demote_min_reclaim_tokens)
        log.info(
            "sent %d older message(s) as stubs, reclaiming ~%s tokens; the cached "
            "prompt prefix ends here and refills from this request",
            len(proposal.stubs), f"{reclaimed:,}",
        )
        telemetry.event(
            "demote", session=session_id,
            messages=len(proposal.stubs), reclaimed_tokens=reclaimed,
        )
        return True

    async def _measure(
        self,
        history: list[Message],
        system: str,
        resolved: ResolvedModel,
        note: str = "",
    ) -> Budget:
        """Cost the request that is about to be built -- all of it.

        This used to count the system prompt and the messages and stop there. The tool
        schemas ride on every request and measure 5,774 tokens against this tool set;
        omitting them made an 85% threshold fire at an effective 94%, which is how a
        65,536-token endpoint ended up being handed 61,537 tokens of prompt.
        """

        async def counter(text: str) -> int | None:
            return await resolved.endpoint.count_tokens(text, resolved.model_id)

        return await budgeting.measure(
            reserve=self._response_ceiling(resolved),
            window=resolved.context_window,
            messages=history,
            system=system,
            tools=self.registry.schemas(self.tool_context) or None,
            note=note,
            counter=counter,
            anchor=self._anchor,
        )

    # --- tool execution -------------------------------------------------------------

    async def _execute_calls(
        self,
        actor: SessionActor,
        session_id: str,
        calls: list[ToolCall],
        doom: DoomLoopDetector,
        cancel: asyncio.Event,
        stats: TurnStats,
    ) -> str | None:
        """Run this turn's tool calls. Returns final text when a call ends the turn.

        Sets `_recovering` so the next sample can decide whether to think.

        The stop contract has history: it used to promise "True if the turn should
        stop", the only producer (the doom-loop veto) was deleted, and the dead
        contract was removed because a promise with no producer is worse than none.
        It returns now because a producer exists again -- `exit_plan` sets
        `metadata["turn_final"]`, and sampling again after it would run the model
        against a system prompt that still describes plan mode. The behavioural test
        for that producer is what keeps this honest.
        """
        _check_cancel(cancel)

        if await self._checkpoint_if_needed(actor, calls, stats):
            pass  # checkpoint published; continue

        # Advisory only. This used to raise an escalation and, if declined, substitute an
        # error result and end the round -- which blocks an autonomous run on a human
        # answer, and fires on the commonest correct workflow (edit, re-check, edit,
        # re-check) where the command repeats by necessity. The reminders are collected
        # here and appended after the tool results, so the model sees what its calls
        # returned *and then* the observation about them.
        reminders = [
            reminder
            for call in calls
            if (reminder := doom.record(call.name, call.arguments)) is not None
        ]

        semaphore = asyncio.Semaphore(self.max_parallel_tools)

        async def run_one(call: ToolCall) -> tuple[ToolCall, ToolResult, float]:
            async with semaphore:
                return await self._run_call(actor, session_id, call, cancel)

        # Waves preserve the model's order across mutations and gather preserves it
        # within a wave, which matters: providers require each tool-result message to
        # correspond to its call.
        #
        # `return_exceptions`, because three awaits in `registry.execute` sit outside its
        # own guard -- the permission check and both hook phases. Without it, one of
        # those raising aborted the round while the other three calls ran on to
        # completion unwatched: a `write_file` landing after the turn had given up, its
        # `durable_inbox` row stuck at `executing` forever, and no result recorded.
        settled: list[tuple[ToolCall, ToolResult, float] | BaseException] = []
        for wave in self._waves(calls):
            settled.extend(
                await asyncio.gather(*(run_one(call) for call in wave), return_exceptions=True)
            )
        results: list[tuple[ToolCall, ToolResult, float]] = []
        for call, outcome in zip(calls, settled, strict=True):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                log.exception(
                    "tool %s failed outside its guard", call.name, exc_info=outcome
                )
                results.append((
                    call,
                    ToolResult(content=f"{call.name} failed: {outcome}", is_error=True),
                    0.0,
                ))
            else:
                results.append(outcome)

        # A round that batched resets the run; a round that edited leaves it alone.
        # Resetting on *anything* that was not one batchable call is the same blind spot
        # the doom detector shipped with -- an interleaved edit clearing a window that
        # was about to fire. Measured on a live turn: 327 rounds, 86% of them a single
        # call, and this advisory never fired once, because `patch` sat between almost
        # every pair of solo reads. Read-one, edit-one, read-one is exactly the pattern
        # that costs the most and exactly the one the counter could not see.
        if len(calls) == 1 and calls[0].name in BATCHABLE:
            stats.solo_rounds += 1
        elif len(calls) > 1:
            stats.solo_rounds = 0

        # Survey accounting for the delegation advisory. Bump on successful survey
        # reads; a successful delegate call zeroes it (the reads went out instead).
        # Bookkeeping tools neither bump nor reset -- a `todo` between reads must not
        # launder the count (invariant 16). The progress reset is below, beside
        # `made_progress`, because an edit landing proves the reads were the
        # read-to-edit kind.
        for call, result, _ in results:
            if result.is_error:
                continue
            if call.name in SURVEY_TOOLS:
                stats.undelegated_reads += 1
            elif call.name == "delegate":
                stats.undelegated_reads = 0

        # Outcomes recorded before the progress check on purpose: the runs survive
        # `progressed()` either way, and the reminder list must exist before the
        # injection gate below splits on kind.
        outcome_reminders = [
            reminder
            for call, result, _ in results
            if (
                reminder := doom.record_outcome(
                    call.name, call.arguments, result.content, is_error=result.is_error
                )
            )
            is not None
        ]
        for call, _result, _duration in results:
            # The raw dict, not the validated model: the counter only needs the
            # resource's spelling, and re-validating every call to ask for it would
            # cost more than the advisory is worth.
            resource = None
            if call.ok:
                for key in ("path", "url", "command"):
                    value = call.arguments.get(key)
                    if isinstance(value, str) and value:
                        resource = value
                        break
            if (
                reminder := doom.record_resource(call.name, resource)
            ) is not None:
                outcome_reminders.append(reminder)

        failed = any(result.is_error for _, result, _ in results)
        # A file moved, so anything before it is no longer evidence of being stuck.
        # Without this, "edit, re-run the check" trips the detector on the third check
        # and interrupts a turn that is working perfectly.
        #
        # Filtered on the tool, not on the presence of paths, for the reason
        # `_record_touched` already records: read_file reports paths too, and keying on
        # them would clear the window on every read and disable detection outright.
        made_progress = any(
            call.name not in READ_ONLY_TOOLS and result.paths and not result.is_error
            for call, result, _ in results
        )
        if made_progress:
            doom.progressed()
            stats.undelegated_reads = 0

        for call, result, duration in results:
            stats.tool_calls += 1
            self._record_touched(call, result, stats)
            await self._record_tool_message(session_id, call, result)
            await actor.publish(
                ev.ToolResultEvent(call.id, call.name, result, duration)
            )

        # After the results, and stored rather than appended at send time. The reminder
        # depends on in-memory chain state, so unlike the per-turn note it cannot be
        # recomputed from the store later -- if it is not written down, the transcript
        # shows a model changing course for no visible reason.
        #
        # The progress gate applies to the *action* reminders only. Outcome reminders
        # inject regardless: suppressing them whenever an edit landed in the same round
        # would re-create the exact miss they exist to catch -- eight identical failing
        # calls, each round also containing a successful edit.
        if made_progress:
            reminders = []
        for reminder in (*reminders, *outcome_reminders):
            await self.store.add_message(session_id, doom_message(reminder.text))
            await actor.publish(
                ev.DoomLoopEvent(reminder.tool_name, reminder.repeat_count)
            )

        _check_cancel(cancel)
        # A failure is the one moment worth thinking about: the next request has to work
        # out what went wrong rather than carry on executing.
        self._recovering = failed

        for _, result, _ in results:
            final = result.metadata.get("turn_final")
            if isinstance(final, str) and final:
                return final
        return None

    def _waves(self, calls: list[ToolCall]) -> list[list[ToolCall]]:
        """Split one turn's calls into runs that may overlap.

        Consecutive non-mutating calls form one wave. A mutating call is a wave of its
        own, so it starts after everything the model issued before it and finishes
        before anything after it. A call whose tool is unknown counts as mutating: it
        will fail fast either way, and guessing "harmless" is the wrong default. A
        call whose arguments never parsed is reported, not executed, so it rides in
        whichever wave it falls in.
        """
        waves: list[list[ToolCall]] = []
        current: list[ToolCall] = []
        current_kind = "read"
        for call in calls:
            tool = self.registry.get(call.name) if call.ok else None
            barrier = call.ok and (tool is None or tool.mutates)
            if barrier:
                if current:
                    waves.append(current)
                    current = []
                waves.append([call])
                continue
            # A writing `delegate` is declared non-mutating (an investigation changes
            # nothing), but its patch lands in this workdir when it finishes. It may
            # run beside other writers -- that is the point of worktrees -- but not
            # beside reads, which would see the tree half-changed.
            kind = "write" if _delegates_writes(call) else "read"
            if current and kind != current_kind:
                waves.append(current)
                current = []
            current_kind = kind
            current.append(call)
        if current:
            waves.append(current)
        return waves

    async def _run_call(
        self,
        actor: SessionActor,
        session_id: str,
        call: ToolCall,
        cancel: asyncio.Event,
    ) -> tuple[ToolCall, ToolResult, float]:
        started = time.monotonic()
        # Now the arguments exist. The early event above carries none -- it fires when
        # the *name* first becomes known, before the argument JSON has streamed -- so
        # anything that wants to say which file is being read has to wait for this one.
        # Without it a subagent's relay line read "Reading" with nothing after it.
        actor.publish_nowait(
            ev.ToolCallStartEvent(call.id, call.name, dict(call.arguments))
        )

        # A call whose arguments never parsed is reported to the model, not executed.
        if not call.ok:
            assert call.error is not None
            return call, ToolResult.error(call.error), 0.0

        entry_id = await self.store.record_tool_call(
            session_id, call.id, call.name, call.arguments
        )

        try:
            result = await self.registry.execute(call.name, call.arguments, self.tool_context)
        except asyncio.CancelledError:
            await self.store.complete_entry(entry_id, result="cancelled", failed=True)
            raise
        except ToolError as exc:
            result = ToolResult.error(exc)
        except Exception as exc:
            # The tool's own `run` is already caught by the registry; this is the
            # harness around it -- the permission check, a hook, argument handling.
            # Uncaught, it left the inbox row `executing` forever, which the next
            # resume reported as "interrupted by an earlier crash" when nothing had
            # crashed but this call.
            log.exception("harness error around tool %s", call.name)
            result = ToolResult.error(
                ToolError(
                    ToolErrorKind.EXECUTION_ERROR,
                    f"{call.name} failed inside Waive, not in the tool: "
                    f"{type(exc).__name__}: {exc}",
                    source=exc,
                )
            )

        # Before anything persists or is shown: the store is what the model re-reads
        # every iteration, so this is also what the model sees from now on. User
        # prompts, model-authored arguments and the frozen system prompt are never
        # touched -- only what a tool returned.
        rules = RESULT_RULES if self.redact_results else {}
        redacted = redact(result.content, rules=rules, sentinel=True)
        if redacted is not result.content:
            result.content = redacted
        if result.display:
            result.display = redact(result.display, rules=rules, sentinel=True)

        await self.store.complete_entry(
            entry_id, result=result.content[:2000], failed=result.is_error
        )
        meta = result.metadata.get("permission")
        if isinstance(meta, dict):
            actor.publish_nowait(
                ev.PermissionDecisionEvent(
                    action=str(meta.get("action", "")),
                    resource=meta.get("resource"),
                    tool_name=call.name,
                    allowed=bool(meta.get("allowed")),
                    prompted=bool(meta.get("prompted")),
                    reason=str(meta.get("reason", "")),
                    findings=tuple(meta.get("findings", ())),
                )
            )
        return call, result, (time.monotonic() - started) * 1000

    def _record_touched(
        self, call: ToolCall, result: ToolResult, stats: TurnStats
    ) -> None:
        """Note files a *mutating* tool touched.

        read_file also reports paths, so filtering on the tool rather than on the
        presence of paths is what keeps this a list of changes rather than of reads.

        A write into the scratch directory is not a change to the user's project and
        is left out: this list is the headless `changed:` line, the goal runner's
        progress signal and the suggestion prompt's input.
        """
        if result.is_error or call.name in READ_ONLY_TOOLS:
            return
        scratch = self.tool_context.scratch_dir
        if scratch is not None:
            scratch = scratch.resolve()
        for path in result.paths:
            if scratch is not None and (Path(path) == scratch or scratch in Path(path).parents):
                continue
            name = _relative_to(path, self.tool_context.workdir)
            if name not in stats.files_changed:
                stats.files_changed.append(name)

    async def _record_tool_message(
        self, session_id: str, call: ToolCall, result: ToolResult
    ) -> None:
        for image in result.images:
            try:
                self._image_vouches.add(str(Path(image).resolve()))
            except OSError:
                continue
        await self.store.add_message(
            session_id,
            Message(
                role=Role.TOOL,
                content=result.content,
                tool_call_id=call.id,
                is_error=result.is_error,
            ),
        )

    def _retire_plan_if_done(self) -> None:
        """Stop injecting the plan once its task list is finished.

        The seeded todo list is the liveness signal -- uniform, because `land()`
        seeds at least one item for every approved plan. Empty or all-completed
        means the work the plan described is done (or the model cleared the list,
        which is accepted: the list IS the signal).
        """
        if self.active_plan is None:
            return
        items = getattr(self.tool_context.todos, "items", None) or []
        if items and any(str(state) != "completed" for _, state in items):
            return
        self.active_plan = None
        plan_id, self.active_plan_id = self.active_plan_id, 0
        if plan_id:
            task = asyncio.create_task(self.store.set_plan_status(plan_id, "done"))
            task.add_done_callback(lambda t: t.exception())

    async def _checkpoint_if_needed(
        self, actor: SessionActor, calls: list[ToolCall], stats: TurnStats
    ) -> bool:
        """Take a checkpoint before the turn's first mutating call.

        Persisted to the session store, not just held on ``stats`` -- an in-memory
        checkpoint is useless to ``waive undo`` in a later process.
        """
        if self.checkpointer is None or stats.checkpoint is not None:
            return False
        if all(c.name in READ_ONLY_TOOLS for c in calls):
            return False

        # The approval boundary earns a name `waive undo` can find: during planning
        # the workspace is untouched, so the checkpoint before exit_plan IS the
        # pre-execution state.
        label = f"before {calls[0].name}"
        if calls[0].name == "exit_plan":
            title = str(calls[0].arguments.get("title", ""))[:60]
            label = f"plan · {title}" if title else "plan approved"
        checkpoint = await self.checkpointer.take(label=label)
        if checkpoint is None:
            return False

        stats.checkpoint = checkpoint
        await self.store.add_checkpoint(
            actor.session_id,
            checkpoint.tree,
            label=checkpoint.label,
            files_tracked=checkpoint.files_tracked,
            workdir=str(self.checkpointer.root),
            prompt=stats.prompt,
        )
        await actor.publish(
            ev.CheckpointEvent(checkpoint.short, checkpoint.files_tracked)
        )
        return True

    # --- compaction and limits ------------------------------------------------------

    async def _maybe_compact(
        self,
        actor: SessionActor,
        session_id: str,
        history: list[Message],
        usage: Budget,
        *,
        trigger: CompactionTrigger | None = None,
    ) -> bool:
        """``trigger`` overrides the policy's own reading of ``usage``: after the
        endpoint has refused the request, the budget still says it fits."""
        if self.compaction is None:
            return False
        trigger = trigger or CompactionEngine.trigger_for(usage, self.compaction.threshold)
        # Overflow is worth compacting for even below the pressure threshold: the
        # request does not fit as it stands, so declining to act guarantees the failure.
        if trigger is not CompactionTrigger.OVERFLOW and not self.compaction.should_compact(
            usage, history
        ):
            return False

        await self._lifecycle_hook(
            actor, HookEvent.PRE_COMPACT, session_id, trigger=str(trigger), used=usage.used
        )
        # Opened before the work and closed after it, so a crash leaves a row with no
        # finish rather than a completion that never happened.
        run_id = await self.store.begin_compaction(session_id, str(trigger))
        try:
            outcome = await self.compaction.compact(history, trigger)
        except Exception as exc:
            await self.store.finish_compaction(run_id, error=str(exc)[:300])
            raise
        call = self.compaction.last_call
        if not outcome.performed:
            await self.store.finish_compaction(
                run_id,
                error=outcome.reason,
                model=call.model if call else None,
                max_tokens=call.max_tokens if call else None,
                thinking=call.thinking if call else None,
            )
            # Said out loud, not just logged. This failed silently for an entire
            # 810-message session -- the context simply stopped being trimmed, and the
            # only trace was a warning in a file nobody reads during a run.
            #
            # Unless there was simply nothing to compact, which is not a failure and had
            # been reaching the user as a yellow "could not compact history" twice in a
            # two-step session. A warning that fires when everything is fine teaches the
            # reader to ignore the ones that matter.
            if outcome.benign:
                log.debug("compaction skipped: %s", outcome.reason)
                return False
            log.warning("compaction needed but not performed: %s", outcome.reason)
            await actor.publish(
                ev.StatusEvent(f"could not compact history: {outcome.reason}", "warning")
            )
            return False

        # One transaction: a crash between the two left the summary *and* everything it
        # replaced visible, so the next request carried both.
        async with self.store.transaction():
            await self.store.add_message(
                session_id, summary_message(outcome.summary, self.tool_context.scratch_dir)
            )
            await self.store.hide_messages(outcome.hidden_ids)
        await self.store.finish_compaction(
            run_id,
            model=call.model if call else None,
            max_tokens=call.max_tokens if call else None,
            thinking=call.thinking if call else None,
            messages_before=outcome.messages_before,
            messages_after=outcome.messages_after,
            summary_chars=len(outcome.summary),
        )

        telemetry.event(
            "compaction",
            session=session_id,
            trigger=str(trigger),
            messages_before=outcome.messages_before,
            messages_after=outcome.messages_after,
            tokens_before=usage.used,
        )
        await actor.publish(
            ev.CompactionEvent(
                messages_before=outcome.messages_before,
                messages_after=outcome.messages_after,
                tokens_before=usage.used,
                tokens_after=0,
                method="two-pass",
            )
        )
        return True

    def _may_extend(self, stats: TurnStats) -> bool:
        """Whether this turn gets another block of iterations.

        There used to be a model call here asking it to justify continuing, and it had to
        answer with the literal token `CONTINUE:`. It failed exactly as you would expect:
        a turn that plainly wanted to carry on -- "Let me see the failures" -- was stopped
        because it phrased the wish in English. A ritual the model has to perform
        correctly, mid-thought, is not a gate.
        """
        return stats.extensions < self.max_extensions and self.auto_extend


@contextlib.contextmanager
def persistent_doom(loop: AgentLoop | None) -> Iterator[None]:
    """One loop detector for every turn of a goal or `--until` run, then back to one
    per turn. Safe with no loop (callers that only have an actor)."""
    if loop is None:
        yield
        return
    previous = loop.doom
    loop.doom = DoomLoopDetector(thresholds=loop.doom_thresholds, window=loop.doom_window)
    try:
        yield
    finally:
        loop.doom = previous


def _delegates_writes(call: ToolCall) -> bool:
    """Whether ``call`` is a `delegate` asking for writing subagents."""
    if call.name != "delegate" or not isinstance(call.arguments, dict):
        return False
    write = call.arguments.get("write")
    return write is True or (isinstance(write, str) and write.strip().lower() == "true")


def _check_cancel(cancel: asyncio.Event) -> None:
    if cancel.is_set():
        raise Cancelled


async def _until_cancelled(
    events: AsyncIterator[StreamEvent], cancel: asyncio.Event
) -> AsyncIterator[StreamEvent]:
    """``events``, but a cancel ends the wait for the next one instead of queueing behind it.

    The token was checked when an event arrived, so a stop pressed while the server was
    still reading the prompt waited for the first token: 4.7 seconds measured, on a
    ~10k-token prompt, before anything happened -- longer on a bigger prompt or a slower
    box. Each read now races the token. On a cancel the pending read is cancelled
    rather than abandoned (invariant 13: `asyncio.wait` does not do that for you), which
    unwinds the provider's `client.stream` context and closes the connection, so the
    server stops generating into a socket nobody reads.
    """
    stream = aiter(events)
    stopped = asyncio.ensure_future(cancel.wait())
    try:
        while True:
            pending = asyncio.ensure_future(anext(stream))
            await asyncio.wait({pending, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if not pending.done():
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                    await pending
                raise Cancelled
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            yield event
    finally:
        stopped.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stopped
        closer = getattr(stream, "aclose", None)
        if closer is not None:
            with contextlib.suppress(Exception):
                await closer()


def _relative_to(path: str, workdir: Path) -> str:
    try:
        return str(Path(path).relative_to(workdir))
    except ValueError:
        return path


def _short_args(arguments: object) -> str:
    text = str(arguments)
    return text if len(text) <= 60 else text[:60] + "…"
