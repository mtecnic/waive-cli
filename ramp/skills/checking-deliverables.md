---
name: checking-deliverables
description: Verify a report, dataset or document the way tests verify code
triggers: report, summary, dataset, csv, document, deck, analysis, deliverable
---

# Verifying work that has no test suite

For code, "done" has a command: the tests pass. For a report, a dataset, a migration
plan or a slide deck there is no such command, so "done" quietly becomes "I finished
writing it" — which is the moment wrong output ships looking finished.

This is the substitute. It is worse than a test suite and much better than nothing.

## When to use this

Before handing over anything that is not source code: a written answer someone will act
on, a generated file, a summary of many inputs, a set of numbers.

Not for: code changes (run the tests), or a direct answer to a direct question.

## Steps

1. **Re-read the request and list what was actually asked for.** Compare against what
   you produced, item by item. Work drifts toward what was interesting rather than what
   was wanted, and the drift is invisible from inside the draft.

2. **Check every number against its source, not against your draft.** Recompute at least
   one from the raw input:

   ```bash
   wc -l data.csv                 # the row count you claimed
   awk -F, 'NR>1 {s+=$3} END {print s}' data.csv
   ```

   A total copied from an earlier paragraph of your own output is not verified; it is
   repeated. Percentages that do not sum, counts that exceed the population, and a mean
   outside the min–max are the three that get caught this way.

3. **Open what you wrote, as a file, from disk.** Not the buffer you composed.

   ```bash
   head -20 out.csv && tail -5 out.csv       # header present? trailing newline? quoting?
   python -c "import json;json.load(open('out.json'))" && echo valid
   python -c "import csv;print(len(list(csv.reader(open('out.csv')))))"
   ```

   Truncation, a doubled header, `NaN` written as a literal, and a file that is 0 bytes
   because the write happened before the flush all look fine from the inside.

4. **Name your sources, and mark what you could not verify.** Every claim should trace
   to a file, a command, or a URL you actually read. Anything you inferred gets said as
   inference. `grounded-citations` is the longer form of this step when the work is
   research.

5. **State the shape of the output in one line, and check it holds.** "1,284 rows, 6
   columns, 3 with nulls, covering 2026-01 to 2026-09." Now a truncated run is obvious
   at a glance instead of plausible.

6. **Say what you did not do.** Scope you dropped, data you could not reach, a section
   left thin. A deliverable with its gaps named is usable; one that hides them is a trap
   for whoever acts on it.

## Verification

The deliverable is done when you can answer all four without re-reading it:

- Where did each number come from?
- What is the row/section/page count, and does it match the source?
- Which parts are inference rather than fact?
- What was asked for and is not here?

## Pitfalls

- **The summary that summarises your summary.** Compressing your own draft twice
  amplifies whatever was wrong in the first pass. Go back to the source for the second.
- **A large result that was spilled to disk.** Tool output over the cap becomes a path;
  reading the head of a spill and treating it as the whole is how "no errors found"
  gets reported from the first 2,000 characters of a file that has thousands.
- **Averages over a filtered set, described as overall.** State the denominator every
  time. This is the single most common wrong number in generated analysis.
- **Dates and encodings.** `2026-09-05` vs `09/05/2026`, a BOM in a CSV header that
  makes the first column unmatchable, CRLF where the reader expects LF.
- **Empty is a result and reads as success.** A query returning nothing, a glob matching
  nothing, a filter excluding everything. Zero rows must be reported as zero rows, not
  as a clean run.
- **Writing outside the workspace.** A deliverable is a file; if it lands in the scratch
  directory it will be pruned on the age policy, and it is left out of the changed-file
  list, so the user is never told it exists.
