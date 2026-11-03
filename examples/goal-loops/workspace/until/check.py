#!/usr/bin/env python3
"""The stopping condition for `waive goal --until`: exit 0 once greeting.txt says hello.

`--until` runs this command after every turn, from the workspace root, through the
shell. Exit 0 means the goal is met and the loop stops; any other status is fed back
to the model as the reason it is not finished, so the message is worth writing.
"""

import sys
from pathlib import Path

target = Path("greeting.txt")

if not target.is_file():
    print("greeting.txt does not exist yet")
    sys.exit(1)

text = target.read_text(encoding="utf-8").strip()
if "hello" not in text.lower():
    print(f"greeting.txt says {text!r}, which does not contain 'hello'")
    sys.exit(1)

print("greeting.txt says hello")
