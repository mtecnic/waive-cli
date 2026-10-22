"""Skip and marker for tests that start Playwright Chromium.

CI installs Chromium and runs these. Locally, ``-m "not browser"`` deselects them,
and a missing install is a skip rather than a wall of launch errors.

Checked by path rather than by launching one: a skip that costs a browser start
is a skip nobody keeps.
"""

from __future__ import annotations

import pytest

from ramp.browser.probe import chromium_installed

needs_chromium = pytest.mark.skipif(
    not chromium_installed(),
    reason="chromium is not installed; run `playwright install chromium`",
)


def launches_browser(obj):  # type: ignore[no-untyped-def]
    """Marker plus skipif. Apply to a class or test that starts Chromium."""
    return pytest.mark.browser(needs_chromium(obj))
