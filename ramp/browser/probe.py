"""Whether a browser can actually start on this machine.

``check_fn`` is a zero-argument probe the registry caches. It must not launch
Chromium -- a skip that costs a browser start is a skip nobody keeps -- so this
looks at the Playwright package and the on-disk browser directory, the same
paths ``playwright install chromium`` writes.
"""

from __future__ import annotations

import os
from pathlib import Path


def chromium_installed() -> bool:
    """Whether ``playwright install chromium`` has been run on this machine."""
    root = Path(
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright"
    )
    return any(root.glob("chromium*/**/chrome")) or any(
        root.glob("chromium*/**/headless_shell")
    )


def browser_available() -> bool:
    """Playwright imports and Chromium is on disk. Cheap enough to run every turn."""
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return chromium_installed()
