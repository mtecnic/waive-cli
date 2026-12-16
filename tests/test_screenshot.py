"""The README's screenshot is drawn by the app, and must still look like the app.

`scripts/screenshot.py` renders docs/screenshot.svg from a real TUI session. An image
that drifted from what the TUI draws would advertise a product that no longer exists,
so the text the app owns -- the wordmark's tagline, the mode badge and its summary, the
prompt's placeholder -- is read back out of the SVG and compared with the code.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

SVG = Path(__file__).resolve().parent.parent / "docs" / "screenshot.svg"


def _text() -> str:
    raw = SVG.read_text(encoding="utf-8")
    rows = re.findall(r"<text[^>]*>(.*?)</text>", raw, flags=re.S)
    return html.unescape("".join(rows)).replace("\xa0", " ")


def test_the_screenshot_exists_and_is_linked() -> None:
    assert SVG.exists(), "docs/screenshot.svg is missing: run scripts/screenshot.py"
    readme = (SVG.parent.parent / "README.md").read_text(encoding="utf-8")
    assert "docs/screenshot.svg" in readme


def test_it_still_shows_what_the_app_draws() -> None:
    from ramp.tui import modes, splash
    from ramp.tui.input import PromptInput

    text = _text()
    assert splash.TAGLINE in text, "the wordmark's tagline changed: re-render the screenshot"
    auto = modes.spec_for(modes.Mode.AUTO)
    assert auto.summary.split(" — ")[0] in text, "the AUTO summary changed: re-render"
    assert any(opening in text for opening in PromptInput.OPENINGS), (
        "the prompt's placeholder changed: re-render"
    )
