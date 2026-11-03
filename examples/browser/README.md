---
title: Driving a browser
tags: [automation]
needs: [chromium]
tested-by: tests/examples/test_browser.py
---
# Driving a browser

## What

`web_fetch` returns a page's text, which is enough to read an article and useless for
anything behind a login, rendered by javascript, or one click away. The `browser` tool
is the other half: a headless chromium that stays open across tool calls, so a session
is a session.

Every action returns the page's accessibility tree, printed the way playwright prints
it. That tree is the address book -- what it shows as `button "Send"` is clicked with
`role="button", name="Send"`, the same two strings. There are no opaque element ids to
go stale when the page re-renders.

The browser costs a `playwright install chromium` (~150 MB) and about a second to
start; it starts on the first call, not at launch, and shuts down with the session.

## Files

- [workspace/page.html](workspace/page.html) -- the page these commands drive: a form
  with a labelled field and a button, served over http

## Run

Open a page. `<URL>` is wherever your page is served from; the browser accepts `http`
and `https` only, so a local file has to be served rather than opened.

```bash run id=open
waive run -C <DIR> "open <URL> and tell me when it is loaded"
```

```text output id=open
▸ browser
  ✓ Support request
opened
```

The `✓` line is the human summary -- page title, then the address and how long the
call took, which the blocks here leave off because both are yours. The first call pays
for starting chromium (about a second); later ones are tens of milliseconds.

Fill the field and press the button. That is three calls -- `goto`, `type`, `click` --
each its own turn, because the model reads the page back between actions and names its
target with the role and name the snapshot printed. The first two return the form, so
the title repeats; the third returns the page the form submitted to.

```bash run id=send
waive run -C <DIR> "fill in the form at <URL> and send it"
```

```text output id=send
▸ browser
  ✓ Support request
▸ browser
  ✓ Support request
▸ browser
  ✓ Thanks
sent
```

## What to expect

What the model gets back from the first call -- the page's title and address, then its
accessibility tree:

```text output id=snapshot
- heading "Support request" [level=1]
- textbox "Message"
- button "Send"
```

The `✓` line is for you; the tree is what goes to the model. A snapshot longer than
12,000 characters is cut there and the tail replaced with
`[… snapshot truncated at 12,000 characters …]`, so one large page cannot fill the
context window.

`browser` declares `mutates=True` and asks permission as a network action: a browser
that clicks can submit forms, buy things and post, so it is withheld entirely in plan
mode and gated like a shell command everywhere else. Under the default `dev` policy
network actions are allowed without asking.

## Variations

`screenshot` returns an image the model actually sees, not a path; `console` returns
the page's console output, which is how a javascript error becomes something the model
can read.

```bash doc reason=live-model
waive run "screenshot https://example.invalid/ and describe the layout"
```

Verified by `test_opening_a_page_returns_its_accessibility_tree`,
`test_the_form_is_filled_by_role_and_name`,
`test_the_browser_is_withheld_in_plan_mode`.
