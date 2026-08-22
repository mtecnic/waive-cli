"""Cron scheduling tests.

``test_a_job_does_not_fire_twice_in_one_window`` guards the prior implementation's bug:
its tick fired every cron-expression job on every 30-second tick, because it never
compared the schedule against the last run.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ramp.cron.job import CronJob, JobStore, ScheduleError, normalise_schedule
from ramp.cron.scheduler import CronScheduler

#: A fixed instant well inside its schedule window, for tests that tick twice.
#:
#: `datetime.now(UTC)` is not safe here. These tests fire once, advance 30 seconds and
#: assert the job did not fire again -- which is only true while both ticks fall in the
#: same window. Run in the last 30 seconds of any hour, the second tick lands in the
#: next one and the job is legitimately due, so the suite failed for 30 seconds out of
#: every 3600: 0.83% of runs, on nothing but what time it happened to be.
MID_WINDOW = datetime(2026, 1, 1, 12, 30, 0, tzinfo=UTC)


class TestScheduleParsing:
    @pytest.mark.parametrize(
        ("given", "expected"),
        [
            ("hourly", "0 * * * *"),
            ("daily", "0 9 * * *"),
            ("30m", "*/30 * * * *"),
            ("2h", "0 */2 * * *"),
            ("*/15 * * * *", "*/15 * * * *"),
        ],
    )
    def test_shorthand_and_cron(self, given: str, expected: str) -> None:
        assert normalise_schedule(given) == expected

    @pytest.mark.parametrize("given", ["never", "99m", "0h", "* * *", ""])
    def test_invalid_schedules_are_rejected(self, given: str) -> None:
        with pytest.raises(ScheduleError):
            normalise_schedule(given)

    def test_error_names_the_valid_forms(self) -> None:
        with pytest.raises(ScheduleError, match="hourly"):
            normalise_schedule("whenever")


class TestDueness:
    def test_a_never_run_job_is_due(self) -> None:
        assert CronJob(name="j", prompt="p", schedule="hourly").is_due()

    def test_a_disabled_job_is_never_due(self) -> None:
        job = CronJob(name="j", prompt="p", schedule="hourly", enabled=False)
        assert not job.is_due()

    def test_a_job_does_not_fire_twice_in_one_window(self) -> None:
        """The prior implementation re-fired every job on every tick."""
        now = datetime(2026, 8, 16, 12, 30, tzinfo=UTC)
        job = CronJob(name="j", prompt="p", schedule="hourly")
        job.last_run = datetime(2026, 8, 16, 12, 0, tzinfo=UTC).isoformat()

        assert not job.is_due(now), "already ran for the 12:00 slot"

    def test_it_fires_again_in_the_next_window(self) -> None:
        job = CronJob(name="j", prompt="p", schedule="hourly")
        job.last_run = datetime(2026, 8, 16, 12, 0, tzinfo=UTC).isoformat()

        assert job.is_due(datetime(2026, 8, 16, 13, 5, tzinfo=UTC))

    def test_a_corrupt_last_run_does_not_wedge_the_job(self) -> None:
        job = CronJob(name="j", prompt="p", schedule="hourly")
        job.last_run = "not a date"
        assert job.is_due()

    def test_next_run_is_in_the_future(self) -> None:
        job = CronJob(name="j", prompt="p", schedule="hourly")
        assert job.next_run() > datetime.now(UTC)


class TestJobStore:
    def test_round_trip(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="nightly", prompt="review the diff", schedule="daily"))

        [loaded] = store.load()
        assert loaded.name == "nightly"
        assert loaded.schedule == "0 9 * * *"

    def test_remove_by_name_or_id(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        job = store.add(CronJob(name="j", prompt="p", schedule="daily"))

        assert store.remove(job.id)
        assert store.load() == []
        assert not store.remove("gone")

    def test_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert JobStore(tmp_path / "absent.json").load() == []

    def test_corrupt_file_does_not_raise(self, tmp_path: Path) -> None:
        path = tmp_path / "jobs.json"
        path.write_text("{not json", encoding="utf-8")
        assert JobStore(path).load() == []

    def test_a_malformed_entry_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        import json

        path = tmp_path / "jobs.json"
        path.write_text(
            json.dumps(
                [
                    {"name": "bad", "prompt": "p", "schedule": "not-a-schedule"},
                    {"name": "good", "prompt": "p", "schedule": "daily"},
                ]
            ),
            encoding="utf-8",
        )
        jobs = JobStore(path).load()
        assert [j.name for j in jobs] == ["good"]

    def test_unknown_fields_from_another_version_are_ignored(self, tmp_path: Path) -> None:
        import json

        path = tmp_path / "jobs.json"
        path.write_text(
            json.dumps([{"name": "j", "prompt": "p", "schedule": "daily", "future_field": 1}]),
            encoding="utf-8",
        )
        assert len(JobStore(path).load()) == 1


class TestScheduler:
    async def test_runs_a_due_job_and_records_it(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="do the thing", schedule="hourly"))

        seen: list[str] = []

        async def runner(job: CronJob) -> str:
            seen.append(job.prompt)
            return "finished"

        outcomes = await CronScheduler(store, runner).run_due()

        assert seen == ["do the thing"]
        assert outcomes[0].ok
        assert outcomes[0].output == "finished"

        [saved] = store.load()
        assert saved.run_count == 1
        assert saved.last_status == "ok"
        assert saved.last_run is not None

    async def test_a_job_is_not_run_twice(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="p", schedule="hourly"))

        calls = 0

        async def runner(job: CronJob) -> str:
            nonlocal calls
            calls += 1
            return ""

        scheduler = CronScheduler(store, runner)
        await scheduler.run_due(MID_WINDOW)
        await scheduler.run_due(MID_WINDOW + timedelta(seconds=30))

        assert calls == 1, "the second tick is in the same schedule window"

    async def test_a_failing_job_is_recorded_not_raised(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="p", schedule="hourly"))

        async def runner(job: CronJob) -> str:
            raise RuntimeError("the model was unreachable")

        outcomes = await CronScheduler(store, runner).run_due()

        assert not outcomes[0].ok
        assert "unreachable" in outcomes[0].error
        assert store.load()[0].last_status == "failed"

    async def test_a_failing_job_still_marks_last_run(self, tmp_path: Path) -> None:
        """Otherwise a broken job re-fires on every single tick forever."""
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="p", schedule="hourly"))

        async def runner(job: CronJob) -> str:
            raise RuntimeError("boom")

        scheduler = CronScheduler(store, runner)
        await scheduler.run_due(MID_WINDOW)
        outcomes = await scheduler.run_due(MID_WINDOW + timedelta(seconds=30))

        assert outcomes == []

    async def test_a_job_fires_again_once_the_window_turns_over(
        self, tmp_path: Path
    ) -> None:
        """The other half of the contract, and the boundary the wall-clock version used
        to cross by accident: a new window means genuinely due again."""
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="p", schedule="hourly"))
        calls = 0

        async def runner(job: CronJob) -> str:
            nonlocal calls
            calls += 1
            return ""

        scheduler = CronScheduler(store, runner)
        await scheduler.run_due(MID_WINDOW)
        await scheduler.run_due(MID_WINDOW + timedelta(hours=1))

        assert calls == 2

    async def test_disabled_jobs_are_skipped(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")
        store.add(CronJob(name="j", prompt="p", schedule="hourly", enabled=False))

        async def runner(job: CronJob) -> str:
            raise AssertionError("should not run")

        assert await CronScheduler(store, runner).run_due() == []

    async def test_start_and_stop_are_clean(self, tmp_path: Path) -> None:
        store = JobStore(tmp_path / "jobs.json")

        async def runner(job: CronJob) -> str:
            return ""

        scheduler = CronScheduler(store, runner, tick_seconds=0.05)
        await scheduler.start()
        await scheduler.stop()
