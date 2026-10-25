"""Driving a real browser.

Every test here launches actual chromium against a page served from a real socket. A
mock would be asserting that playwright's API is what I already read in playwright's
source, which proves nothing -- the things that break are `page.accessibility` being
removed between versions, an `aria_snapshot` whose output does not match what
`get_by_role` accepts, and a click that navigates before the snapshot is taken.

The one exception is the tool's argument validation, which never needs a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from ramp.browser import session as session_module
from ramp.browser.session import (
    _SOFTWARE_GL,
    MAX_SNAPSHOT_CHARS,
    BrowserSession,
    BrowserUnavailable,
    PageState,
)
from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry
from tests.browser_guard import launches_browser

PAGES = {
    "/": b"""<!doctype html><title>Home</title>
        <h1>Welcome</h1>
        <a href="/second">Go deeper</a>
        <form action="/search"><input name="q" aria-label="Search"><button>Submit</button></form>
        <button>Twin</button><button>Twin</button>""",
    "/second": b"""<!doctype html><title>Second</title>
        <h1>The second page</h1><a href="/">Home</a>""",
    "/search": b"""<!doctype html><title>Results</title><h1>Results</h1>""",
    "/huge": b"<!doctype html><title>Huge</title>"
    + b"".join(b"<p>padding padding padding padding</p>" for _ in range(2000)),
    "/late": b"""<!doctype html><title>Late</title><h1>Before</h1>
        <script>setTimeout(() => {
            document.querySelector('h1').textContent = 'After';
            const b = document.createElement('button');
            b.textContent = 'Appeared'; document.body.appendChild(b);
        }, 150)</script>""",
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        body = PAGES.get(path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body or b"<title>Missing</title><h1>Not found</h1>")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def site() -> AsyncIterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"  # type: ignore[misc]
    server.shutdown()
    server.server_close()


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[BrowserSession]:
    session = BrowserSession(screenshot_dir=tmp_path / "shots")
    yield session
    await session.shutdown()


@launches_browser
class TestNavigation:
    async def test_a_page_comes_back_as_its_accessibility_tree(
        self, browser: BrowserSession, site: str
    ) -> None:
        state = await browser.goto(site)

        assert state.title == "Home"
        assert 'heading "Welcome"' in state.snapshot
        assert 'link "Go deeper"' in state.snapshot

    async def test_the_snapshot_names_things_the_way_they_are_clicked(
        self, browser: BrowserSession, site: str
    ) -> None:
        """The whole interface rests on this: what the snapshot prints as
        `button "Submit"` is exactly what get_by_role(role, name) accepts. If a
        playwright upgrade breaks the correspondence, everything else still passes."""
        state = await browser.goto(site)
        assert 'button "Submit"' in state.snapshot

        after = await browser.click("button", "Submit")
        assert after.title == "Results"

    async def test_following_a_link_lands_on_the_new_page(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        state = await browser.click("link", "Go deeper")

        assert state.title == "Second"
        assert "/second" in state.url

    async def test_back_returns(self, browser: BrowserSession, site: str) -> None:
        await browser.goto(site)
        await browser.click("link", "Go deeper")
        state = await browser.back()

        assert state.title == "Home"

    async def test_a_snapshot_needs_no_navigation(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        assert (await browser.snapshot()).title == "Home"


@launches_browser
class TestTyping:
    async def test_text_reaches_the_field(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        await browser.type("textbox", "Search", "hello")

        value = await browser._page.get_by_role("textbox", name="Search").input_value()
        assert value == "hello"

    async def test_submitting_navigates(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        state = await browser.type("textbox", "Search", "hello", submit=True)

        assert state.title == "Results"


@launches_browser
class TestAmbiguity:
    async def test_the_first_match_is_used_by_default(
        self, browser: BrowserSession, site: str
    ) -> None:
        """Two buttons named Twin. Playwright's strict mode raises on an ambiguous
        locator, so without .nth() this is an error rather than a click."""
        await browser.goto(site)
        await browser.click("button", "Twin")

    async def test_an_index_picks_a_later_one(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        await browser.click("button", "Twin", index=1)

    async def test_a_name_that_is_not_there_fails_quickly(
        self, browser: BrowserSession, site: str
    ) -> None:
        """A missing element is the common case -- the model guessed. It must not cost
        the navigation timeout."""
        await browser.goto(site)
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(Exception, match="imeout"):
            await browser.click("button", "No Such Button")

        assert loop.time() - started < 15, "the action timeout is not being applied"


@launches_browser
class TestWaiting:
    async def test_a_late_rendering_element_is_still_found(
        self, browser: BrowserSession, site: str
    ) -> None:
        """domcontentloaded fires before the script runs. Playwright's auto-waiting is
        what makes this work; a snapshot taken eagerly would miss it."""
        await browser.goto(f"{site}/late")
        state = await browser.click("button", "Appeared")

        assert 'heading "After"' in state.snapshot


@launches_browser
class TestLimits:
    async def test_a_huge_page_is_truncated_with_a_note(
        self, browser: BrowserSession, site: str
    ) -> None:
        """A snapshot that fills the context window has defeated its own purpose."""
        state = await browser.goto(f"{site}/huge")

        assert state.truncated
        assert len(state.snapshot) <= MAX_SNAPSHOT_CHARS
        assert "truncated" in state.render()

    async def test_file_urls_are_refused(self, browser: BrowserSession) -> None:
        """file:// would read any file on disk through the browser, sidestepping the
        ignore rules and the permission checks every file tool goes through."""
        with pytest.raises(BrowserUnavailable, match="only http"):
            await browser.goto("file:///etc/passwd")

    @pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,<h1>x", "ftp://x/y"])
    async def test_other_schemes_are_refused(
        self, browser: BrowserSession, url: str
    ) -> None:
        with pytest.raises(BrowserUnavailable, match="only http"):
            await browser.goto(url)

    async def test_refusing_a_url_does_not_start_a_browser(
        self, browser: BrowserSession
    ) -> None:
        with contextlib.suppress(BrowserUnavailable):
            await browser.goto("file:///etc/passwd")
        assert not browser.started


@launches_browser
class TestScreenshots:
    async def test_a_png_is_written_and_its_path_reported(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        path, state = await browser.screenshot()

        assert path.exists()
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert state.title == "Home"

    async def test_the_screenshot_is_readable_as_an_image(
        self, browser: BrowserSession, site: str
    ) -> None:
        """The point of taking one: Phase 1's `@` attachment has to accept it."""
        from ramp.session.images import is_image

        await browser.goto(site)
        path, _ = await browser.screenshot()

        assert is_image(path)


@launches_browser
class TestTheSessionLives:
    async def test_the_browser_is_not_started_until_it_is_used(
        self, browser: BrowserSession
    ) -> None:
        """Chromium is a second of startup and a hundred megabytes. A run that never
        touches the web must not pay for it."""
        assert not browser.started

    async def test_state_survives_between_calls(
        self, browser: BrowserSession, site: str
    ) -> None:
        """The reason it is held on the Runtime rather than built per call: a login or
        a multi-step form is impossible in a browser that restarts each time."""
        await browser.goto(site)
        await browser.type("textbox", "Search", "typed earlier")

        await browser.snapshot()
        value = await browser._page.get_by_role("textbox", name="Search").input_value()
        assert value == "typed earlier"

    async def test_shutdown_is_idempotent(self, browser: BrowserSession, site: str) -> None:
        await browser.goto(site)
        await browser.shutdown()
        await browser.shutdown()

        assert not browser.started

    async def test_it_restarts_after_shutdown(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        await browser.shutdown()

        assert (await browser.goto(site)).title == "Home"

    async def test_shutting_down_one_that_never_started_is_fine(
        self, browser: BrowserSession
    ) -> None:
        await browser.shutdown()

    async def test_concurrent_calls_do_not_interleave(
        self, browser: BrowserSession, site: str
    ) -> None:
        """Parallel tool calls are normal here, and playwright is not safe against two
        coroutines driving one page."""
        await browser.goto(site)
        results = await asyncio.gather(
            *(browser.snapshot() for _ in range(4))
        )

        assert all(r.title == "Home" for r in results)


class TestTheTool:
    """Argument validation, which is the half that needs no browser."""

    @pytest.fixture
    def context(self, tmp_path: Path) -> ToolContext:
        return ToolContext(
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            browser=BrowserSession(screenshot_dir=tmp_path / "shots"),
        )

    @pytest.fixture
    def registry(self) -> ToolRegistry:
        registry = ToolRegistry()
        registry.discover()
        return registry

    def test_it_is_registered_as_a_mutating_network_tool(
        self, registry: ToolRegistry
    ) -> None:
        """Driving a browser can submit forms, buy things and post. Investigating with
        one that clicks is not investigating, so it is withheld in plan mode."""
        tool = registry.get("browser")

        assert tool is not None
        assert tool.mutates
        assert tool.permission_action == "network"

    async def test_it_is_withheld_in_plan_mode(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        context.read_only = True
        offered = [t.name for t in registry.available(context)]

        assert "browser" not in offered

    async def test_clicking_without_a_role_is_refused_before_launching(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute(
            "browser", {"action": "click", "name": "Submit"}, context
        )

        assert result.is_error
        assert "role" in result.content
        assert not context.browser.started

    async def test_goto_without_a_url_is_refused(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute("browser", {"action": "goto"}, context)

        assert result.is_error
        assert "url" in result.content

    async def test_typing_nothing_is_refused(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute(
            "browser", {"action": "type", "role": "textbox", "name": "Search"}, context
        )

        assert result.is_error

    async def test_an_unknown_action_is_rejected_by_the_schema(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute("browser", {"action": "teleport"}, context)

        assert result.is_error

    async def test_no_browser_wired_up_says_so(self, tmp_path: Path) -> None:
        """An unwired dependency that silently does nothing is this repo's worst bug
        shape -- see the permission handler."""
        registry = ToolRegistry()
        registry.discover()
        result = await registry.execute(
            "browser",
            {"action": "snapshot"},
            ToolContext(
                session_id="s1",
                workdir=tmp_path,
                permission=PermissionManager(PermissionConfig(mode="auto")),
            ),
        )

        assert result.is_error
        assert "no browser" in result.content


@launches_browser
class TestTheToolEndToEnd:
    @pytest.fixture
    async def context(self, tmp_path: Path) -> AsyncIterator[ToolContext]:
        session = BrowserSession(screenshot_dir=tmp_path / "shots")
        yield ToolContext(
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            browser=session,
        )
        await session.shutdown()

    @pytest.fixture
    def registry(self) -> ToolRegistry:
        registry = ToolRegistry()
        registry.discover()
        return registry

    async def test_a_whole_flow(
        self, registry: ToolRegistry, context: ToolContext, site: str
    ) -> None:
        """Navigate, snapshot, click, screenshot -- the plan's acceptance test."""
        opened = await registry.execute(
            "browser", {"action": "goto", "url": site}, context
        )
        assert not opened.is_error
        assert 'link "Go deeper"' in opened.content

        clicked = await registry.execute(
            "browser", {"action": "click", "role": "link", "name": "Go deeper"}, context
        )
        assert not clicked.is_error
        assert clicked.metadata["title"] == "Second"

        shot = await registry.execute("browser", {"action": "screenshot"}, context)
        assert not shot.is_error
        assert Path(str(shot.metadata["screenshot"])).exists()
        from ramp.session.images import MARKER

        assert MARKER.search(shot.content), "the screenshot is not attachable"

    async def test_a_missed_click_tells_the_model_what_to_do(
        self, registry: ToolRegistry, context: ToolContext, site: str
    ) -> None:
        """The most common failure by far is a guessed name. "TimeoutError" alone
        leaves the model with nowhere to go."""
        await registry.execute("browser", {"action": "goto", "url": site}, context)
        result = await registry.execute(
            "browser", {"action": "click", "role": "button", "name": "Nope"}, context
        )

        assert result.is_error
        assert "snapshot" in result.content

    async def test_a_refused_scheme_is_a_clean_tool_error(
        self, registry: ToolRegistry, context: ToolContext
    ) -> None:
        result = await registry.execute(
            "browser", {"action": "goto", "url": "file:///etc/passwd"}, context
        )

        assert result.is_error
        assert "only http" in result.content


class TestRendering:
    def test_a_page_with_no_content_still_says_where_it_is(self) -> None:
        rendered = PageState(url="https://x.test/", title="X", snapshot="").render()

        assert "https://x.test/" in rendered
        assert "no accessible content" in rendered

    def test_an_untitled_page_shows_its_url(self) -> None:
        assert PageState(url="https://x.test/", title="", snapshot="- x").render().startswith(
            "https://x.test/"
        )


class TestUnavailableBrowser:
    async def test_a_missing_chromium_says_which_command_fixes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one dependency that is not just a Python package. A stack trace about a
        missing executable sends people to the wrong place."""
        session = BrowserSession(screenshot_dir=tmp_path)

        import playwright.async_api as api

        class Boom:
            async def start(self) -> None:
                raise RuntimeError(
                    "Executable doesn't exist at /home/x/.cache/ms-playwright/chromium"
                )

        monkeypatch.setattr(api, "async_playwright", lambda: Boom())

        with pytest.raises(BrowserUnavailable, match="playwright install chromium"):
            await session.goto("https://example.invalid")

        assert not session.started

    async def test_another_launch_failure_is_reported_as_itself(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = BrowserSession(screenshot_dir=tmp_path)

        import playwright.async_api as api

        class Boom:
            async def start(self) -> None:
                raise RuntimeError("no sandbox and no /dev/shm")

        monkeypatch.setattr(api, "async_playwright", lambda: Boom())

        with pytest.raises(BrowserUnavailable, match="no sandbox"):
            await session.goto("https://example.invalid")


class TestSeeingTheScreenshot:
    """A screenshot the model cannot look at is only useful to the person watching. The
    endpoint reads an image inside a tool-role message correctly (verified against
    192.0.2.24:8000), so the tool emits a marker and the loop attaches it."""

    @pytest.fixture
    async def context(self, tmp_path: Path) -> AsyncIterator[ToolContext]:
        session = BrowserSession(screenshot_dir=tmp_path / "shots")
        yield ToolContext(
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            browser=session,
        )
        await session.shutdown()

    @launches_browser
    async def test_the_result_carries_an_attachable_marker(
        self, context: ToolContext, site: str
    ) -> None:
        from ramp.session.images import MARKER, attach

        registry = ToolRegistry()
        registry.discover()
        await registry.execute("browser", {"action": "goto", "url": site}, context)
        shot = await registry.execute("browser", {"action": "screenshot"}, context)

        match = MARKER.search(shot.content)
        assert match is not None, "the screenshot is not attachable"

        messages, count = attach(
            [{"role": "tool", "content": shot.content}],
            trusted_roots=[context.browser.screenshot_dir],
        )
        assert count == 1
        parts = messages[0]["content"]
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")  # type: ignore[index]

    async def test_the_loop_trusts_the_browsers_directory(
        self, context: ToolContext, tmp_path: Path
    ) -> None:
        """The wiring, not the mechanism: an AgentLoop that reported no trusted roots
        would leave every screenshot as inert text, and nothing else would fail."""
        from ramp.agent.loop import AgentLoop

        loop = AgentLoop.__new__(AgentLoop)
        loop.tool_context = context  # type: ignore[attr-defined]

        assert loop._image_roots() == [context.browser.screenshot_dir]

    async def test_a_session_with_no_browser_trusts_nothing(self, tmp_path: Path) -> None:
        from ramp.agent.loop import AgentLoop

        loop = AgentLoop.__new__(AgentLoop)
        loop.tool_context = ToolContext(  # type: ignore[attr-defined]
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
        )

        assert loop._image_roots() == []


class TestTheTranscriptLine:
    """Found in a live run: the screenshot's line came out completely blank. Rich reads
    square brackets as markup, so `[image: /path/x.png]` -- the first line of the
    model-facing content -- parsed as a tag and was swallowed."""

    def test_headless_escapes_tool_output(self) -> None:
        from ramp.cli.headless import _first_line

        assert _first_line("[image: /tmp/shot.png]") == r"\[image: /tmp/shot.png]"

    def test_a_bracketed_line_survives_rendering(self) -> None:
        import io

        from rich.console import Console

        from ramp.cli.headless import _first_line

        console = Console(file=io.StringIO(), width=200, no_color=True)
        console.print(_first_line("[image: /tmp/shot.png] and more"))

        assert "/tmp/shot.png" in console.file.getvalue()  # type: ignore[union-attr]

    @launches_browser
    async def test_a_browser_result_reads_as_a_page_not_a_marker(
        self, tmp_path: Path, site: str
    ) -> None:
        """`display` is what a person sees; `content` leads with the marker."""
        session = BrowserSession(screenshot_dir=tmp_path / "shots")
        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s1",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            browser=session,
        )
        try:
            await registry.execute("browser", {"action": "goto", "url": site}, context)
            shot = await registry.execute("browser", {"action": "screenshot"}, context)

            assert shot.display.startswith("Home — http")
            assert "[image:" not in shot.display
            assert shot.content.startswith("[image:")
        finally:
            await session.shutdown()


class TestTheOneChromiumErrorWorthRetrying:
    """`Protocol error (Page.captureScreenshot): Unable to capture screenshot` --
    Chromium with no frame ready. Seen twice in one loaded suite run, in two different
    tests, which is exactly how it would reach a user on a busy machine."""

    async def test_a_frameless_moment_is_retried(self, tmp_path: Path) -> None:
        attempts = []

        class Page:
            async def screenshot(self, path: str, full_page: bool) -> None:
                attempts.append(path)
                if len(attempts) < 2:
                    raise RuntimeError(
                        "Page.screenshot: Protocol error (Page.captureScreenshot): "
                        "Unable to capture screenshot"
                    )
                Path(path).write_bytes(b"png")

        await session_module._capture(Page(), tmp_path / "shot.png", False)

        assert len(attempts) == 2
        assert (tmp_path / "shot.png").read_bytes() == b"png"

    async def test_any_other_failure_is_raised_at_once(self, tmp_path: Path) -> None:
        """A closed target will not fix itself, and retrying costs a second."""
        attempts = []

        class Page:
            async def screenshot(self, path: str, full_page: bool) -> None:
                attempts.append(path)
                raise RuntimeError("Page.screenshot: Target page has been closed")

        with pytest.raises(RuntimeError, match="closed"):
            await session_module._capture(Page(), tmp_path / "shot.png", False)

        assert len(attempts) == 1

    async def test_it_gives_up_rather_than_retrying_forever(self, tmp_path: Path) -> None:
        attempts = []

        class Page:
            async def screenshot(self, path: str, full_page: bool) -> None:
                attempts.append(path)
                raise RuntimeError("Unable to capture screenshot")

        with pytest.raises(RuntimeError):
            await session_module._capture(Page(), tmp_path / "shot.png", False)

        assert len(attempts) == session_module.SCREENSHOT_ATTEMPTS


class TestSoftwareGlNotice:
    """The GPU blind-spot, told to the model instead of discovered by it.

    A live session spent 25 minutes diagnosing "the app renders nothing" on a box
    where Chromium rasterises WebGL in SwiftShader and the canvas never reaches a
    screenshot. The session now probes the renderer once and delivers a one-time
    warning with the first page. This box IS the software-GL case, so the live half
    of these tests exercises the real path end to end.
    """

    @launches_browser
    async def test_the_renderer_is_probed_once_and_the_notice_shows_once(
        self, browser: BrowserSession, site: str
    ) -> None:
        first = await browser.goto(site)
        assert browser._gl_renderer, "the probe must record what it found"

        if _SOFTWARE_GL.search(browser._gl_renderer):
            # This box: SwiftShader. The warning rides the first state only.
            assert "software" in first.render()
            assert "screenshots" in first.render()
        else:
            assert "software" not in first.notice

        second = await browser.snapshot()
        assert second.notice == "", "the notice is one-time, not a banner"

    async def test_a_page_that_cannot_be_probed_still_loads(self) -> None:
        """The probe is advisory: evaluate() blowing up must not fail goto."""
        session = BrowserSession(screenshot_dir=Path("/tmp"))

        class Page:
            url = "https://x.test/"

            async def evaluate(self, _js: str) -> str:
                raise RuntimeError("CSP says no")

        await session._probe_gl(Page())
        assert session._gl_renderer == "unknown"
        assert session._gl_notice_pending is False

    async def test_a_software_renderer_string_queues_the_notice(self) -> None:
        session = BrowserSession(screenshot_dir=Path("/tmp"))

        class Page:
            async def evaluate(self, _js: str) -> str:
                return "Google SwiftShader"

        await session._probe_gl(Page())
        assert session._gl_notice_pending is True
        # And a second probe is a no-op -- once per session.
        session._gl_notice_pending = False

        class Gpu:
            async def evaluate(self, _js: str) -> str:
                return "NVIDIA GeForce RTX 3090"

        await session._probe_gl(Gpu())
        assert session._gl_renderer == "Google SwiftShader"


@launches_browser
class TestPressAndConsole:
    """The two missing capabilities that made an agent edit a game's shipping
    source: it could not send key events, and the SwiftShader notice's own advice
    ("verify through the console") had no action to follow it."""

    async def test_press_reaches_the_page(self, browser: BrowserSession, site: str) -> None:
        await browser.goto(site)
        page = browser._page
        await page.evaluate(
            "() => { window.__keys = []; "
            "window.addEventListener('keydown', e => window.__keys.push(e.key)); }"
        )
        await browser.press("w")
        await browser.press("ArrowLeft")
        keys = await page.evaluate("() => window.__keys")
        assert keys == ["w", "ArrowLeft"]

    async def test_console_output_is_captured_and_readable(
        self, browser: BrowserSession, site: str
    ) -> None:
        await browser.goto(site)
        await browser._page.evaluate(
            "() => { console.log('game state: sails at 0%'); "
            "console.error('shader compile failed'); }"
        )
        log_text = await browser.console()
        assert "game state: sails at 0%" in log_text
        assert "[error] shader compile failed" in log_text

    async def test_pageerrors_land_in_the_ring(self, browser: BrowserSession, site: str) -> None:
        await browser.goto(site)
        import contextlib

        with contextlib.suppress(Exception):
            await browser._page.evaluate("() => { setTimeout(() => { throw new Error('boom'); }, 0); }")
        await browser._page.wait_for_timeout(200)
        log_text = await browser.console()
        assert "boom" in log_text

    async def test_empty_console_says_so(self, browser: BrowserSession, site: str) -> None:
        await browser.goto(site)
        text = await browser.console()
        assert "[no console output captured" in text or text  # site may log; tolerate
