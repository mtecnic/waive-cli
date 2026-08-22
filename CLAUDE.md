# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**ramp** — a local-first agent harness for coding and systems work, implemented in Python against `ARCH.md`. All 13 architecture modules are built and wired; `ramp run` performs real multi-step coding work against a local model.

- `ARCH.md` — the specification. Module interfaces, SQLite schema, config schema, and a ~50-pattern table mapping each pattern to its target module.
- `COMPARATIVE_ANALYSIS.md` — the research behind it (Grok Build / Hermes / OpenCode). Consult when a design choice looks arbitrary.

## Commands

```bash
uv run pytest tests/                 # unit + integration, hermetic, random order (~2m)
uv run pytest -m live                # the 10 that hit a real endpoint, opt-in
uv run pytest tests/test_patch.py -q # one file
uv run ruff check ramp/ tests/ scripts/ evals/
uv run mypy ramp/
uv run python scripts/deadcode.py    # unreferenced-symbol sweep; must stay clean
uv run python scripts/duplication.py # same logic in two files; must stay clean
uv run python evals/run.py           # agent task corpus against a live model
```

Running the agent:

```bash
ramp run "fix the failing tests"     # headless
ramp tui                             # interactive
ramp discover 192.168.86.24:8000     # probe an endpoint
ramp models | ramp tools | ramp sessions
ramp cron add <name> <prompt> -s daily
ramp mcp add <name> <command> [args...]
```

## Ground truth about the environment

Measured, not assumed — the build depends on these:

| | |
|---|---|
| Primary endpoint | `192.168.86.24:8000` — Qwen3.8-27B-NVFP4, **262144 context** |
| Secondary | `192.168.86.30:8000` — Qwen3.8-27B-NVFP4, 65536 (*not* qwen3.6) |
| Third | `192.168.86.39:8000` — Qwen3.8-27B-AWQ-INT4, 163840 |
| Server | vLLM 0.27.1 |
| Reasoning field | **`delta.reasoning`**, *not* `reasoning_content` |
| Exact token counts | `POST /tokenize` → `{count, max_model_len}` |
| Textual | **8.2.8**, not ARCH.md's 0.87.1 — `App.is_screen_active` does not exist |
| Absent | Ollama, `fd`, bun, Rust. ripgrep 14.1.0 is present and required |

**The SSE wire format** (recorded, in `tests/fixtures/sse/`):

```
delta.reasoning: "The" → " user is asking" → …      # thinking phase, NOT delta.content
delta.tool_calls: [{id, type, index:0, function:{name}}]
delta.tool_calls: [{index:0, function:{arguments:'{"path": "'}}]   # fragmented
delta.tool_calls: [{id, type, index:1, function:{name}}]           # second call
finish_reason: "tool_calls" → data: [DONE]
```

Two traps: a parser reading only `delta.content` sees **nothing** during reasoning; and calls are correlated by **`index`**, not array position.

## Architecture — what spans modules

**Everything is OpenAI-compatible**, so Protocol and Framing are fixed and "adding a provider" is a URL plus an optional key. Local endpoints and hosted APIs use one code path.

**Routing is per role, not per process.** `model.roles` maps `main` / `subagent` /
`mechanical` each to an ordered list of refs — first is the primary, the rest are *that
role's* fallbacks. `ModelConfig.role_chain` derives the same shape from the old
`default`/`subagent`/`mechanical`/`fallback_chain` keys when `roles:` is absent, so an
existing config routes exactly as it did. `ResolvedModel.role` carries the choice into
`chain_for`; no call site grew an argument.

**Sessions are actors.** Each is an asyncio task owning its state, receiving `SessionCommand` on one queue and publishing typed `SessionEvent`s on another. There are no locks anywhere — if you reach for a mutex around session state, the actor boundary has been violated. The TUI and the headless renderer consume the *same* event stream.

**Durability precedes side effects.** Tool calls are written to `durable_inbox` as `executing` before they run. Recovery *reports* interrupted calls rather than replaying them — a half-finished write may already have landed. Proven by `tests/test_durability.py`, which SIGKILLs a real subprocess.

**The provider seam is the byte stream.** Tests feed recorded SSE bytes through the real parser. Never write a fake that sits *above* the parser and yields ready-made chunk objects — that is exactly how the previous attempt shipped three parser bugs.

**The system prompt is frozen** after the first build, for prompt-cache stability. Skills are selected from the first user message and then held fixed. Anything per-turn belongs in messages.

**Token counts are real**: `/tokenize` for the count, `max_model_len` for the window, and `TokenUsage.measured` records which numbers were measured so the UI can show `~`.

**One place answers "does this fit?"** — `ramp/session/budget.py`. Every site that builds
a `ChatRequest` costs it there first, because the alternative was each one deciding for
itself and most not asking: a live session logged **273 context overflows in 52 minutes**,
61,537 prompt tokens plus 4,000 requested output against a 65,536 window, one token over,
forever.

- **The tool schemas are part of the request.** 19 of them, **3,415 tokens measured**, on
  every turn. `count_context` never counted them, so an 85% threshold on a 65k endpoint
  was really firing at ~90%. They are counted exactly once per session and cached — the
  tool set is fixed because the system prompt is frozen — since estimating overshot the
  real payload by 42%, and that slack comes straight out of the conversation.
- **The response is reserved, not hoped for.** `Budget.capacity` is `window - reserve`, so
  a threshold is measured against what the prompt may actually use.
- **The loop refuses to send what cannot fit.** Compaction can fail, or succeed and still
  not free enough; `budget.trim_to_fit` then drops the oldest messages and says so. It
  never touches the last 4 — trimming the current exchange answers a question nobody
  asked. Sending a request already known to overflow costs a round-trip to be told so,
  and the loop then treats that error as a step needing recovery.
- **`mechanical` must hold what `main` produces.** Ranking it onto the smallest endpoint
  because summarising is "small work" is exactly backwards; its input is main's
  transcript. Fitting main's window is now a gate ahead of speed in `provider/assign.py`.

**Config precedence**, highest first: env (`RAMP_*`, `__` nests) → CLI args → `.ramp.yaml` → profile → `~/.ramp/config.yaml` → defaults. (Env above CLI is ARCH.md's stated order; `_LAYER_ORDER` in `config/loader.py` is the one place to change it.)

**Images ride as marker lines.** `@shot.png` becomes `[image: /abs/path]` in the stored
prompt and only becomes an `image_url` content part at the single send site
(`agent/loop.py`). The database column is TEXT and `messages_fts` indexes it, so a list
raises and a base64 blob would be full-text indexed. Vision turns also set
`enable_thinking: False` — a reasoning model shown a picture spends its whole budget
deliberating and returns `content: null`.

**Delegation isolates with git worktrees, not locks.** A writing subagent gets a real
worktree seeded from the parent's *working* tree (`add -A` into a temp index — untracked
files included, ignored ones not), works there, and its diff is applied back with plain
`git apply`. Since every file tool resolves through `ToolContext.workdir` and `terminal`
spawns with `cwd=context.workdir`, pointing that at a worktree *is* the isolation — no
tool changed. The parent is expected to partition the work; two subagents on one file get
a clean refusal, never a merge. Depth stays 1.

**The browser is addressed by role and name.** `browser` returns playwright's
`aria_snapshot()` — literally `button "Sign in"` — and the model then clicks
`role="button", name="Sign in"`, which is `get_by_role` verbatim. The snapshot *is* the
address book. Opaque refs would go stale on every re-render; playwright 1.62 has no
snapshot-with-refs in the Python bindings anyway, and `page.accessibility` is **removed**.

## Discovery

`ramp scan` is staged, and the staging is the point: probing every port on every address
over HTTP is thousands of two-second requests answering a question a TCP handshake
already answered for free. Measured across this /24 — 26 neighbours, 13 ports:

```
seeds   kernel neighbour table + cache + configured providers   (--deep sweeps the range)
tcp     260 connect probes                                      0.37s
http    12 /v1/models probes on the survivors only              0.20s
bench   one 16-token completion per model, thinking off         ~1s each
```

- **The neighbour table is the pre-scan.** Every entry answered an ARP request, so unlike
  a swept range there is no question of whether anything is there. `ramp/provider/hosts.py`
  reads `ip -j`, so the **prefix length is read, not assumed** — the reference
  implementation truncates at three octets, which finds a quarter of a /22. Docker bridges
  are marked virtual and skipped; sweeping one finds docker. A prefix wider than /22
  refuses without `--force`.
- **Ranking is lexicographic and prints its reasons** (`provider/assign.py`). `main` takes
  the largest window; `subagent` prefers an endpoint **main is not on**, because the
  measured throughput knee belongs to one server and a subagent sharing the orchestrator's
  box is a queue, not parallelism; `mechanical` takes what is left. Floors are preferences
  — one endpoint gets all three roles and a note saying so.
- **Every role's backup list covers every reachable model.** Narrowing the pool to pick a
  primary must not narrow what the role may fall back to; the first version shipped
  `mechanical` with a chain of one.
- **A fallback ref is resolved against what its endpoint serves.** Config refs carry the
  short name (`lan/unsloth--Qwen3.8-27B-NVFP4`); vLLM serves `/app/models/<short>` and
  404s otherwise. Only the primary went through `find_model`, so failover asked the second
  box for a model it was running. `_warm_chain` discovers chain members *before* the
  failure, not during it.
- **Endpoint health belongs to the registry, not the chain.** `chain_for` builds a fresh
  `FallbackChain` per request, so a per-chain health map was discarded before the endpoint
  it had just marked down could be skipped — cooldown, backoff and failure counts all
  reset every request. Live proof: with a dead primary the first request costs 5.1s and
  the second 0.1s. Before, every request paid the 5.1s.
- **Two false positives are load-bearing to avoid.** `{"data": []}` is truthy, so a
  server that lists no models is recorded unhealthy rather than shown in a picker with
  nothing under it. And a 200 is not a promise of JSON — a real host on this network
  answers `/v1/models` with HTML, and `response.json()` raises `JSONDecodeError`, a
  `ValueError`, which passes through every `httpx.HTTPError` and `LLMError` handler and
  killed the whole scan.
- **A 401 is a server, not a miss.** Requiring a 200 turns a vLLM started with `--api-key`
  into "nothing there".
- `ramp/config/write.py` gained `set_block` and `merge_list` for the role tree and the
  provider list. Same contract as `set_scalar`: everything outside the written region
  survives byte-for-byte, comments included.

## Delegation

- **The worktree is removed in a `finally`,** including on cancellation and timeout. A
  stranded one makes every later delegation with the same name fail, and the
  administrative entry keeps the name reserved even after the directory is deleted.
- **Everything is measured against `Worktree.seed`,** never HEAD and never `git status`:
  seeding resets the index, so status calls all of the parent's pre-existing dirt the
  subagent's work.
- **Build artefacts never travel back.** The changed-file list is filtered through
  `IgnoreRules`. Twice in live runs a subagent verified its work by importing a module,
  the resulting `.pyc` joined the diff, and `git apply` refused the *whole* patch —
  taking a good one-line edit with it.
- **`diff-tree` runs with `--binary`,** or a binary file becomes `Binary files … differ`
  with no payload and the atomic apply fails.
- **Subagents get no checkpointer.** Their checkpoints would be rows whose `workdir` is a
  deleted worktree, and `ramp undo` takes the newest row in the store. The parent
  checkpoints before the `delegate` call, which undoes the delegation as a unit.
- **`delegate` keeps `mutates = False`** so investigating stays available in plan mode;
  the tool refuses `write=true` against a read-only context itself.
- A writing subagent gets `WRITING_SUBAGENT_PROMPT`. The read-only one states outright
  that it cannot edit files, so handing it the tools produces an agent that has them and
  believes it does not.

## Invariants that carry scar tissue

Each of these was a real, shipped bug in the prior attempt at this spec. Do not undo them:

1. **Malformed tool-call arguments never become `{}`.** They become a `ToolCall` carrying an error, surfaced to the model so it can reissue.
2. **`patch` strategies return character spans**, and one shared function does the splice. A strategy cannot report a position it did not find.
3. **Ambiguous edits raise**, never silently take the first match. Every failure path leaves the file byte-identical.
4. **`TextForm` captures BOM and line endings** before an edit and restores them after.
5. **Subprocesses spawn with `start_new_session=True`.** Without it, killing a timed-out command kills ramp.
6. **The permission handler is wired at the composition root.** An unwired "ask" denies, which makes `bash` unreachable in the default `dev` preset.
7. **The cancel token comes from the actor.** Never construct an `asyncio.Event()` at a call site.
8. **The AST discovery cache is checked *before* parsing.**
9. **Textual APIs are verified against the installed version**, never against ARCH.md's snippets.
10. **A subprocess transport is closed, not just reaped** — `ramp.util.proc.release`, in
    a `finally`, at every spawn site. Reaping tells you the child exited; the pipes stay
    registered with the loop, so a transport still open at shutdown is finalised
    afterwards and prints `RuntimeError: Event loop is closed` with a traceback. This is
    **version-dependent**: 3.12's `communicate()` closes it, 3.11's does not for
    `stdout=PIPE` alone — and `uv` installs 3.11, so a green suite on 3.12 proves
    nothing. It first shipped as a private `_release` copied into four modules while six
    other spawn sites had nothing; `tests/test_shutdown.py` fails on both the absence and
    a re-grown copy.
11. **ctrl-c cancels; it does not raise.** `cli/main._graceful` installs a SIGINT
    handler that cancels the task, so `finally` blocks — including `Runtime.aclose` —
    run on a live loop with time to stop MCP servers and close pipes. Left as a
    KeyboardInterrupt, cleanup runs inside an already-cancelled coroutine where the next
    `await` can be cancelled again, and whatever is skipped becomes the traceback above.
    A second ctrl-c stops asking nicely.
12. **`ramp/util/git.py` is the only place a git subprocess is spawned**, aside from
    `checkpoint.py` and `workspace.py`, which return `None` on failure on purpose. It
    had drifted to four copies before; `worktree.py` now wraps it.
13. **Loop hygiene advises; it never vetoes.** A repeated call earns an escalating
    reminder injected as a stored message, and the model decides. Stopping the turn to
    ask blocks an autonomous run on a human answer, and fires on the commonest correct
    workflow — edit, re-check, edit, re-check — where the command repeats by necessity.
    Bookkeeping tools are *transparent* to the chain rather than resetting it, so `todo`
    between two identical searches cannot launder a loop.
14. **Permission asks are serialised** by a lock in `PermissionManager`. Four subagents
    racing on one modal means the user sees the last dialog and answers it for all of
    them, and "allow for this session" never takes effect for the losers.

## TUI

The transcript is a column of widgets (`tui/widgets.py`), not a flat log. That is
deliberate: a `RichLog` cannot render markdown, cannot expand tool output, and cannot
show a diff — so code blocks came out as literal fences and a failing test showed only
its first line.

- `AssistantMessage` is a `Markdown` widget; streamed text re-renders as it grows,
  because markdown cannot be rendered incrementally.
- `ToolOutput` is a `Collapsible`. Errors start expanded, long successes collapsed.
- **Tool work does not live in the transcript.** `tui/lane.py` holds an `ActivityLane`
  (one line above the prompt, narrating in the present tense while a call runs) and an
  `ActivityGroup` (a run of consecutive same-kind calls folded to one line, holding
  every member's output inside it). Failures never fold: they mount on their own,
  expanded, at full brightness. `/last` reprints the most recent run.
- **`tui/presentation.py` owns every user-facing description of a tool call.** It reads
  `ToolResult.metadata`, never the model-facing string. Adding a tool means adding an
  entry *and* a test — `tests/test_presentation.py` asserts every entry has one, because
  the exact failure to avoid is a lookup table nobody wired up.
- **`tui/theme.py` is the only place a colour is named.** Call sites ask for a role
  (`text`, `muted`, `faint`, `accent`, `success`, `error`, `warning`). Two things about
  it are non-obvious: the palette is injected via `get_css_variables`, not
  `get_theme_variable_defaults`, because substitution is a single pass and a value of
  `$foreground` would reach the parser verbatim; and greys are blended to opaque hex,
  because markup has no background to apply an alpha against and `"#e0e0e0 60%"`
  renders at full brightness inside a widget title. A test forbids bare Rich colour
  names anywhere in `ramp/tui/`.
- **Spacing is marked, not styled.** Textual CSS has no sibling combinator, so
  `mount_widget` adds a `boundary` class where the *kind* of content changes. The
  `.boundary` rules must stay last in the stylesheet: every widget rule above sets
  `margin`, and at equal specificity the later rule wins.
- `TodoPanel` is pinned and updated in place, reading `TodoList.items` from the
  *loop's* `ToolContext` — `Runtime.tool_context()` builds a fresh `TodoList` per call.
- **`/model` takes a reference or an address.** `/model lan/Qwen3.8` switches; `/model
  192.168.86.42` (optionally `:port`) scans that host's known ports, offers what it
  serves and borrows the chosen model for this session only. `ProviderRegistry.adopt`
  registers the endpoint in memory and deliberately never writes config -- a model
  borrowed from someone else's box must not become the machine's default. The switch
  sets `loop.model_ref` as well as `app.model_ref`: the loop is built once at mount, not
  rebuilt per prompt, so setting only the latter moved the status bar and left the model
  alone, which is how `/model` looked like it worked for as long as it did not.
- `PromptInput` is a `TextArea`: multi-line, history on up/down, tab-completes slash
  commands. Its prompt history is `prompt_history` — `TextArea.history` is already the
  editor's own undo stack.
- **`ModelPicker` is an `OptionList`, not a `ChoiceDialog`.** That one lays its answers in
  a `Horizontal` row which does not wrap, so it is sized for about four short labels; a
  model list is unbounded. When reading a screenshot back, **unescape the SVG** — Textual
  writes every space inside a text row as `&#160;`, so a raw substring search matches
  single words and silently fails on every phrase, which reads exactly like the widget
  never rendered.
- `ENABLE_COMMAND_PALETTE = False`; Textual binds ctrl+p to its palette, which
  collided with plan mode and duplicated the footer entry.
- `tui/modes.py` is the one dial. Permission mode and plan mode are two switches
  internally, but a user is asking one question — how much may ramp do unasked — so
  the UI shows one badge. `modes.current()` reads the dial back off the switches, and
  a test asserts every mode round-trips. shift+tab cycles least→most autonomous and
  wraps at the *safe* end, never one keystroke past AUTO.

Textual 8.x `Static` does not expose its content back, so widgets keep their text on
themselves (`notice_text`, `prompt_text`, `body_text`, `last_text`, `panel_text`) for
tests.

**Render before believing.** Every TUI bug of consequence in this repo was invisible in
the source and obvious in a screenshot: an invisible prompt, a palette in which nothing
was actually grey, a boundary rule overridden by every widget below it, a status clock
frozen at 11s beside a lane counting 68s. `app.save_screenshot(path)` under
`run_test()`, then read the SVG's text rows back.

## Browser

- **One `BrowserSession` per process**, lazily started, shut down in `Runtime.aclose()`.
  A browser rebuilt per call makes a login impossible; one started eagerly costs a second
  and 100 MB for a run that never touches the web.
- **`playwright install chromium` is a real setup step** (~150 MB). A failure to launch
  says that, rather than surfacing a missing-executable traceback.
- **`goto` accepts http and https only.** `file://` would read any file on disk through
  the browser, past the ignore rules and the permission checks every file tool goes
  through.
- **`mutates=True`, `permission_action="network"`.** Investigating with a browser that
  clicks is not investigating, so it is withheld in plan mode.
- **A screenshot returns an `[image: …]` marker**, not a path, so the model actually sees
  the page — the endpoint reads an image inside a *tool*-role message correctly (verified
  live). That makes tool output a second source of markers, so `images.attach` only
  honours them from `trusted_roots`: `read_file` returns file *contents*, and a planted
  `[image: /elsewhere.png]` line would otherwise make ramp fetch that path on the file
  author's behalf.

## Archive

`ramp archive` mirrors conversations into a git repo you own. Off by default, and local
until `archive.remote` and `archive.push` are both set.

- **Append-only, one JSONL file per session**, under `sessions/<profile>/<YYYY>/<MM>/`.
  Rewriting files each sync would rewrite every git blob and grow the repo
  superlinearly. Partitioned by date, not project: a workdir is unbounded, is not a safe
  filename, and moves.
- **`Message.to_archive()` is lossless and separate from `to_openai()`**, which drops
  reasoning, tokens, model and timestamps by design. `from_archive(to_archive(m)) == m`
  is the test that makes the corpus worth keeping.
- **Append first, set the cursor second.** The other order loses messages permanently and
  silently. If `archive_state` has no row but the file exists, the cursor is rebuilt from
  the file's last line — which is what makes a fresh clone safe.
- **New tables only, never new columns.** `CREATE TABLE IF NOT EXISTS` re-runs on every
  `open()`, so a new table lands on an existing database; there is no `ALTER TABLE` path
  anywhere and `SCHEMA_VERSION` is written but never read, so a column would work on a
  fresh DB and silently do nothing on a real one.
- **The secret scan warns; it never blocks or edits.** A `Finding` carries a masked
  excerpt only — the warning is printed into the TUI, which makes it a message, which the
  next sync would archive. The report goes in the profile dir, never the repo.
- **A push failure is never fatal.** The commit stays local and the next sync retries.
  Never `--force`, never an automatic rebase.
- **`GIT_TERMINAL_PROMPT=0` on every git call** (`ramp/util/git.py`). Without it an https
  remote with no credential helper hangs the TUI for the full timeout with no visible
  cause.
- ramp never handles a credential: `gh` owns it, `gh auth setup-git` wires git to ask
  `gh`, and `ramp archive init` only shells out to `gh repo create`.

## Working here

- **The suite is hermetic and randomly ordered by default.** `-m "not live"` is in
  `addopts`, because the default run used to include ten tests against a real network
  service and an outage elsewhere turned the suite red. `pytest-randomly` shuffles every
  run, so order-dependence surfaces immediately instead of waiting to be noticed; the
  seed is printed and replays with `--randomly-seed=N`.
- **Never sleep a guessed duration to let something happen.** `tests/scripted.py`'s
  `until()` waits on the condition. A duration is tuned on an idle machine, fails on a
  busy one, and then a real failure and a loaded box look identical.
- **Never read the wall clock in a test whose result depends on it.** Two cron tests
  fired a job, advanced 30 seconds and asserted it did not fire again -- true only while
  both ticks fall in the same hourly window, so the suite failed for 30 seconds out of
  every 3600 depending on nothing but what time it was.
- **An unraisable exception fails the test that leaked it.** `PytestUnraisableExceptionWarning`
  is an error, which is what turns invariant 10's `RuntimeError: Event loop is closed`
  from a traceback printed after a green run into a named failure.
- Every module needs a *behavioural* test — one that exercises what the module is for, not that objects construct.
- `scripts/deadcode.py` must stay clean. Speculative code is deleted, not committed.
- `scripts/duplication.py` must stay clean too. `deadcode` finds what nothing calls;
  this finds the same logic written twice, which is the failure with actual history
  here — `_release` was pasted into four modules while six other spawn sites had none.
  It found `GIT_TIMEOUT` defined three times with two values, and a second copy of
  `is_repo` in `worktree.py`. A deliberate duplicate goes in `ALLOWED` **with its
  reason**: an unexplained entry is indistinguishable from one nobody fixed.
- Exercise new work against `192.168.86.24:8000`, not a mock. Mocks are for adversarial edge cases and sit *below* the parser.
- `evals/run.py` is the regression signal for prompt and loop changes; results append to `evals/results.jsonl`.

## Extension order ("narrow waist, wide edges")

Skill (markdown) → plugin → MCP server → CLI command → new core tool. A new built-in tool is the last resort.
