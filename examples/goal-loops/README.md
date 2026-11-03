---
title: Goal loops
tags: [loops, headless, automation]
needs: [git]
tested-by: tests/examples/test_goal_loops.py
---
# Goal loops

## What

`waive run` answers once. `waive goal` keeps taking turns until something says it is
finished, and the whole question is what that something is. Two of the three answers
are objective and are what this example shows: `--until` runs a command and stops when
it exits 0; `--metric` runs a command that prints a number, measures after every turn,
and keeps the turn only when the number improved -- reverting the working tree when it
did not. Without either, Waive spends a turn of its own asking the model to judge, which
is the weakest of the three and the reason the other two exist.

`--metric` needs a git repository: reverting a turn is a checkpoint restore, and
`waive goal` refuses with `--metric needs a git repository` outside one. The baseline is
snapshotted before turn 1 and its row id is printed at the end, so `waive undo <id>`
puts the tree back where the loop started.

## Files

- [workspace/until/check.py](workspace/until/check.py) -- the `--until` condition:
  exit 1 until `greeting.txt` says hello, printing why
- [workspace/metric/bench.py](workspace/metric/bench.py) -- the `--metric` command:
  prints one number on stdout
- [workspace/metric/data.txt](workspace/metric/data.txt) -- the number it prints,
  starting at `10`

Copy `workspace/` into your project. `<DIR>` in the commands below is that directory;
run `waive goal` from inside the project and drop `-C` entirely.

## Run

The loop stops when the command exits 0, not when the model says so. Turn 1 here
changes nothing, `check.py` exits 1 and its message goes back to the model as the
reason; turn 2 writes the file and the loop ends.

The `output` blocks below are the run's real lines, checked in order. A line that is
just `…` stands for output the block does not check, and a line that stops early stops
where the value moves -- a duration, a generated id, today's date.

```bash run id=until
waive goal "write hello into greeting.txt" -C <DIR> --until "python3 until/check.py"
```

```text output id=until
goal: write hello into greeting.txt
up to 25 turns · until `python3 until/check.py` passes

Nothing written yet.
…
— turn 1 not yet —
▸ write_file
  checkpoint 0563d48c9b85 (3 files)
▸ write_file
  ✓ created greeting.txt (1 lines, 6 bytes)
done
changed: greeting.txt
…
— turn 2 verified —

goal met after 2 turns · changed 1: greeting.txt
```

The `…` lines are the per-turn counters (`2 steps · 0.0s · context 1%`) and the `(7ms)`
each tool call carries.

With `--metric` the goal is a number. `--minimize` says lower is better -- one of
`--minimize` or `--maximize` is required, because a default direction would silently
revert every good turn -- and `--target 3` stops the loop as soon as the number
reaches 3. Below, three turns write 5, then 9 plus a stray `extra.txt`, then 3. The
middle turn is not an improvement, so both of its files go: `data.txt` is restored and
`extra.txt` is deleted.

```bash run id=metric
waive goal "lower the number in metric/data.txt" -C <DIR> \
    --metric "python3 metric/bench.py" --minimize --target 3
```

```text output id=metric
goal: lower the number in metric/data.txt
up to 25 turns · minimize `python3 metric/bench.py` · baseline 10 · target ≤ 3 ·
stop after 3 turns without improvement

▸ write_file
  checkpoint 0563d48c9b85 (3 files)
▸ write_file
  ✓ overwrote metric/data.txt (1 lines, 2 bytes)
set 5
changed: metric/data.txt
…
— turn 1 · 5 · kept (best 5 at turn 1) —
…
  ✓ overwrote metric/data.txt (1 lines, 2 bytes)
  ✓ created extra.txt (1 lines, 5 bytes)
set 9
changed: metric/data.txt, extra.txt
…
— turn 2 · 9 · reverted (best 5 at turn 1) —
…
— turn 3 · 3 · kept (best 3 at turn 3) —

goal met after 3 turns · changed 2: metric/data.txt, extra.txt · best 3 at turn
3 (baseline 10, -70.0%) · 2 kept, 1 reverted · target reached
back to where the loop started: waive undo 1
```

The summary wraps at 80 columns, which is where `best 3 at turn` and `3 (baseline 10,
-70.0%)` come apart. `waive undo 1` is the baseline snapshot taken before turn 1.

## What to expect

- **Exit code.** 0 when the loop stopped because the goal was met, or because a
  measured loop improved the number and then ran out of turns; 1 otherwise. A
  headless caller can branch on it.
- **The tree ends at the best state measured**, not at the last one. After the run
  above `metric/data.txt` holds `3` and `extra.txt` does not exist, even though a turn
  created it.
- **The metric command's own files are guarded.** `guarded_paths` in
  `ramp/agent/metric.py` treats every token of the command that resolves to a file in
  the workspace as untouchable, so a turn that edits `metric/bench.py` is rejected with
  `rejected: it changed metric/bench.py · reverted` before the number is even read.
  Optimising the benchmark instead of the code is the failure mode this closes.
- **Stopping conditions are reported by name**: `goal met`, `plateau`, `turn budget
  exhausted`, `no progress`, `cancelled`, `failed`. `--plateau N` (default 3) ends a
  measured loop after N turns without improvement.
- Ctrl-C settles the loop before exiting: the actor is cancelled, then the tree is
  returned to the best state, then `cancelled; the tree is at the best state measured`
  is printed.

## Variations

Any command works as the condition, including the test suite. This one needs a model
that can actually fix the failures, so it is not run by the suite:

```bash doc reason=live-model
waive goal "make the failing tests pass" --until "pytest -q" --turns 10
```

`--metric` without `--target`: the loop runs its turn budget and stops early after
`--plateau` turns that did not improve the number.

```bash doc reason=illustrative
waive goal "speed up the parser" --metric "python3 bench.py" --minimize --plateau 5
```

Verified by `test_until_stops_when_the_command_passes`,
`test_until_feeds_the_check_output_back_to_the_model`,
`test_metric_keeps_only_the_turns_that_improved`,
`test_metric_guards_the_benchmark_itself`, `test_a_direction_is_required`.
