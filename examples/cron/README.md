---
title: Cron
tags: [automation, headless]
needs: [none]
tested-by: tests/examples/test_cron.py
---
# Cron

## What

A scheduled job is a prompt, a schedule and a working directory. `ramp cron add`
stores it, `ramp cron run` runs whatever is due, and `ramp cron list` shows what is
waiting. There is no daemon: `ramp cron run` is a one-shot command, meant for a systemd
timer, a launchd plist or a line in the system crontab -- and `--watch` is the version
that stays running and polls, for a machine that is already up.

Two things follow from nobody being there. The prompt must be self-contained, because
the job cannot ask a question: it runs with a non-interactive permission manager, where
an `ask` is a clean refusal rather than a hang. And the answer has to land somewhere,
which is what `--deliver` is for -- by default a per-job log file under the profile's
`cron/logs/`.

## Files

- [home/profiles/default/cron/jobs.json](home/profiles/default/cron/jobs.json) --
  the job store: one JSON file per profile, written atomically because a torn write
  here loses the schedule itself rather than a cache

Copy it to `~/.ramp/profiles/default/cron/jobs.json`, or just run `ramp cron add` and
let it be written for you.

```json file=home/profiles/default/cron/jobs.json
[
  {
    "name": "deps-check",
    "prompt": "List the dependencies with newer releases available and say which look safe to take.",
    "schedule": "0 9 * * 1",
    "id": "7f3c1a02",
    "workdir": "/srv/projects/inventory",
    "model": null,
    "profile": "default",
    "deliver": "log",
    "extend": false,
    "enabled": true,
    "created_at": "2025-12-01T09:00:00+00:00",
    "last_run": "2026-01-05T09:00:12+00:00",
    "last_status": "ok",
    "run_count": 4
  }
]
```

## Run

`--schedule` takes a cron expression or a shorthand: `hourly`, `daily`, `weekly`,
`weekdays`, or an interval like `30m` or `2h`. Each is normalised to cron on the way
in, which is why the stored `daily` reads `0 9 * * *`. An expression that is neither
is refused with exit 2 rather than stored and never fired.

```bash run id=add
ramp cron add nightly "Update the dependency lockfile and report what changed." -s daily
```

```text output id=add
✓ nightly
…
```

The whole line is `✓ nightly (5c923a5b) — next run 2026-09-09 09:00`. The `output`
blocks here are the command's real lines, checked in order; a line of `…` stands for
output the block does not check, and a line stops early where the value moves -- an id
generated when the job is added, a next run computed from today.

The job is added with the current directory as its working directory; `-C` sets a
different one.

```bash run id=list
ramp cron list
```

```text output id=list
 id        name        schedule   next run     runs  last
 7f3c1a02  deps-check  0 9 * * 1
 nightly     0 9 * * *
```

Each row carries `next run`, `runs` and `last` after the columns shown: the shipped job
reads `09-14 09:00     4  ok` and the new one `09-09 09:00     0  —`. The `nightly` row
starts with its generated id, which is why the block picks that row up at the name.

Naming a job runs it now, whatever its schedule says -- the way to find out what the
prompt actually does before leaving it unattended. The job's own working directory is
used, not the one you are standing in.

```bash run id=now
ramp cron run nightly
```

```text output id=now
The lockfile was already current.
The lockfile was already current.
```

The answer really is printed twice: the headless renderer prints it as the turn
streams, and `ramp cron run` prints the delivered text again once the job finishes.

## What to expect

- **`ramp cron run` with no argument runs what is due and exits**, printing one line
  per job; `nothing due` when there is none. That is the line to put in a timer.
- **A job does not fire twice in one window.** `CronJob.is_due` compares the last run
  against the schedule's previous fire time, so a tick at 09:00:30 does not re-run a
  09:00 job. The last run is recorded even when the job failed, or a broken job would
  re-fire on every tick forever.
- **A failure is recorded, not raised.** The outcome carries the error, `last_status`
  becomes `failed`, and the other due jobs still run.
- **The output is delivered.** With the default `log` target it is appended to
  `~/.ramp/profiles/<profile>/cron/logs/<job>.log` with a timestamp and `ok` or
  `FAILED`. Delivery failure is logged and never loses the run.
- `ramp cron remove <id-or-name>` removes a job; the name works as well as the id.

## Variations

`--watch` polls every 30 seconds instead of exiting, for a session you leave running.
It is not run by the suite because it never returns on its own:

```bash doc reason=long-running
ramp cron run --watch
```

`--deliver` sends the result somewhere other than the log: `file:/path` overwrites a
file with the latest result, `command:...` pipes it into a command's stdin.

```bash doc reason=illustrative
ramp cron add digest "Summarise today's commits." -s 2h --deliver file:/tmp/ramp-digest.md
```

Verified by `test_add_stores_the_job_and_normalises_the_schedule`,
`test_list_shows_the_shipped_job_and_the_new_one`,
`test_running_a_job_by_name_delivers_its_output`,
`test_a_due_job_runs_once_and_records_itself`.
