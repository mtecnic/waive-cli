"""Scheduled job definitions (ARCH.md §12)."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from croniter import croniter

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

# Shorthand intervals accepted in place of a cron expression.
_SHORTHAND = {
    "hourly": "0 * * * *",
    "daily": "0 9 * * *",
    "weekly": "0 9 * * 1",
    "weekdays": "0 9 * * 1-5",
}


class ScheduleError(ValueError):
    """A schedule expression could not be understood."""


def normalise_schedule(expression: str) -> str:
    """Turn shorthand or a simple interval into a cron expression."""
    expression = expression.strip().lower()

    if expression in _SHORTHAND:
        return _SHORTHAND[expression]

    # "30m" / "2h" -> the nearest cron equivalent.
    if expression and expression[-1] in "mh" and expression[:-1].isdigit():
        value = int(expression[:-1])
        if expression[-1] == "m":
            if not 1 <= value <= 59:
                raise ScheduleError("minute intervals must be between 1 and 59")
            return f"*/{value} * * * *"
        if not 1 <= value <= 23:
            raise ScheduleError("hour intervals must be between 1 and 23")
        return f"0 */{value} * * *"

    if not croniter.is_valid(expression):
        raise ScheduleError(
            f"{expression!r} is not a cron expression or a shorthand "
            f"({', '.join(_SHORTHAND)}, or forms like '30m' / '2h')"
        )
    return expression


@dataclass(slots=True)
class CronJob:
    """A prompt run on a schedule.

    The prompt must be self-contained: nobody is watching, so it cannot ask questions.
    """

    name: str
    prompt: str
    schedule: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    workdir: str | None = None
    model: str | None = None
    profile: str = "default"
    # Where the result goes: "log", "file:/path", or "command:notify-send ramp".
    deliver: str = "log"
    # Whether the run may earn extra iteration blocks past the per-turn ceiling.
    # Off by default: an unattended job that cannot finish in one budget is usually a
    # job that needs narrowing, and a runaway one costs real GPU-hours with nobody
    # watching. Per-job, because "this nightly refactor genuinely needs the room" is a
    # decision about one job, not a machine-wide dial.
    extend: bool = False
    enabled: bool = True
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    last_run: str | None = None
    last_status: str | None = None
    run_count: int = 0

    def __post_init__(self) -> None:
        self.schedule = normalise_schedule(self.schedule)

    def next_run(self, after: datetime | None = None) -> datetime:
        base = after or datetime.now(UTC)
        return croniter(self.schedule, base).get_next(datetime)

    def is_due(self, now: datetime | None = None) -> bool:
        """Whether the job should run at ``now``.

        Based on the previous fire time relative to the last run, so a job is not
        skipped merely because the scheduler tick did not land on the exact minute.
        """
        if not self.enabled:
            return False
        now = now or datetime.now(UTC)

        previous = croniter(self.schedule, now).get_prev(datetime)
        if self.last_run is None:
            return True
        try:
            last = datetime.fromisoformat(self.last_run)
        except ValueError:
            return True
        return last < previous

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CronJob:
        """Build from stored JSON, ignoring fields written by another version."""
        known = set(cls.__slots__)
        return cls(**{k: v for k, v in payload.items() if k in known})  # type: ignore[arg-type]


class JobStore:
    """Jobs persisted as one JSON file per profile."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[CronJob]:
        if not self.path.is_file():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("could not read cron jobs from %s: %s", self.path, exc)
            return []
        if not isinstance(payload, list):
            return []

        jobs = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            try:
                jobs.append(CronJob.from_dict(entry))
            except (TypeError, ScheduleError) as exc:
                log.warning("skipping malformed cron job: %s", exc)
        return jobs

    def save(self, jobs: list[CronJob]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: a torn write here is not a recoverable cache but the schedule itself,
        # and a half-written file is lost permanently.
        atomic_write_bytes(
            self.path,
            json.dumps([job.to_dict() for job in jobs], indent=2).encode("utf-8"),
        )

    def add(self, job: CronJob) -> CronJob:
        jobs = self.load()
        jobs.append(job)
        self.save(jobs)
        return job

    def remove(self, job_id: str) -> bool:
        jobs = self.load()
        remaining = [j for j in jobs if j.id != job_id and j.name != job_id]
        if len(remaining) == len(jobs):
            return False
        self.save(remaining)
        return True

    def update(self, job: CronJob) -> None:
        jobs = [job if j.id == job.id else j for j in self.load()]
        self.save(jobs)

    def get(self, job_id: str) -> CronJob | None:
        return next((j for j in self.load() if j.id == job_id or j.name == job_id), None)
