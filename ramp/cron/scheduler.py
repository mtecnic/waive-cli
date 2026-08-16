"""Cron scheduler (ARCH.md §12).

Runs due jobs on a tick. Two things the prior implementation got wrong:

- Its tick fired *every* cron-expression job on every 30s tick, because it never
  compared the schedule against the last run. ``CronJob.is_due`` does that here, and a
  test asserts a job does not fire twice in one window.
- Jobs run with a non-interactive permission manager. A scheduled job has nobody to
  answer a prompt, so "ask" must resolve to a clean refusal rather than hanging.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ramp.cron.delivery import DeliveryTarget, deliver
from ramp.cron.job import CronJob, JobStore
from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_TICK = 30.0

# Runs one job, returning the agent's final text.
JobRunner = Callable[[CronJob], Awaitable[str]]


@dataclass(slots=True)
class JobOutcome:
    job_id: str
    name: str
    ok: bool
    output: str = ""
    error: str = ""
    ran_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class CronScheduler:
    """Polls for due jobs and runs them."""

    def __init__(
        self,
        store: JobStore,
        runner: JobRunner,
        *,
        tick_seconds: float = DEFAULT_TICK,
    ) -> None:
        self.store = store
        self.runner = runner
        self.tick_seconds = tick_seconds
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def run_due(self, now: datetime | None = None) -> list[JobOutcome]:
        """Run every job that is due. Returns what happened."""
        now = now or datetime.now(UTC)
        outcomes: list[JobOutcome] = []

        for job in self.store.load():
            if not job.is_due(now):
                continue
            outcomes.append(await self.run_job(job, now))
        return outcomes

    async def run_job(self, job: CronJob, now: datetime | None = None) -> JobOutcome:
        """Run one job and record the result, whatever happens."""
        now = now or datetime.now(UTC)
        log.info("running cron job %s (%s)", job.name, job.id)

        try:
            output = await self.runner(job)
            outcome = JobOutcome(job.id, job.name, ok=True, output=output)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("cron job %s failed", job.name)
            outcome = JobOutcome(job.id, job.name, ok=False, error=str(exc))

        # A job nobody is watching has done nothing useful unless its output lands
        # somewhere. Delivery failure is logged, never fatal.
        await deliver(
            DeliveryTarget.parse(job.deliver),
            job.name,
            outcome.output or outcome.error,
            ok=outcome.ok,
            cron_dir=self.store.path.parent,
        )

        # Recorded before returning so a job cannot re-fire on the next tick.
        job.last_run = now.isoformat()
        job.last_status = "ok" if outcome.ok else "failed"
        job.run_count += 1
        self.store.update(job)
        return outcome

    async def start(self) -> None:
        if self._task is None:
            self._stopping.clear()
            self._task = asyncio.create_task(self._loop(), name="cron")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cron tick failed")

            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.tick_seconds)
            except TimeoutError:
                continue


def job_store_for(cron_dir: Path) -> JobStore:
    return JobStore(cron_dir / "jobs.json")
