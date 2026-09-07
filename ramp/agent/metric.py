"""Goal loops that measure: keep a turn only when the number improved.

`--until` and the goal runner know "done" and "not done". A tuning job -- make the
suite faster, the bundle smaller, the flaky test pass more often -- has a number, and
the first attempt is rarely the best. This adds the hill climb the Loopy pain
describes: a baseline is measured, every turn is measured after it, a turn that made
the number strictly better is kept as the new best, and any other turn is reverted to
the best tree before the model hears about it. Stop on a target, on a plateau, on the
turn budget, or on cancel.

Three decisions worth stating. "Better" is strict: an equal number is reverted, since
equal-with-churn is exactly what a plateau counter must see. A failed measurement is
never zero: the turn is reverted and the error is what the model reads next. And the
files the metric command names are guarded -- a turn that edits the benchmark itself
is rejected without being measured -- because the cheapest way to improve a number
is to change how it is computed.

The checkpointer that undoes a turn is the one `ramp undo` uses; only the baseline
becomes a checkpoint *row*, so `ramp undo` keeps meaning "the last turn" and the
baseline row is the way back to where the loop started.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from ramp import telemetry
from ramp.agent.checkpoint import Checkpoint, GitCheckpointer
from ramp.cli.loop import CommandCheck, CommandOutput
from ramp.session.store import SessionStore
from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_PLATEAU = 3

_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_TOKEN = re.compile(rf"\bmetric[ \t]*=[ \t]*({_NUMBER})(?![\w.])", re.IGNORECASE)
_BROKEN_TOKEN = re.compile(r"\bmetric[ \t]*=", re.IGNORECASE)
_ANY = re.compile(_NUMBER)


class Direction(StrEnum):
    MINIMIZE = "minimize"
    MAXIMIZE = "maximize"


class MetricError(Exception):
    """A baseline that cannot be measured. The loop never starts."""


@dataclass(slots=True)
class Measurement:
    value: float | None
    error: str = ""
    output: str = ""

    @property
    def ok(self) -> bool:
        return self.value is not None


def parse_metric(stdout: str) -> tuple[float | None, str]:
    """The number a metric command printed, or why there is none.

    Stdout only. The last `metric=<number>` token wins; a `metric=` that carries no
    number is an error, never a fallback to some other number on the line. Without a
    token, the last number anywhere on stdout.
    """
    tokens = _TOKEN.findall(stdout)
    if tokens:
        return _finite(tokens[-1])
    if _BROKEN_TOKEN.search(stdout):
        return None, "malformed metric= token"
    numbers = _ANY.findall(stdout)
    if not numbers:
        return None, "no number on stdout"
    return _finite(numbers[-1])


def _finite(text: str) -> tuple[float | None, str]:
    try:
        value = float(text)
    except ValueError:
        return None, f"not a number: {text!r}"
    if value != value or value in (float("inf"), float("-inf")):
        return None, "not a finite number"
    return value, ""


def guarded_paths(command: str, workdir: Path) -> frozenset[str]:
    """The files the metric command names, as workspace-relative paths: the ones a turn
    may not touch. A token is a file when it resolves to one inside the workspace;
    programs on PATH and flags are not."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    root = workdir.resolve()
    found: set[str] = set()
    for token in tokens:
        candidate = (workdir / token).resolve() if not token.startswith("-") else None
        if candidate is None or not candidate.is_file():
            continue
        try:
            found.add(candidate.relative_to(root).as_posix())
        except ValueError:
            continue
    return frozenset(found)


class MetricCommand:
    """The user's command, run in the workspace; its stdout read for the number."""

    def __init__(self, check: CommandCheck) -> None:
        self.check = check

    def measure(self) -> Measurement:
        out: CommandOutput = self.check.capture()
        if out.error:
            return Measurement(None, out.error, out.combined)
        if out.returncode != 0:
            return Measurement(None, f"exit {out.returncode}", out.combined)
        value, why = parse_metric(out.stdout)
        return Measurement(value, why, out.combined)


class Keeper(Protocol):
    """What the loop needs from a snapshot store: take one, revert to one."""

    async def available(self) -> bool: ...

    async def snapshot(self, label: str, *, persist: bool = False) -> Checkpoint: ...

    async def revert(
        self, best: Checkpoint, current: Checkpoint
    ) -> tuple[list[str], list[str]]: ...

    async def changed(self, best: Checkpoint, current: Checkpoint) -> list[str]: ...


class CheckpointKeeper:
    """The git implementation, over the checkpointer `ramp undo` uses."""

    def __init__(
        self,
        checkpointer: GitCheckpointer,
        *,
        store: SessionStore | None = None,
        session_id: str | None = None,
    ) -> None:
        self.checkpointer = checkpointer
        self.store = store
        self.session_id = session_id
        self.baseline_row_id: int | None = None

    async def available(self) -> bool:
        return await self.checkpointer.available()

    async def snapshot(self, label: str, *, persist: bool = False) -> Checkpoint:
        checkpoint = await self.checkpointer.take(label)
        if checkpoint is None:
            raise MetricError("could not snapshot the working tree")
        if persist and self.store is not None and self.session_id is not None:
            self.baseline_row_id = await self.store.add_checkpoint(
                self.session_id,
                checkpoint.tree,
                label=label,
                files_tracked=checkpoint.files_tracked,
            )
        return checkpoint

    async def revert(self, best: Checkpoint, current: Checkpoint) -> tuple[list[str], list[str]]:
        return await self.checkpointer.revert_to(best, current=current)

    async def changed(self, best: Checkpoint, current: Checkpoint) -> list[str]:
        modified, added = await self.checkpointer.changed_between(best, current)
        return sorted({*modified, *added})


@dataclass(slots=True)
class MetricPoint:
    turn: int
    value: float | None
    error: str = ""
    kept: bool = False
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    rejected_by: str = ""

    def describe(self) -> str:
        number = _fmt(self.value) if self.value is not None else f"unmeasurable: {self.error}"
        if self.rejected_by:
            return f"rejected: {self.rejected_by} · reverted"
        return f"{number} · {'kept' if self.kept else 'reverted'}"


@dataclass(slots=True)
class MetricHistory:
    command: str
    direction: Direction
    target: float | None
    baseline: float
    points: list[MetricPoint] = field(default_factory=list)
    best: float = 0.0
    best_turn: int = 0

    @property
    def improved(self) -> bool:
        return self.best_turn > 0

    def summary(self) -> str:
        kept = sum(1 for p in self.points if p.kept)
        reverted = len(self.points) - kept
        change = ""
        if self.baseline:
            pct = (self.best - self.baseline) / abs(self.baseline) * 100
            change = f", {pct:+.1f}%"
        return (
            f"best {_fmt(self.best)} at turn {self.best_turn} (baseline {_fmt(self.baseline)}{change})"
            f" · {kept} kept, {reverted} reverted"
        )


def _fmt(value: float) -> str:
    return f"{value:g}"


METRIC_INTRO = """\
This goal is measured by `{command}`; {better} is better. Baseline: {baseline}.{target}
After each of your turns ramp measures again and keeps your changes only if the number
improves; otherwise the working tree is reverted to the best state so far. Never modify
{guarded}; that is how the number is computed.

"""

METRIC_KEPT = (
    "Your last turn improved the number from {previous} to {value}; its changes were kept."
)

METRIC_REVERTED = """\
Your last turn measured {value}, not better than the best {best} (turn {best_turn}). Its \
changes{files} were reverted and the tree is back at the best state. What you tried: \
{tried}
Try a different approach."""

METRIC_REJECTED = """\
Your last turn was rejected before measuring ({why}); its changes{files} were reverted \
and the tree is back at the best state (metric {best}, turn {best_turn}). What you \
tried: {tried}
Try a different approach."""


@dataclass
class MetricLoop:
    measure: Callable[[], Measurement]
    keeper: Keeper
    direction: Direction
    command: str
    target: float | None = None
    plateau: int = DEFAULT_PLATEAU
    session: str | None = None
    guarded_files: frozenset[str] = frozenset()
    history: MetricHistory | None = field(default=None, init=False)
    _best: Checkpoint | None = field(default=None, init=False)
    _stale: int = field(default=0, init=False)
    _previous: float | None = field(default=None, init=False)

    # --- before the loop -------------------------------------------------------------

    async def baseline(self) -> float:
        """Snapshot and measure the starting state. Fatal when unmeasurable: a loop
        that starts from a state with no number is a "make it run" job for --until."""
        self._best = await self.keeper.snapshot("metric · baseline", persist=True)
        measured = await asyncio.to_thread(self.measure)
        if not measured.ok:
            raise MetricError(
                f"the metric cannot be measured at the start ({measured.error}); "
                "make it run first, with `ramp run --until` if need be"
            )
        assert measured.value is not None
        self.history = MetricHistory(
            command=self.command,
            direction=self.direction,
            target=self.target,
            baseline=measured.value,
            best=measured.value,
        )
        self._previous = measured.value
        telemetry.event(
            "metric",
            session=self.session,
            turn=0,
            value=measured.value,
            best=measured.value,
            kept=True,
        )
        return measured.value

    def intro(self) -> str:
        assert self.history is not None
        target = ""
        if self.target is not None:
            sign = "≤" if self.direction is Direction.MINIMIZE else "≥"
            target = f" Target: {sign} {_fmt(self.target)}."
        guarded = (
            ", ".join(sorted(self.guarded_files)) if self.guarded_files else "the metric command"
        )
        return METRIC_INTRO.format(
            command=self.command,
            better="lower" if self.direction is Direction.MINIMIZE else "higher",
            baseline=_fmt(self.history.baseline),
            target=target,
            guarded=guarded,
        )

    # --- after each turn ------------------------------------------------------------

    def better(self, value: float) -> bool:
        assert self.history is not None
        if self.direction is Direction.MINIMIZE:
            return value < self.history.best
        return value > self.history.best

    def reached(self, value: float) -> bool:
        if self.target is None:
            return False
        return (
            value <= self.target if self.direction is Direction.MINIMIZE else value >= self.target
        )

    async def after_turn(self, turn: int, tried: str, *, verified: bool | None) -> MetricPoint:
        assert self.history is not None and self._best is not None
        current = await self.keeper.snapshot(f"metric · turn {turn}")
        point = MetricPoint(turn=turn, value=None)

        if verified is False:
            point.rejected_by = "the verification command failed"
        elif self.guarded_files:
            touched = set(await self.keeper.changed(self._best, current)) & self.guarded_files
            if touched:
                point.rejected_by = f"it changed {', '.join(sorted(touched))}"

        if not point.rejected_by:
            measured = await asyncio.to_thread(self.measure)
            point.value, point.error = measured.value, measured.error

        if point.value is not None and not point.rejected_by and self.better(point.value):
            self._best = current
            self._previous = self.history.best
            self.history.best = point.value
            self.history.best_turn = turn
            self._stale = 0
            point.kept = True
        else:
            point.restored, point.removed = await self.keeper.revert(self._best, current)
            self._stale += 1

        self.history.points.append(point)
        telemetry.event(
            "metric",
            session=self.session,
            turn=turn,
            value=point.value,
            best=self.history.best,
            kept=point.kept,
            error=point.error or None,
            rejected_by=point.rejected_by or None,
        )
        return point

    def status(self, point: MetricPoint, tried: str) -> str:
        assert self.history is not None
        files = ", ".join([*point.restored, *point.removed][:8])
        files = f" to {files}" if files else ""
        short = " ".join(tried.split())[:300] or "(no summary)"
        if point.kept:
            return METRIC_KEPT.format(
                previous=_fmt(self._previous or 0.0), value=_fmt(point.value or 0.0)
            )
        if point.rejected_by:
            return METRIC_REJECTED.format(
                why=point.rejected_by,
                files=files,
                best=_fmt(self.history.best),
                best_turn=self.history.best_turn,
                tried=short,
            )
        value = _fmt(point.value) if point.value is not None else f"nothing usable ({point.error})"
        return METRIC_REVERTED.format(
            value=value,
            best=_fmt(self.history.best),
            best_turn=self.history.best_turn,
            files=files,
            tried=short,
        )

    def stop(self) -> str | None:
        """Why the loop should end now, or None."""
        assert self.history is not None
        if self.reached(self.history.best):
            return "target"
        if self._stale >= self.plateau:
            return "plateau"
        return None

    async def settle(self) -> None:
        """Put the tree back at the best state, whatever happened. Idempotent."""
        if self._best is None:
            return
        current = await self.keeper.snapshot("metric · settle")
        if current.tree != self._best.tree:
            await self.keeper.revert(self._best, current)
