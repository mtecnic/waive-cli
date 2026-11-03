"""examples/cron: the job store, the CLI lines the README shows, and one due tick.

The scheduler is driven with an explicit `now` -- 2026-01-05 12:30 UTC, a Monday --
rather than the wall clock, so "the weekly job already ran this morning and the daily
one has never run" is a property of the fixtures rather than of the hour the suite
happens to start.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.cron import CronJob, job_store_for
from tests.examples.corpus import argv, assert_output, block, output
from tests.scripted import text_turn

EXAMPLE = "cron"
#: Monday 2026-01-05, after the 09:00 weekly fire the shipped job already recorded.
NOW = datetime(2026, 1, 5, 12, 30, tzinfo=UTC)
SHIPPED = "deps-check"


def _cron_store(home: Path):  # type: ignore[no-untyped-def]
    return job_store_for(home / "profiles" / "default" / "cron")


@pytest.fixture
def cron_example(scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """`install(*bodies)` -> the workspace, with the example's job store in place and
    the process standing in the workspace, which is what `waive cron add` records."""

    def install(*bodies: bytes) -> Path:
        ws = example_workspace(EXAMPLE)
        scripted_cli(EXAMPLE, *bodies, workspace=ws)
        monkeypatch.chdir(ws)
        return ws

    return install


def test_add_stores_the_job_and_normalises_the_schedule(
    cron_example, isolated_home: Path
) -> None:  # type: ignore[no-untyped-def]
    ws = cron_example()

    result = CliRunner().invoke(app, argv(block("cron", "add")))

    assert result.exit_code == 0, result.output
    assert_output(output("cron", "add"), result.output)
    jobs = _cron_store(isolated_home).load()
    assert [job.name for job in jobs] == [SHIPPED, "nightly"]
    nightly = jobs[1]
    assert nightly.schedule == "0 9 * * *", "`daily` is normalised to cron on the way in"
    assert nightly.workdir == str(ws.resolve()), "the current directory is recorded"
    assert nightly.deliver == "log" and nightly.run_count == 0


def test_an_unusable_schedule_is_refused_rather_than_stored(
    cron_example, isolated_home: Path
) -> None:  # type: ignore[no-untyped-def]
    """A job that can never fire is worse than no job: nothing reports it."""
    cron_example()
    args = argv(block("cron", "add"))
    args[args.index("-s") + 1] = "every other tuesday"

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2, result.output
    assert [job.name for job in _cron_store(isolated_home).load()] == [SHIPPED]


def test_list_shows_the_shipped_job_and_the_new_one(cron_example) -> None:  # type: ignore[no-untyped-def]
    cron_example()
    assert CliRunner().invoke(app, argv(block("cron", "add"))).exit_code == 0

    result = CliRunner().invoke(app, argv(block("cron", "list")))

    assert result.exit_code == 0, result.output
    assert_output(output("cron", "list"), result.output)


def test_running_a_job_by_name_delivers_its_output(
    cron_example, isolated_home: Path
) -> None:  # type: ignore[no-untyped-def]
    answer = "The lockfile was already current."
    cron_example(text_turn(answer))
    assert CliRunner().invoke(app, argv(block("cron", "add"))).exit_code == 0

    result = CliRunner().invoke(app, argv(block("cron", "now")))

    assert result.exit_code == 0, result.output
    assert_output(output("cron", "now"), result.output)
    # Once, not twice. `HeadlessRenderer(quiet=True)` streamed the text anyway and the
    # command then printed what `run` returned, so every job answered itself twice.
    assert result.output.count(answer) == 1, result.output
    log = isolated_home / "profiles" / "default" / "cron" / "logs" / "nightly.log"
    assert answer in log.read_text(encoding="utf-8")
    assert "ok" in log.read_text(encoding="utf-8").splitlines()[0]


async def test_a_due_job_runs_once_and_records_itself(
    example_workspace, isolated_home: Path
) -> None:  # type: ignore[no-untyped-def]
    """The tick, with the clock supplied: the daily job has never run and fires; the
    weekly one recorded a run after this morning's 09:00 and does not."""
    from ramp.cron import CronScheduler

    example_workspace(EXAMPLE)
    store = _cron_store(isolated_home)
    store.add(CronJob(name="nightly", prompt="Update the lockfile.", schedule="daily"))
    seen: list[str] = []

    async def runner(job: CronJob) -> str:
        seen.append(job.name)
        return "nothing to do"

    outcomes = await CronScheduler(store, runner).run_due(NOW)

    assert seen == ["nightly"], "the weekly job already ran in this window"
    assert [o.ok for o in outcomes] == [True]
    saved = {job.name: job for job in store.load()}
    assert saved["nightly"].run_count == 1 and saved["nightly"].last_status == "ok"
    assert saved[SHIPPED].run_count == 4, "untouched"


def test_the_shipped_store_is_what_the_loader_reads(isolated_home: Path) -> None:
    """The file block is a real job store, not a shape that only looks like one."""
    from tests.examples.corpus import EXAMPLES

    path = EXAMPLES / EXAMPLE / "home" / "profiles" / "default" / "cron" / "jobs.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    [job] = job_store_for(path.parent).load()

    assert job.name == SHIPPED and job.id == raw[0]["id"]
    assert job.schedule == raw[0]["schedule"], "already normalised, so loading is a no-op"
    assert not job.is_due(NOW), "it ran after this morning's fire"
