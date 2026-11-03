#!/usr/bin/env python3
"""The condition `waive run --until` retries against: greeting.txt must say hello.

Exit 0 means done, and `--until` checks it before the first attempt as well as after
each one -- asking a model to fix working code is how working code stops working.
Anything printed here is handed back to the model verbatim on the next attempt, so
the message says what is wrong rather than that something is.
"""

from __future__ import annotations

import sys
from pathlib import Path

TARGET = Path("greeting.txt")


def main() -> int:
    if not TARGET.is_file():
        print(f"{TARGET} does not exist")
        return 1
    text = TARGET.read_text(encoding="utf-8").strip()
    if "hello" not in text.lower():
        print(f"{TARGET} says {text!r}, which does not contain 'hello'")
        return 1
    print(f"{TARGET} says {text!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
