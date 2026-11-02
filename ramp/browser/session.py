"""One headless browser, held open across tool calls.

Launching chromium takes about a second and a fresh context loses every cookie and
every bit of scroll position, so a browser that lived for one tool call would make a
login impossible and a multi-step form absurd. This has the same lifetime as
``TerminalSession``: created lazily on first use, held on the ``Runtime``, shut down in
``aclose()``.

**Pages are addressed by role and name, not by coordinates or opaque ids.** The snapshot
is playwright's ``aria_snapshot()``, which prints exactly ``button "Sign in"`` -- and the
model then clicks ``role="button", name="Sign in"``, which is `get_by_role` verbatim.
That correspondence is the whole interface: there is nothing to translate, nothing to
remember between calls, and a snapshot taken after the page re-renders still addresses
the same things. Opaque refs (``e17``) would go stale on every re-render and mean nothing
to the person reading the transcript.

Note for anyone updating playwright: ``page.accessibility`` was **removed**. 1.62 has
``Locator.aria_snapshot()``, and it takes no ``ref`` argument -- there is no
snapshot-with-refs in the Python bindings, which is the other reason for role+name.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ramp.util import install
from ramp.util.log import get_logger

log = get_logger(__name__)

# Long enough for a slow page, short enough that a wrong URL is not a two-minute stall.
NAVIGATE_TIMEOUT = 30_000
# Deliberately much shorter. A missing element is the common case -- the model guessed a
# name -- and the useful response is a fresh snapshot, fast, not a patient wait.
ACTION_TIMEOUT = 5_000

# Chromium answers Page.captureScreenshot with a protocol error when the compositor has
# no frame ready for it -- "Unable to capture screenshot", no call log beyond "fonts
# loaded". It is transient and the next frame works; it showed up here twice in a loaded
# test suite, in two different tests, and it would show up for a user on a busy machine
# in exactly the same way. Retried rather than surfaced, because there is nothing the
# model could usefully do with it.
# Per step, and there are three of them -- context, browser, playwright -- so the
# worst case is 15s, which is what `Runtime.aclose` allows the browser in total.
SHUTDOWN_TIMEOUT = 5.0

SCREENSHOT_ATTEMPTS = 3
SCREENSHOT_RETRY_DELAY = 0.25

# What the model gets back. A whole page's accessibility tree can be enormous; past this
# it is truncated with a note, because a snapshot that fills the context window has
# defeated its own purpose.
MAX_SNAPSHOT_CHARS = 12_000

# file:// would let the model read any file on disk through the browser, sidestepping
# the ignore rules and the permission system that every file tool goes through.
#: Renderer strings that mean "software rasteriser, not a GPU".
_SOFTWARE_GL = re.compile(r"swiftshader|llvmpipe|softpipe|software", re.IGNORECASE)

#: Probed in-page rather than via Chromium flags, because the flags lie less often
#: than they change. WEBGL_debug_renderer_info gives the unmasked name where allowed.
_GL_PROBE_JS = """
() => {
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
    if (!gl) return 'none';
    const info = gl.getExtension('WEBGL_debug_renderer_info');
    return String(info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL)
                       : gl.getParameter(gl.RENDERER));
  } catch (e) { return 'unknown'; }
}
"""

CONSOLE_RING_SIZE = 200

ALLOWED_SCHEMES = ("http", "https")


class BrowserUnavailable(Exception):
    """The browser could not be started, and the message says what to do about it."""


@dataclass(slots=True)
class PageState:
    """What the model is told after anything that could have changed the page."""

    url: str
    title: str
    snapshot: str
    truncated: bool = False
    #: A one-time environment warning (software WebGL), delivered with the first page.
    notice: str = ""

    def render(self) -> str:
        head = f"{self.title} — {self.url}" if self.title else self.url
        if self.notice:
            head = f"{self.notice}\n{head}"
        body = self.snapshot or "[the page has no accessible content]"
        if self.truncated:
            body += f"\n[… snapshot truncated at {MAX_SNAPSHOT_CHARS:,} characters …]"
        return f"{head}\n\n{body}"


class BrowserSession:
    """A chromium instance and its one page."""

    def __init__(self, *, screenshot_dir: Path, headless: bool = True) -> None:
        self.screenshot_dir = screenshot_dir
        self.headless = headless
        # A capture is named for the page and numbered in order, never derived from the
        # URL alone. `hash(url)` gave one file per URL, so every re-capture overwrote the
        # last -- and because history re-reads each marker at send time, *every* earlier
        # screenshot of that page silently became the newest one. A model looking at
        # three shots of a page it had just changed saw the same picture three times and
        # went hunting for a stale dev server. The token keeps two processes sharing one
        # cache directory apart; `hash()` could not, being salted per process.
        self._token = uuid.uuid4().hex[:6]
        self._captures = 0
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        # WebGL renderer, probed once on the first page. On a box with no display
        # server Chromium falls back to SwiftShader, where canvas content is missing
        # from screenshots and readPixels can go blank -- an agent that does not know
        # this diagnoses "the app renders nothing" for 25 minutes straight (measured,
        # one live session). Telling it once, up front, is the whole fix.
        self._gl_renderer: str | None = None
        self._gl_notice_pending = False
        #: Bounded console/pageerror ring; see `console()`.
        self._console_ring: deque[str] = deque(maxlen=CONSOLE_RING_SIZE)
        # Playwright is not safe against two coroutines driving one page, and parallel
        # tool calls are normal here.
        self._lock = asyncio.Lock()

    # --- lifetime --------------------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._page is not None

    async def _start(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            # This import used to sit outside the try below, so a missing package
            # surfaced as a bare `ModuleNotFoundError: No module named 'playwright'`
            # with no hint about which of several interpreters needed it.
            raise BrowserUnavailable(
                install.missing(
                    "playwright",
                    "the browser tool",
                    "playwright install chromium   # ~150 MB, once"
                    " (or reinstall with ./scripts/install.sh --browser, or pip install 'ramp[browser]')",
                )
            ) from exc

        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=self.headless)
        except Exception as exc:
            await self.shutdown()
            message = str(exc)
            if "Executable doesn't exist" in message or "playwright install" in message:
                # The one dependency that is not just a Python package. Saying which
                # command fixes it beats a stack trace about a missing executable.
                raise BrowserUnavailable(
                    "the browser is not downloaded yet — run `playwright install "
                    "chromium` (about 150 MB, once)"
                ) from exc
            raise BrowserUnavailable(f"could not start the browser: {message[:200]}") from exc

        self._context = await self._browser.new_context()
        self._context.set_default_timeout(ACTION_TIMEOUT)
        self._context.set_default_navigation_timeout(NAVIGATE_TIMEOUT)
        self._page = await self._context.new_page()
        # Console + pageerror land in a bounded ring from the moment the page exists.
        self._console_ring.clear()

        def _on_console(message: Any) -> None:
            self._remember_console(f"[{message.type}] {message.text}")

        def _on_pageerror(error: Any) -> None:
            self._remember_console(f"[pageerror] {error}")

        self._page.on("console", _on_console)
        self._page.on("pageerror", _on_pageerror)
        log.info("browser started (headless=%s)", self.headless)

    async def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT) -> None:
        """Close everything. Never raises, and never hangs.

        Bounded because the ordinary failure is a chromium that has *already died*:
        playwright then waits on a pipe nobody will answer, and a hang is not an
        exception, so `except Exception` slips straight past it. Seen live -- the TUI
        tore down its screen, shutdown stalled here, and the process sat alive holding
        the terminal in raw mode with the MCP server still running behind it.
        """
        for name in ("_context", "_browser"):
            handle = getattr(self, name)
            if handle is not None:
                await _bounded(handle.close(), f"browser {name.lstrip('_')}", timeout)
                setattr(self, name, None)

        if self._playwright is not None:
            await _bounded(self._playwright.stop(), "playwright", timeout)
            self._playwright = None
        self._page = None

    # --- actions ---------------------------------------------------------------------

    async def goto(self, url: str) -> PageState:
        scheme = url.split(":", 1)[0].lower() if ":" in url else ""
        if scheme not in ALLOWED_SCHEMES:
            raise BrowserUnavailable(
                f"only {' and '.join(ALLOWED_SCHEMES)} URLs can be opened (got {url!r}). "
                "Use read_file for local files."
            )
        async with self._ready() as page:
            await page.goto(url, wait_until="domcontentloaded")
            await self._probe_gl(page)
            return await self._state(page)

    async def snapshot(self) -> PageState:
        async with self._ready() as page:
            return await self._state(page)

    async def back(self) -> PageState:
        async with self._ready() as page:
            await page.go_back(wait_until="domcontentloaded")
            return await self._state(page)

    async def click(self, role: str, name: str, index: int = 0) -> PageState:
        async with self._ready() as page:
            await self._locate(page, role, name, index).click()
            # A click very often navigates, and reporting the old page would be a lie.
            await self._settle(page)
            return await self._state(page)

    async def type(self, role: str, name: str, text: str, index: int = 0, submit: bool = False) -> PageState:
        async with self._ready() as page:
            target = self._locate(page, role, name, index)
            await target.fill(text)
            if submit:
                await target.press("Enter")
                await self._settle(page)
            return await self._state(page)

    async def press(self, key: str) -> PageState:
        """One keyboard event at the page level -- W/A/S/D, arrows, Escape, anything
        `page.keyboard.press` takes. The gap that mattered: an agent testing a game
        could not steer it, so it EDITED THE GAME'S SOURCE to add a teleport hook
        instead. Playwright validates the key name; an unknown one surfaces as the
        error it raises.
        """
        async with self._ready() as page:
            await page.keyboard.press(key)
            await self._settle(page)
            return await self._state(page)

    async def console(self, limit: int = 50) -> str:
        """The last ``limit`` console messages and page errors, oldest first.

        The SwiftShader notice literally advises "verify through the app's state,
        DOM, or console instead" -- this is the action that makes that advice
        followable. The ring is bounded and drained non-destructively.
        """
        async with self._ready():
            entries = list(self._console_ring)[-limit:]
            if not entries:
                return "[no console output captured since the page opened]"
            return "\n".join(entries)

    async def scroll(self, amount: int = 1) -> PageState:
        """Scroll by whole viewport heights. Negative goes up."""
        async with self._ready() as page:
            height = (page.viewport_size or {}).get("height", 720)
            await page.mouse.wheel(0, height * amount)
            return await self._state(page)

    async def screenshot(self, full_page: bool = False) -> tuple[Path, PageState]:
        """Write a PNG and report where it went, alongside the usual page state."""
        async with self._ready() as page:
            self.screenshot_dir.mkdir(parents=True, exist_ok=True)
            path = self.next_shot_path(page.url)
            await _capture(page, path, full_page)
            return path, await self._state(page)

    def next_shot_path(self, url: str) -> Path:
        """Where the next capture goes. One file per capture, never one per URL."""
        self._captures += 1
        return self.screenshot_dir / f"{_slug(url)}-{self._token}-{self._captures:03d}.png"

    # --- internals -------------------------------------------------------------------

    def _ready(self) -> Any:
        """Hold the lock, starting the browser first if this is the first call."""
        session = self

        class _Ready:
            async def __aenter__(self) -> Any:
                await session._lock.acquire()
                try:
                    if session._page is None:
                        await session._start()
                except BaseException:
                    session._lock.release()
                    raise
                return session._page

            async def __aexit__(self, *exc: object) -> None:
                session._lock.release()

        return _Ready()

    def _locate(self, page: Any, role: str, name: str, index: int) -> Any:
        target = page.get_by_role(role, name=name) if name else page.get_by_role(role)
        return target.nth(index)

    async def _settle(self, page: Any) -> None:
        """Give a navigation a moment to start and finish, without insisting it does.

        Most clicks do not navigate, so waiting for a load event unconditionally would
        add the full timeout to every button press.
        """
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError):
            await page.wait_for_load_state("domcontentloaded", timeout=ACTION_TIMEOUT)

    def _remember_console(self, line: str) -> None:
        self._console_ring.append(line[:500])

    async def _probe_gl(self, page: Any) -> None:
        """Identify the WebGL renderer, once per session, and queue the warning.

        Failure never propagates: a page with no canvas support, a CSP that blocks
        evaluate, anything -- the probe is advisory and a page load must not fail
        because a diagnostic could not run.
        """
        if self._gl_renderer is not None:
            return
        try:
            renderer = await page.evaluate(_GL_PROBE_JS)
        except Exception:
            renderer = "unknown"
        self._gl_renderer = str(renderer or "unknown")
        if _SOFTWARE_GL.search(self._gl_renderer):
            self._gl_notice_pending = True

    async def _state(self, page: Any) -> PageState:
        snapshot = await page.locator("body").aria_snapshot()
        truncated = len(snapshot) > MAX_SNAPSHOT_CHARS
        notice = ""
        if self._gl_notice_pending:
            self._gl_notice_pending = False
            notice = (
                f"[note: WebGL on this machine renders in software ({self._gl_renderer}). "
                "Canvas/WebGL content may be missing from screenshots and blank in "
                "readPixels. Do not diagnose rendering problems from screenshots here; "
                "verify through the app's state, DOM, or console instead.]"
            )
        return PageState(
            url=page.url,
            title=await page.title(),
            snapshot=snapshot[:MAX_SNAPSHOT_CHARS] if truncated else snapshot,
            truncated=truncated,
            notice=notice,
        )


async def _capture(page: Any, path: Path, full_page: bool) -> None:
    """Take the PNG, retrying the one Chromium failure that is worth retrying.

    Every other error is raised on the first attempt -- a page that navigated away or a
    closed target will not fix itself, and retrying it just costs a second.
    """
    for attempt in range(1, SCREENSHOT_ATTEMPTS + 1):
        try:
            await page.screenshot(path=str(path), full_page=full_page)
            return
        except Exception as exc:
            if "Unable to capture screenshot" not in str(exc):
                raise
            if attempt == SCREENSHOT_ATTEMPTS:
                raise
            log.warning("screenshot attempt %d had no frame ready; retrying", attempt)
            await asyncio.sleep(SCREENSHOT_RETRY_DELAY * attempt)


def _slug(url: str) -> str:
    """A short, readable, filesystem-safe stem for a URL.

    Only for recognising the file in a directory listing -- uniqueness comes from the
    session token and the counter, so a collision here costs nothing.
    """
    stripped = re.sub(r"^https?://", "", url)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", stripped).strip("-").lower()
    return cleaned[:32] or "page"


async def _bounded(awaitable: Any, what: str, timeout: float = SHUTDOWN_TIMEOUT) -> None:
    """Await something during shutdown without letting it strand the process."""
    try:
        await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError:
        log.warning("%s did not close within %.0fs; abandoning it", what, timeout)
    except Exception as exc:
        log.debug("closing %s: %s", what, exc)
