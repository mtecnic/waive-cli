#!/usr/bin/env python3
"""The measurement for `waive goal --metric`: print one number on stdout.

A real benchmark would time something. This one reads a number out of a file next to
it, so the example is deterministic; everything around it -- the baseline, keeping a
turn that improved the number, reverting one that did not -- is the same either way.

waive reads the last number on stdout, so a line of context before it is fine.
"""

from pathlib import Path

print(Path(__file__).with_name("data.txt").read_text(encoding="utf-8").strip())
