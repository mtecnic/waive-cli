"""The dial position, remembered per workspace (`permission.remember_mode`).

Off by default: a mode is a statement about how much rope one session gets, and
waking up in AUTO because of a choice made last week is a surprise the user should
have opted into. When on, the last non-plan mode chosen in the TUI for a workspace
is restored the next time the TUI opens there -- unless a flag (`--auto`, `--safe`,
`--plan`) says otherwise. Plan mode is never restored: it is entered for a task.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

FILE = "modes.json"


def _key(workdir: Path) -> str:
    return os.path.realpath(workdir)


def load(root: Path, workdir: Path) -> str | None:
    """The mode name last saved for ``workdir``, or None."""
    try:
        data = json.loads((root / FILE).read_text())
    except (OSError, ValueError):
        return None
    value = data.get(_key(workdir)) if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def save(root: Path, workdir: Path, mode: str) -> None:
    """Record ``mode`` for ``workdir``. Bookkeeping: a failure changes nothing."""
    path = root / FILE
    with contextlib.suppress(OSError, ValueError):
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[_key(workdir)] = mode
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(path)
