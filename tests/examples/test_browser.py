"""examples/browser: the README's two runs against a real chromium.

The page is the example's own `page.html`, served from a socket on 127.0.0.1 by a
`ThreadingHTTPServer` -- the shape `tests/test_browser.py` uses -- so the snapshot the
model sees was produced by playwright reading a real DOM. Only the model is scripted;
its tool calls go through the CLI, the permission layer and the real browser session.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import EXAMPLES, argv, assert_output, block, output
from tests.examples.scripts import browser_open
from tests.scripted import text_turn, tool_turn

PAGE_DIR = EXAMPLES / "browser" / "workspace"


def _chromium_installed() -> bool:
    """Whether `playwright install chromium` has been run on this machine.

    Checked by path rather than by launching one: a skip that costs a browser start
    is a skip nobody keeps.
    """
    root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    return any(root.glob("chromium*/**/chrome")) or any(root.glob("chromium*/**/headless_shell"))


#: Per test, not module-wide: the README's snapshot cap is a claim about a constant and
#: is checked on a machine with no browser installed.
needs_chromium = pytest.mark.skipif(
    not _chromium_installed(), reason="chromium is not installed; run `playwright install chromium`"
)


@pytest.fixture
def browser_site() -> Iterator[str]:
    """`page.html` on a real socket. `http://` because the browser tool refuses
    `file://` -- that would read any path on disk past the permission checks."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(PAGE_DIR))
    handler.log_message = lambda *args, **kwargs: None  # type: ignore[method-assign]
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/page.html"  # type: ignore[index]
    finally:
        server.shutdown()
        server.server_close()


def _tool_messages(request: dict) -> list[str]:
    """What the tools told the model, in order, for the request that carried them."""
    return [str(m.get("content", "")) for m in request["messages"] if m.get("role") == "tool"]


@needs_chromium
def test_opening_a_page_returns_its_accessibility_tree(
    scripted_cli, example_workspace, browser_site: str
) -> None:  # type: ignore[no-untyped-def]
    ws = example_workspace("browser")
    provider = scripted_cli("browser", *browser_open(browser_site), workspace=ws)

    result = CliRunner().invoke(
        app, argv(block("browser", "open"), DIR=str(ws), URL=browser_site)
    )

    assert result.exit_code == 0, result.output
    assert_output(output("browser", "open"), result.output)
    # The snapshot went back to the model, and it is the address book: what it prints
    # is exactly what `click` and `type` accept.
    assert_output(output("browser", "snapshot"), _tool_messages(provider.requests[1])[-1])


@needs_chromium
def test_the_form_is_filled_by_role_and_name(
    scripted_cli, example_workspace, browser_site: str
) -> None:  # type: ignore[no-untyped-def]
    """Three calls, each a separate turn: the model sees the page again before it acts.
    Every one names the element the way the snapshot printed it. The README's block
    shows all three -- the first two return the form, so its title appears twice."""
    ws = example_workspace("browser")
    provider = scripted_cli(
        "browser",
        tool_turn(("c1", "browser", {"action": "goto", "url": browser_site})),
        tool_turn(
            ("c2", "browser", {"action": "type", "role": "textbox", "name": "Message",
                               "text": "the build is red"})
        ),
        tool_turn(("c3", "browser", {"action": "click", "role": "button", "name": "Send"})),
        text_turn("sent"),
        workspace=ws,
    )

    result = CliRunner().invoke(
        app, argv(block("browser", "send"), DIR=str(ws), URL=browser_site)
    )

    assert result.exit_code == 0, result.output
    assert_output(output("browser", "send"), result.output)
    assert provider.turns == 4
    last = _tool_messages(provider.requests[-1])[-1]
    assert "the build is red" in last, "the page echoed what was typed into the field"
    assert 'button "Send"' not in last, "the form was replaced by its confirmation"
    summaries = [line for line in result.output.splitlines() if "✓" in line]
    assert len(summaries) == 3, f"the README shows one ✓ per call: {result.output}"


def test_the_readme_names_the_real_snapshot_cap() -> None:
    """The cut is real and the number is `MAX_SNAPSHOT_CHARS`.

    A prose number is exactly what drifts: the README said 20,000 against a constant of
    12,000, and nothing failed. Both spellings are checked because the README writes the
    figure with a thousands separator and the note the tool appends does too.
    """
    from ramp.browser.session import MAX_SNAPSHOT_CHARS

    text = (EXAMPLES / "browser" / "README.md").read_text(encoding="utf-8")
    assert f"{MAX_SNAPSHOT_CHARS:,}" in text, "the README names some other cap"
    assert re.search(r"\b\d[\d,]*\b characters", text), "the cap is stated in characters"
    for wrong in re.findall(r"\b(\d[\d,]*) characters\b", text):
        assert wrong == f"{MAX_SNAPSHOT_CHARS:,}", f"{wrong} is not the cap"


@needs_chromium
def test_the_browser_is_withheld_in_plan_mode(
    scripted_cli, example_workspace, browser_site: str
) -> None:  # type: ignore[no-untyped-def]
    """`mutates=True` is what does it: plan mode withholds the mutating tools outright
    rather than asking, so the model is never offered a browser it could click with."""
    ws = example_workspace("browser")
    offered = scripted_cli("browser", *browser_open(browser_site), workspace=ws)
    CliRunner().invoke(app, argv(block("browser", "open"), DIR=str(ws), URL=browser_site))
    assert "browser" in offered.tools_offered()

    planning = scripted_cli(
        "browser", text_turn("I would open the page and read the form."), workspace=ws
    )
    result = CliRunner().invoke(app, ["run", "--plan", "-C", str(ws), "look at the form"])

    assert result.exit_code == 0, result.output
    assert "browser" not in planning.tools_offered()
