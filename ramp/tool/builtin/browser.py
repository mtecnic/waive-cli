"""browser -- drive a real headless browser.

``web_fetch`` returns a page's text. That is enough to read an article and useless for
anything behind a login, anything rendered by javascript, and anything that needs a
second click. This is the other half: a chromium instance that stays open across tool
calls, so a session is a session.

**One tool with an ``action``, not seven tools.** They share a browser, an addressing
scheme and a return shape, and every one of them answers the same question afterwards --
"what does the page look like now?". Seven entries in the schema would be seven copies of
the same three fields, and would push the model to think of navigation and clicking as
unrelated things.

Every action returns the page's accessibility tree, printed the way playwright prints it:

    - heading "Search results" [level=1]
    - link "First hit":
      - /url: /a/1
    - button "Next"

and the model then clicks ``role="button", name="Next"``. The snapshot *is* the address
book -- what you can see is exactly what you can name.

``mutates=True`` and ``permission_action="network"``: driving a browser reaches the
network and can submit forms, buy things, and post. It is withheld in plan mode, which is
right -- investigating with a real browser that clicks is not investigating.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ramp.browser import probe as _browser_probe
from ramp.browser.session import BrowserUnavailable
from ramp.error.types import ToolError, ToolErrorKind
from ramp.session.images import marker_for
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

ACTIONS = ("goto", "snapshot", "click", "type", "press", "scroll", "back", "screenshot", "console")


class BrowserInput(BaseModel):
    action: Literal[
        "goto", "snapshot", "click", "type", "press", "scroll", "back",
        "screenshot", "console",
    ] = Field(description="What to do")
    url: str = Field(default="", description="For 'goto'. http or https only.")
    role: str = Field(
        default="",
        description=(
            "For 'click' and 'type': the element's ARIA role, exactly as the snapshot "
            "prints it — button, link, textbox, checkbox, heading, tab."
        ),
    )
    name: str = Field(
        default="",
        description=(
            "For 'click' and 'type': the element's accessible name, exactly as the "
            'snapshot prints it — for `button "Sign in"` this is "Sign in".'
        ),
    )
    index: int = Field(
        default=0,
        description="Which one, when the snapshot shows several with the same role and name.",
    )
    text: str = Field(default="", description="For 'type': what to put in the field.")
    key: str = Field(
        default="",
        description=(
            "For 'press': one keyboard key at page level — 'w', 'ArrowLeft', "
            "'Escape', 'Control+r'. Use this to drive apps and games that listen for "
            "window key events; 'type' only fills form fields."
        ),
    )
    submit: bool = Field(
        default=False, description="For 'type': press Enter afterwards."
    )
    amount: int = Field(
        default=1, description="For 'scroll': viewport heights, negative to go up."
    )
    full_page: bool = Field(
        default=False, description="For 'screenshot': capture past the fold."
    )


class BrowserTool(ToolBase[BrowserInput]):
    name = "browser"
    description = (
        "Drive a real browser: open a page, read it, click things, fill fields, take a "
        "screenshot, press keys (games and apps that listen for key events), and read "
        "the page's console output. The browser stays open between calls, so logins and multi-step "
        "flows work. Use this when web_fetch is not enough — a page that needs "
        "javascript, a login, or a second click. Every action returns the page's "
        'accessibility tree; click what it shows you by role and name (`button "Next"` '
        '-> role="button", name="Next").'
    )
    toolset = "web"
    permission_action = "network"
    mutates = True
    input_model = BrowserInput
    # Looked up at call time so a test can patch probe.browser_available. Hidden when
    # Playwright or Chromium is missing: offering a tool that will not start is the
    # delete-permission-with-no-tool shape, from the model's side.
    check_fn = staticmethod(lambda: _browser_probe.browser_available())

    async def run(self, args: BrowserInput, context: ToolContext) -> ToolResult:
        session = getattr(context, "browser", None)
        if session is None:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                "no browser is available in this session and one will not start here. If "
                "the page matters, `web_fetch` reads it without a browser.",
            )

        if args.action in ("click", "type") and not args.role:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{args.action} needs a role and a name, taken from the snapshot",
            )
        if args.action == "goto" and not args.url:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "goto needs a url")
        if args.action == "type" and not args.text:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "type needs text")
        if args.action == "press" and not args.key:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "press needs a key")

        try:
            return await self._act(args, session)
        except BrowserUnavailable as exc:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, str(exc)) from exc
        except Exception as exc:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR, _explain(exc, args)
            ) from exc

    async def _act(self, args: BrowserInput, session: object) -> ToolResult:
        shot = None
        if args.action == "goto":
            state = await session.goto(args.url)  # type: ignore[attr-defined]
        elif args.action == "snapshot":
            state = await session.snapshot()  # type: ignore[attr-defined]
        elif args.action == "back":
            state = await session.back()  # type: ignore[attr-defined]
        elif args.action == "click":
            state = await session.click(args.role, args.name, args.index)  # type: ignore[attr-defined]
        elif args.action == "type":
            state = await session.type(  # type: ignore[attr-defined]
                args.role, args.name, args.text, args.index, args.submit
            )
        elif args.action == "press":
            state = await session.press(args.key)  # type: ignore[attr-defined]
        elif args.action == "console":
            log_text = await session.console()  # type: ignore[attr-defined]
            return ToolResult(
                content=f"<console>\n{log_text}\n</console>",
                metadata={"action": "console"},
            )
        elif args.action == "scroll":
            state = await session.scroll(args.amount)  # type: ignore[attr-defined]
        else:
            shot, state = await session.screenshot(args.full_page)  # type: ignore[attr-defined]

        content = state.render()
        # What a person sees. Kept separate from `content` because the model-facing
        # string leads with an [image: …] marker on a screenshot, which is machinery,
        # not a description of anything.
        display = f"{state.title} — {state.url}" if state.title else state.url
        metadata: dict[str, object] = {
            "action": args.action,
            "url": state.url,
            "title": state.title,
            "truncated": state.truncated,
            # What was acted on, for the transcript line. The model-facing string is the
            # snapshot; nothing here is parsed back out of it.
            "target": args.name,
        }
        if shot is not None:
            # A marker, not just a path. The loop turns it into a real image part at
            # send time -- verified against the endpoint, which reads an image inside a
            # tool message correctly -- so the model sees the page rather than being
            # told a PNG exists somewhere. Attachment from tool output is restricted to
            # ramp's own screenshot directory; see session/images.attach.
            content = f"{marker_for(shot)}\n\n{content}"
            metadata["screenshot"] = str(shot)

        return ToolResult(content=content, display=display, metadata=metadata)


def _explain(exc: Exception, args: BrowserInput) -> str:
    """Turn a playwright failure into something the model can act on."""
    name = type(exc).__name__
    if name == "TimeoutError":
        if args.action in ("click", "type"):
            # By far the most common failure: a guessed name, or a page that moved on.
            return (
                f'nothing matched role={args.role!r} name={args.name!r} within the '
                "timeout. Take a snapshot and use a role and name it actually shows."
            )
        return f"{args.action} timed out"
    return f"{name}: {(str(exc).splitlines() or [''])[0][:200]}"


register(BrowserTool())
