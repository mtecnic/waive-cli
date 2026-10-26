"""Goal-directed loops: keep working across turns until something is actually done.

``max_iterations`` bounds tool calls inside *one* turn. ``--until`` re-prompts against a
shell command. Neither does the thing people actually want: "work on this until it is
finished", spanning many turns, with a budget.

The hard part is not looping, it is knowing when to stop. Three signals, in order of
trustworthiness:

1. **A verification command.** Objective. `pytest -q` either exits 0 or it does not.
2. **A separate judging turn.** Asking a model mid-answer to declare itself finished
   reliably produces "Done!" on unfinished work. Asking it afterwards, in its own turn,
   with only one question to answer, is markedly better -- it is assessing rather than
   defending.
3. **A no-progress guard.** If nothing changed and no tool ran for several turns, the
   agent is stuck regardless of what it says.

A long autonomous loop that can edit files and run shell needs hard stops, so every
exit reason below is explicit and reported.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from ramp.agent.metric import MetricHistory, MetricLoop, MetricPoint
from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_MAX_TURNS = 25
# A ceiling on the ceiling. Beyond this a loop is not working, it is thrashing, and
# the cost of finding that out is measured in the user's time and tokens.
HARD_MAX_TURNS = 200
DEFAULT_NO_PROGRESS_LIMIT = 3

JUDGE_PROMPT = """\
Assess whether this goal has been met. Do not do any more work; only judge.

GOAL: {goal}

Answer on the first line with exactly one word: DONE or CONTINUE.
Then one short line saying why.

Answer DONE only if the goal is genuinely complete and you have verified it. If \
anything remains, is untested, or you are unsure, answer CONTINUE and say what is \
outstanding.
"""

CONTINUE_PROMPT = """\
Keep working on this goal:

{goal}

{status}

Continue from where you left off. Do not repeat work that is already done."""


class StopReason(StrEnum):
    GOAL_MET = "goal met"
    PLATEAU = "plateau"
    BUDGET_EXHAUSTED = "turn budget exhausted"
    NO_PROGRESS = "no progress"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(slots=True)
class GoalTurn:
    number: int
    text: str = ""
    files_changed: list[str] = field(default_factory=list)
    verified: bool | None = None
    judgement: str = ""
    hit_limit: bool = False
    #: The measurement, when the loop has a metric.
    metric: MetricPoint | None = None

    @property
    def made_progress(self) -> bool:
        return bool(self.files_changed)


@dataclass(slots=True)
class GoalOutcome:
    goal: str
    reason: StopReason
    turns: list[GoalTurn] = field(default_factory=list)
    detail: str = ""
    seconds: float = 0.0
    metric: MetricHistory | None = None

    @property
    def succeeded(self) -> bool:
        if self.reason is StopReason.GOAL_MET:
            return True
        # A measured loop that improved and then ran out of ideas or turns did its job.
        return (
            self.metric is not None
            and self.metric.improved
            and self.reason in (StopReason.PLATEAU, StopReason.BUDGET_EXHAUSTED)
        )

    @property
    def files_changed(self) -> list[str]:
        seen: list[str] = []
        for turn in self.turns:
            for name in turn.files_changed:
                if name not in seen:
                    seen.append(name)
        return seen

    def summary(self) -> str:
        count = len(self.turns)
        files = self.files_changed
        parts = [f"{self.reason.value} after {count} turn{'s' if count != 1 else ''}"]
        if files:
            parts.append(f"changed {len(files)}: {', '.join(files[:6])}")
        if self.metric is not None:
            parts.append(self.metric.summary())
        if self.detail:
            parts.append(self.detail)
        return " · ".join(parts)


@dataclass(slots=True)
class TurnResult:
    """What one turn produced."""

    text: str = ""
    files_changed: list[str] = field(default_factory=list)
    # The turn ran out of tool-call rounds rather than reaching an answer.
    hit_limit: bool = False


# Runs one turn.
TurnRunner = Callable[[str], Awaitable[TurnResult]]
# Returns (passed, output), or None when there is no verification command.
Verifier = Callable[[], Awaitable[tuple[bool, str]]] | None


@dataclass
class GoalRunner:
    """Drives an agent toward a goal across many turns."""

    runner: TurnRunner
    verify: Verifier = None
    max_turns: int = DEFAULT_MAX_TURNS
    no_progress_limit: int = DEFAULT_NO_PROGRESS_LIMIT
    # Judging costs a turn of its own, so it is skipped when a verifier exists --
    # an objective check beats an opinion.
    judge: bool = True
    on_turn: Callable[[GoalTurn], None] | None = None
    should_stop: Callable[[], bool] | None = None
    #: A measured loop: keep a turn only when its number beats the best. Objective,
    #: so it replaces the judge; `verify` becomes a gate on keeping, not a stop.
    metric: MetricLoop | None = None

    def __post_init__(self) -> None:
        self.max_turns = max(1, min(self.max_turns, HARD_MAX_TURNS))

    async def run(self, goal: str) -> GoalOutcome:
        started = time.monotonic()
        outcome = GoalOutcome(goal=goal, reason=StopReason.BUDGET_EXHAUSTED)
        idle = 0
        status = ""

        for number in range(1, self.max_turns + 1):
            if self.should_stop is not None and self.should_stop():
                outcome.reason = StopReason.CANCELLED
                break

            if number == 1:
                if self.metric is not None and self.metric.history is None:
                    await self.metric.baseline()
                prompt = (self.metric.intro() if self.metric else "") + goal
            else:
                prompt = CONTINUE_PROMPT.format(goal=goal, status=status)

            try:
                result = await self.runner(prompt)
            except Exception as exc:
                outcome.reason = StopReason.FAILED
                outcome.detail = f"{type(exc).__name__}: {exc}"
                if self.metric is not None:
                    await self.metric.settle()
                break

            turn = GoalTurn(
                number=number,
                text=result.text,
                files_changed=result.files_changed,
                hit_limit=result.hit_limit,
            )

            # Tell the model its last turn was cut short, or it will re-explore from
            # the beginning and look identical to being stuck.
            limit_note = (
                "Your previous turn ran out of steps before finishing. Skip "
                "re-exploring and make a concrete change first.\n\n"
                if turn.hit_limit
                else ""
            )

            if self.verify is not None:
                passed, output = await self.verify()
                turn.verified = passed
                status = limit_note + (
                    "The verification command now passes."
                    if passed
                    else f"The verification command still fails:\n\n{output[-2000:]}"
                )
            if self.metric is not None:
                turn.metric = await self.metric.after_turn(
                    number, turn.text, verified=turn.verified
                )
                status = limit_note + self.metric.status(turn.metric, turn.text)
            outcome.turns.append(turn)

            if self.on_turn is not None:
                self.on_turn(turn)

            if self.metric is not None:
                why = self.metric.stop()
                if why == "target":
                    outcome.reason = StopReason.GOAL_MET
                    outcome.detail = "target reached"
                    break
                if why == "plateau":
                    outcome.reason = StopReason.PLATEAU
                    outcome.detail = f"no improvement for {self.metric.plateau} turns"
                    break
            elif turn.verified:
                outcome.reason = StopReason.GOAL_MET
                break

            # Only consult the model when there is no objective check to consult.
            if self.verify is None and self.metric is None and self.judge:
                done, why = await self._judge(goal)
                turn.judgement = why
                if done:
                    outcome.reason = StopReason.GOAL_MET
                    outcome.detail = why
                    break
                status = limit_note + (f"Still outstanding: {why}" if why else "")

            idle = 0 if turn.made_progress else idle + 1
            if idle >= self.no_progress_limit:
                outcome.reason = StopReason.NO_PROGRESS
                outcome.detail = f"nothing changed for {idle} turns"
                break

        if self.metric is not None:
            outcome.metric = self.metric.history
        outcome.seconds = time.monotonic() - started
        log.info("goal loop finished: %s", outcome.summary())
        return outcome

    async def _judge(self, goal: str) -> tuple[bool, str]:
        """Ask, in a turn of its own, whether the goal is met.

        Separated from the work deliberately: a model asked to declare itself finished
        while producing an answer will say "Done!" about unfinished work far more
        readily than one whose only task is to assess.
        """
        try:
            result = await self.runner(JUDGE_PROMPT.format(goal=goal))
        except Exception as exc:
            log.warning("goal judgement failed: %s", exc)
            return False, ""

        return parse_judgement(result.text)


def parse_judgement(text: str) -> tuple[bool, str]:
    """Read DONE / CONTINUE from a judging turn.

    Anything unrecognised counts as CONTINUE. Treating an ambiguous answer as
    completion is how a loop stops with the work half done.
    """
    stripped = text.strip()
    if not stripped:
        return False, ""

    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    first = lines[0].upper()
    why = lines[1] if len(lines) > 1 else ""

    if first.startswith("DONE"):
        return True, why or lines[0]
    if first.startswith("CONTINUE"):
        return False, why or ""

    # The marker may be embedded rather than leading; require it to be unambiguous.
    has_done = "DONE" in first
    has_continue = "CONTINUE" in first
    if has_done and not has_continue:
        return True, why or lines[0]
    return False, why or lines[0][:200]
