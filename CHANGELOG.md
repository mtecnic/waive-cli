# Changelog

All notable changes to Waive (formerly ramp) are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). `docs/CURRENT.md` records the design
behind each entry and the reference it was modelled on.

## [Unreleased]

### Fixed
- **A first prompt could wait forever, and quitting could hang.** The first turn waited for
  the whole startup warm-up with no limit, including the prefix-cache prewarm, a request
  to the model server that a busy or stuck server never answers. In a folder that is not
  a git repository, the repo map walked every file under every `node_modules` and `.venv`
  before filtering them, which took minutes in a folder of cloned projects. Its pool
  thread then held the quit in `concurrent.futures`' exit hook until a third ctrl+c.
  Now:
  - no prompt waits for the prewarm: one that arrives while it runs cancels it;
  - a prompt waits at most 20 s for the rest of the warm-up, then goes ahead without what
    is missing and says which step was slow;
  - the repo map never enters pruned or hidden folders, stops after 20,000 entries or 5 s,
    and runs on a daemon thread;
  - the exit waits at most 2 s for the loop's threads, then leaves without joining one
    that is stuck.

## [0.5.0] - 2026-12-15

Waive gets ready before you type and stays responsive while it works. A session checks
its models and reads the project when it opens, not on the first prompt, and on a local
server an interactive session also warms the model's prompt cache. A long command moves to
the background with `ctrl+b`, and the agent can watch it and wake when it finishes; one
run over `ssh` gets a warning before the connection takes it down. A window the server
states replaces a guessed one, and tensorfold is recognised.

### Changed
- A session gets ready when it opens instead of on the first prompt. Checking models
  (the MCP wait, every provider probed, roles repaired, the model resolved) and reading
  the project (the workspace snapshot and repo map) run in parallel at startup, and the
  status bar names each stage. A prompt sent while that is still running shows as working
  at once and waits only for what is left.
- A provider whose last discovery said it was healthy is used at once at startup and
  re-probed in the background, instead of being waited on.

### Added
- `agent.prewarm` (`auto` by default: local endpoints only): when an interactive session opens, the
  system prompt and tool schemas are sent once with a one-token reply, so the model
  server's prefix cache holds them and the first real request prefills only the user's
  message. Recorded as role `prewarm` in `waive usage --by role`.
- `discovery.refresh_seconds` (300): an idle session re-checks every provider on this
  interval, says once when one stops or starts answering, and re-warms the prefix.
- A `session_preparing` event on the `--json` stream (`docs/EVENTS.md`).
- **`ctrl+b` / `/bg` moves the running command to the background.** A command that turned
  out to be long — a training run, a build over ssh — used to hold the turn until its
  timeout killed it. Now it keeps running as a background process, with its output so far
  in the log, and the agent is told its id and not to run it again. `/bg` works inside
  tmux, whose prefix is ctrl+b.
- **`process` action='watch'.** The agent can ask to be told when a background process
  prints a matching line or exits, and carry on — or end its turn. When it fires, an idle
  session wakes with what happened. Headless runs wait for a pending watch instead of
  exiting and killing the job. `/tasks` lists and cancels watches beside subagents.
- **Remote jobs get a warning.** `ssh host <command>` lives only as long as the
  connection, so the result says so — for a background process at once, and for a
  foreground one that timed out, was moved to the background or ran a minute — and shows
  how to start it detached on the remote side (`tmux new -d …`). Commands that already
  detach (tmux, nohup, setsid, `docker run -d`, …) are left alone.

### Fixed
- **A window the server states replaces a guessed one.** A model the server does not list
  (the config names what a box used to serve), or one listed without a window, used to fall
  to the 8,192-token fallback and compact constantly. Waive now asks the server: `/tokenize`
  states `max_model_len`, and failing that, the window probe reads it from a refusal. It is
  also picked up mid-turn: a window learned from a later `/tokenize` call or an overflow
  refusal replaces the guess before the next compaction decision. A listed window is never
  overridden, and the result still goes through the KV-cache ceiling.
- **tensorfold is recognised** by its `owned_by`. Its KV pool is exactly its window, shared
  by every request, so the window is divided among Waive's own requests on the box instead
  of being held to the 65,536 cap for unmeasured servers. Its refusal's prompt size
  ("the rendered prompt has N tokens") is read too, so a refused reply size is retried
  smaller instead of compacting.

## [0.4.0] - 2026-11-18

ramp is now **Waive**, a local-first agentic coding harness. AUTO mode now asks only before
catastrophic commands, the model's shell runs in an OS sandbox, and the same runtime is reachable
headless, from Python (`ramp.sdk`), from editors over ACP and from a GitHub Action. Replies may use
the free window, and a reply cut off while planning no longer ends the turn. The orchestrator keeps
working while subagents run in the background, and what you type mid-turn reaches it at its next
step.

### Changed
- **ramp is now Waive.** The command is `waive` (`waive tui`, `waive run`, …), and every
  message, help text, the TUI title, the agent's own name in its prompt, and the name it
  gives MCP servers and ACP clients say Waive. `ramp` still works as an alias. What is on
  disk keeps its name so nothing breaks: `~/.ramp/`, `RAMP_*`, `.ramp.yaml`,
  `.ramp/skills/`, `ramp-plugin.yaml` and the `ramp` Python package.
  The repository is now `github.com/mtecnic/waive-cli`; old `mtecnic/ramp` URLs redirect,
  but a workflow should move to `uses: mtecnic/waive-cli@<sha>`.
- The README leads with what Waive is, a local-first agentic coding harness, and names its
  surfaces up front: the terminal agent, the headless runner, the SDK and the editor server.
- The TUI's opening card draws a WAIVE wordmark, with "A local-first agentic coding
  harness" beside it in place of the old backronym.
- A reply may use the room that is free. `max_tokens` used to be a quarter of the window
  however empty the rest was, so a thinking model on a 65,536-token window was cut off at
  16,384 tokens, reasoning included. The quarter is now only what compaction keeps free;
  each request asks for the window minus the prompt minus a margin, up to 131,072 or
  `model.max_response_tokens`. A refusal whose numbers show the prompt fits is retried with
  the smaller size before anything is compacted.
- The notes Waive adds to a conversation say "[Waive, not the user]".

### Added
- Background delegation: `delegate(background: true)` starts the subagents and returns at
  once, so the orchestrator keeps working instead of waiting on the slowest of them. Each
  result reaches the model as a message at its next step; if no turn is running, the
  session is woken to integrate it. A background writer's patch lands at that step, and a
  file that changed meanwhile is saved as a patch instead of forced. A new `tasks` tool
  and `/tasks` command list, wait for, read and cancel them; the status bar counts them.
  Headless runs wait for them before finishing.
- Messages typed while the agent is working reach it at its next step instead of being
  refused, marked "(sent while you were working)". Esc still stops the turn.
- `waive usage --by role` shows which model served the main agent and which served its
  subagents; `waive usage --delegations` counts delegate calls, subagents, background and
  writing delegations per day.
- `ramp.sdk`: `Session.open(workdir, mode=, model=, approve=)` with `stream()` and
  `run()`, and a one-shot `ramp.sdk.run()`. Events are the `--json` dicts.
- A versioned event stream: `schema_version` on the opening `session` line, `seq` and
  `ts` on every line, an explicit field list per event type (a dataclass field no
  longer becomes public by existing), and `docs/EVENTS.md`, which a test holds to the
  code. `waive goal --json` streams `goal_turn` lines and a closing `summary`.
- `ramp.testing.scripted`: the scripted model server the tests use, importable.
- Plugins: `waive plugins add | list | update | enable | disable | remove`. A plugin is a
  repository with `ramp-plugin.yaml` bringing skills, hooks and MCP servers; the skill
  guard scans every skill and every command it would run before install, high findings
  stop it without `--force`, and installs are pinned to their commit. Loaded as user
  configuration and listed in `waive doctor`.
- `permission.reviewer: veto | advise`: a reviewer model (`permission.reviewer_model`,
  else the mechanical role) reads each flagged command AUTO would run unasked, with
  the task's prompt, and may refuse it (`reviewer_veto` in the audit) or only record
  its view; catastrophic questions carry its opinion. A project config may turn it on,
  never off.
- Best-of-N delegation: `delegate {write: true, attempts: N, check: CMD}` runs N writer
  attempts on one goal, checks each in its own worktree, and lands only the smallest
  passing patch; every attempt is reported.
- Evals that say what produced them and run without a model: each result records
  ramp's version and commit, the endpoint behind each provider, who actually served
  each request (`served_by`) and a `--quant` label. `--tasks-dir` loads tasks from
  `task.yaml` directories (files or a repo at a commit, a setup command, a check
  command, `needs:` programs); `--scripted` replays a task's recorded model through
  the real endpoint and parser, and CI runs the `evals/scripted` corpus on every push.
  `python -m evals.adapters.terminal_bench SRC OUT` converts Terminal-Bench tasks
  (Harbor and v1 layouts), keeping tests and solutions out of the agent's workspace.
- A ranked repository map in the system prompt (`context/repomap.py`): files by recent
  git activity and by how often other files name them, each with its top-level
  definitions and signatures, in about 4% of the window (1.5k–12k characters).
  Deterministic, built once per session, never for a read-only subagent;
  `code_intel.repo_map: false` turns it off.
- `code_intel` for every language with a language server: an LSP client
  (`file/lsp.py`) starts gopls, rust-analyzer, clangd, jdtls, ruby-lsp,
  lua-language-server, zls or a server under `code_intel.servers` on first use, and
  answers definition, references, rename (WorkspaceEdit applied through the normal
  write path), and the new `hover` and `symbols` actions -- which Python answers too,
  through jedi. `diagnostics` reports the server's errors for the files it names.
- `waive acp`: the Agent Client Protocol on stdio, for Zed, JetBrains and VS Code ACP
  clients -- sessions (new and load, with history replayed), streamed message and
  thought chunks, tool calls with kind and location, the todo list as a plan,
  permission questions as `session/request_permission`, and cancellation. `waive serve
  --socket PATH` speaks it on a Unix socket.
- `waive review`: a read-only (plan-mode) review of `git diff --merge-base BASE` by the
  local model, answered as JSON that is validated before it is printed (`--json`) or
  posted as one GitHub review with inline comments (`--post`, through `gh`);
  `--fail-on` gates CI on severity.
- `waive fix-ci --log FILE [--until CMD]`: a run that starts from a failing CI log.
- `action.yml`: a GitHub Action for `run`, `review` and `fix-ci`, with outcome, text
  and files-changed outputs (`docs/github-action.md`).
- `sandbox.network: allowlist` (bubblewrap): each command gets its own network
  namespace and reaches out only through an egress proxy ramp runs on a Unix socket,
  to the hosts in `sandbox.network_allow` (package registries and git hosts by
  default). Loopback and private addresses need naming. A refusal tells the model
  which setting to ask about. The container and macOS backends refuse the setting
  rather than ignore it.
- Hooks on par with Claude Code's: a `pre_tool` hook now runs before the permission
  check and may answer it (`{"decision": "allow"|"deny"|"ask"}`; `allow` never lifts a
  protected path's refusal, `ask` asks even in AUTO) or rewrite the call
  (`{"updated_input": {...}}`), and the rewritten call is what gets checked. New events
  `notification` (before ramp asks you anything) and `subagent_stop`. Payloads carry
  Claude Code's field names and `CLAUDE_PROJECT_DIR`, and `compat.claude_hooks` runs the
  hooks in `~/.claude/settings.json` (`user`) or also a project's (`user+project`, your
  own config only).
- MCP beyond tools: ramp answers a server's `roots/list` (the workspace), `ping` and
  `sampling/createMessage` (the mechanical model, behind an `mcp_sampling` permission),
  re-registers tools on `notifications/tools/list_changed`, follows `nextCursor` on every
  list, and exposes resources and prompts through a new `mcp_resources` tool. A server's
  request whose id matched one of ramp's could resolve ramp's pending call with the
  server's question; inbound messages are now classified before they are correlated.

### Changed
- Playwright is the `browser` extra, not a dependency. `./scripts/install.sh --browser`
  installs it; the browser tool says how when it is missing.
- The session store serialises writes: each write method runs under one lock as a
  transaction, `store.transaction()` groups several, and anything a failed write left
  uncommitted is rolled back instead of riding along on the next writer's commit.
  Compaction's summary and the hiding of what it replaced are one transaction.
- The database schema migrates. `schema_version` is read; older files are upgraded one
  step at a time after a `VACUUM INTO` backup beside the database. Schema 2 widens the
  permission audit's reasons (`reviewer_veto`).
- A goal or `--until` run keeps one loop detector across its turns, so the same failure
  in every turn is noticed; an interactive session still starts each turn fresh.

### Added
- **A sandbox under the model's shell commands** (`ramp/sandbox/`, `sandbox.*`). On by
  default where it can run: bubblewrap on Linux, `sandbox-exec` on macOS. Writes are
  confined to the workspace (plus a writer worktree's shared `.git`), the session
  scratch, `/tmp` and existing tool caches; `~/.ssh`, `~/.aws/credentials`, the other
  secret-tier paths and workspace `.env` files are hidden; `.git/config` and
  `.git/hooks` are read-only. Host pids and the network are shared, so background
  servers, `kill`, listener detection and installs work as before. With no backend
  available ramp runs as before and says so in `waive doctor` and the session status
  (a warning in AUTO); a backend named explicitly that cannot run is an error at
  startup. A command that fails against the walls is told where it may write.
- `sandbox.backend: container` runs every command in one long-lived docker/podman
  container per runtime (`--cap-drop ALL`, `no-new-privileges`, the host uid, the
  workspace mounted at its own path, host PATH/HOME never passed in); a timeout or a
  kill signals the process group inside the container, which killing a `docker exec`
  client does not.
- The user's `!` commands, hooks and `--until`/`--metric` checks are not sandboxed, and
  a project's config may not set any `sandbox.*` key.

### Changed
- **AUTO means never ask.** It used to turn back into ASK for any shell-risk finding,
  so `FOO=1 make`, `ls > out.txt`, `git push` and `rm -rf build` all prompted after the
  switch. AUTO now runs every finding unattended except the new `catastrophic` kind --
  deleting the workspace, a repository or its `.git`, `$HOME`, `/` or a disk; `rm -rf
  "$DIR"`; `git clean -fdx`; force-pushing, deleting or mirroring `main`/`master`/
  `release/*`; `gh repo delete`; `terraform destroy`; `kubectl delete ns`; `mkfs`;
  `dd of=/dev/…` -- and a secret-looking path the classifier could not pin. `delete_file`
  no longer asks in AUTO, and an interactive AUTO session consents to the shared web
  search for the session. `normal` and `manual` ask exactly as before.
- Switching to AUTO -- shift+tab, `/mode`, or the dialog's **Auto mode** -- answers the
  question on screen and every one queued behind it that AUTO would not ask. They were
  each asked again, under the mode they were raised in.
- The permission prompt shows why it is asking (one line per finding), in the TUI and
  headless. It used to show only the caller's detail. **Auto mode** is no longer
  offered where it would change nothing (already AUTO) or skip plan approval.
- `permission.remember_mode` reopens the TUI in the last mode chosen for a workspace.

### Fixed
- Subagents that run on the main agent's model -- no `model.roles.subagent`, a role that
  names the main model, or a single endpoint -- are now announced at session start and in
  `waive doctor`, with the cause. Rotation no longer puts subagents on the main model's box
  when another qualifies, and a subagent's session row names the model that served it.
- The note that the mode changed mid-turn was stored hidden, so the model never saw it; it
  is now sent, through the same step boundary as other mid-turn messages.
- A reply cut off by the token limit before any tool call no longer ends the turn. The
  model is told it ran out of room and goes on in smaller steps, twice at most.
- A vLLM box whose `/metrics` lacks `kv_cache_size_tokens` is measured from
  `num_gpu_blocks` × `block_size`, and one whose `/metrics` cannot be read keeps its full
  `max_model_len` (vLLM guarantees one such request fits) divided among Waive's own
  requests, instead of a flat 65,536.
- A server whose model listing names no window is asked once with an impossible reply
  size; vLLM, SGLang, TGI and most hosted APIs refuse it stating their window. TGI's
  `/info` and SGLang's `/server_info` are read too. When nothing can be measured, the
  65,536 notice says why.
- "Always this" on an MCP tool call stored a blanket `bash` grant that let every
  unflagged terminal command through unasked; MCP grants are keyed `mcp:<server>/<tool>`.
- `waive tui --plan` set plan mode without its preset; it goes through `enter_plan`.
- A stream that dies after output began is resampled (twice at most) instead of ending
  the turn; the provider chain credits an endpoint at a finished answer, not its first
  token, so one that keeps failing mid-stream is cooled down.
- An exception around a tool call (permission check, hook) or in the turn's harness
  settles its inbox row instead of leaving it `executing`/`pending` for the next resume
  to report as a crash.
- On resume, the model is told which tool calls a crash interrupted, not only the user.
- A writing `delegate` no longer shares a parallel wave with reads; subagent patches land
  one at a time per workdir; writer worktrees get the parent's `node_modules`/`.venv`
  linked in; worktrees left by a killed process are swept after a day.
- Tool-call arguments with a trailing comma, a markdown fence or raw newlines in a
  string are repaired instead of costing a round; tool calls a server left in the text
  (`<tool_call>…</tool_call>`, `[TOOL_CALLS]`) are recovered; a call with no id gets a
  unique one instead of `call_<n>`, which repeated every turn.

### Security
- A pipe or `&&` at the end of a line was forgotten across the newline, so `curl … |`
  with `sh` on the next line carried no fetch-and-execute finding and ran unasked in auto
  mode. In bash a newline after `|`, `|&`, `&&` or `||` is only whitespace, and so is a
  comment line there, and a heredoc body read there belongs to the command whose `<<`
  opened it. The shell parser now keeps the operator that joined each segment across all
  three. A backslash before a newline is a line continuation, as bash reads it outside a
  comment, where it used to become part of the next word: `sh` after one was the program
  `<newline>sh`.
- A comment ends at its newline. The shell parser read one as code, and what it opened --
  a trailing backslash, a quote, a `$(`, a backtick, a `<<` -- carried it over the next
  line, which bash runs as a command of its own. So `ls # it's`, with `rm -f x` below it,
  passed as read-only in plan mode and in a read-only subagent, and the terminal ran the
  `rm`; in auto mode an `rm -rf` below such a comment carried no finding. A comment is
  still read as words, never skipped -- inside `(( ))` a `#` is no comment, and
  `(( 1 | #x )) ; rm -rf ~` runs the `rm` -- but nothing it opens reaches past its newline.
- A privilege wrapper that starts a shell is judged as that shell. `curl … | sudo su`
  runs the download as root and carried only `env_injection`, an ask `accept_findings`
  can lift; `| sudo -s`, `| sudo -i`, `| doas -s` and `| pkexec` crashed the check
  instead. All now carry `fetches_and_executes`, as `curl … | sudo bash` always has.
- A quoted redirect target is judged as bash reads it. `echo x > ".env"`, `> '.env'` and
  `> \.env` write `.env`, but the check looked for a file with quotes in its name, so a
  secrets file was written unasked in auto mode. The target is now unquoted as the
  command's own words are, and refused like the bare spelling.
- A path is resolved as the kernel resolves it, one component at a time. From the first
  directory that did not exist yet, or that ramp may not search, it went by its spelling,
  `..` and all. So `write_file` of `nonexist/../../x` passed the workspace check, created
  `nonexist` and wrote outside the workspace. `missing/../link/x`, with `link` pointing out
  of the workspace, was written and read through the link where `link/x` itself was
  refused. And an absolute secret behind such a path -- `locked/../../.aws/credentials`, or
  `d/../h/.aws/credentials` with `h` a link to the home directory -- matched no pattern, so
  the shell check asked about it or passed it, where it now refuses it.
- `search_files` kept its secret exclusions only for a pattern that parsed as a regex.
  The literal retry for one that did not dropped them, and returned lines of `id_rsa`,
  which is not a dot-file, so nothing else hid it.

### Added
- `delete_file` deletes one file in the workspace and is the tool that finally
  emits the `delete` permission action every preset already declared. Directories
  are refused; secrets and paths outside the workspace stay refused; plan mode
  withholds it.
- On a main-role window under 65,536 tokens, and only when `tool.packs` is unset,
  ramp withholds `browser`, `code_intel`, `delegate` and `skill_write` so the schema
  tax fits a small local model. 65,536 and above is unchanged. Set `tool.packs` to
  keep every tool on a small window.
- The release workflow records how a future PyPI name is wired (repository variable
  `PYPI_PACKAGE`, Trusted Publishing). Nothing is uploaded. The name `ramp` is taken.
- `waive scan` on macOS (and Linux without iproute2) reads `arp -an` and `ifconfig`
  for the neighbour table and prefix lengths, instead of falling back to a guessed /24
  and an empty neighbour list. Virtual interfaces (`utun`, `bridge`, `awdl`) stay out
  of the sweep, as docker bridges already did.
- A summary now says where notes survive. One long turn re-read files 103 times, and 98
  of those followed a summary that had dropped the earlier read -- 19 summaries in 80
  minutes, with nothing in the scratch directory that was a note. The summary that
  replaces old history now names the session's scratch directory and says to keep
  working notes there. It speaks only after a summary, never before one: told a limit
  was near, the model stopped and tidied up.
- `/steps` in the TUI: how many steps one turn may take, as a total. `/steps` shows the
  limit and how far the turn in flight has got; `/steps 1000` changes it for the session
  at once -- even mid-turn, since the limit is read at each block boundary -- and
  `/steps 1000 save` also writes it to your config, comments intact. It was two YAML
  keys read at startup, and 1,000 steps had to be worked out as "19 extensions of 50".
- Esc stops a running turn or goal loop in the TUI. It never quits -- idle, it still
  clears the prompt -- and a stop leaves the draft alone, since the next prompt is often
  typed while the last one runs. With a dialog open, Esc still answers the dialog.

### Fixed
- `browser` is withheld when Playwright is missing or Chromium is not on disk.
  `check_fn` was wired to the registry and no builtin set it, so a box without a
  browser still offered the tool and every call failed the same way.
- `web_search` and `web_fetch` leave the schema when `web.enabled` is false or
  `web.consent` is deny. Unset consent still offers them so the first call can ask.
  `waive tools` now lists what a session would see.
- `skill` and `web_fetch` spill at `tool.max_result_chars`. They used the 32,000
  constant and ignored the config key; the registry and `terminal` already honoured
  it.
- Completeness tests refuse a builtin with no presentation row, a Kind with no
  CHARMS, a preset action with no tool (except `external_directory`), and a
  `ToolErrorKind` that is neither raised nor listed unused.
- `code_intel` on a `.ts`/`.js` file names the shipped ast-grep skill, instead of
  only saying "use search_files".
- The shell-risk check crashed on `sudo -l`, a bare `env`, `exec 3<>/dev/tcp/...`, long
  inline scripts and paths under unreadable directories, and the command failed with it.
  That was 139 of 8,373 recorded commands: 122 `IndexError`, 11 a name too long to look
  up (Errno 36), 6 a directory ramp may not search (EACCES). A wrapper with nothing after
  it is now judged on the wrapper, and a path the filesystem will not look up is judged
  by its spelling, so `sudo cat /root/.env` is still refused. Replayed over the same
  commands, none raises and the fix changes no other verdict.
- `search_files` clips long lines. ripgrep ignores `--max-columns` under `--json`, so a
  match in a minified bundle came back whole: one 633,007-character line of three.js was
  spilled six times. Each line is now cut at 2,000 characters with a note of its real
  length, as `read_file` cuts one, and line numbers are untouched. The recorded searches
  drop from 633,699 to 2,724 characters and from 637,557 to 6,582, and neither spills.
- A terminal spill file holds the whole output. The tool cut its output to the
  32,000-character budget before the registry spilled it, so the file offered as "the
  full output" was the cut, middle missing. Where there is nowhere to spill, the cut now
  fits the budget, marker and all, instead of overrunning it and losing the tail to a
  second cut. A store that cannot write, on a full disk, cuts to the same budget, head
  and tail, where it kept the first 32,000 characters whatever the budget.
- Spill previews clip long lines and say which lines they leave out. A preview was the
  first 6,000 and last 2,000 characters, cut mid-line -- of a single line, when the result
  was a minified bundle. It is now whole lines from each end, each clipped, and the range
  between them in the spill file's own line numbers:
  `[... lines 120-4870 of the saved output omitted ...]`. A line `search_files` or
  `read_file` already clipped keeps its marker and so its real length.
- A long path held the event loop. Three steps were quadratic in its components:
  matching it against a `**/` pattern rebuilt it once per suffix, resolving it walked up
  from the leaf rebuilding it once per missing component, and the protected-path,
  workspace and `source` checks built every parent (`Path.relative_to` and
  `in path.parents`, on Python 3.12). Classifying a path of 1,000 components took 1.5 s.
  With paths past PATH_MAX now judged rather than crashing the check, an 8 KB operand held
  the loop for 82 s, a 12.7 KB `node -e` script, which the check reads as a path, for 13 s,
  and `read_file` of a path 3,000 components deep for 47 s before failing as it always
  had. None of the three rebuilds or copies the path per component any more, and those
  four take 0.004 s, 0.05 s, 0.02 s and 0.04 s.
- A subagent that runs out of time reports what it found. 50 subagents across 18 of 59
  delegations had been killed at the deadline, and the parent got `[failed: subagent
  exceeded 300s]` with its own question echoed back -- one a second after writing a
  finished 168-line report into scratch. The runner now keeps the deadline: it stops the
  step in flight, asks once with no tools for a concise report (streamed, and kept if
  the time for it runs out mid-answer), and names every file the subagent wrote to
  scratch, finished or not. A report that is a repetition loop is discarded rather than
  passed on. The timeout had two defaults (600 in code, 300 in config); there is one.
- The JavaScript syntax check flagged every ES module. It piped the file to `node
  --check -`, which reads stdin as CommonJS, and reported stderr's last line -- Node's
  version banner -- so all 104 warnings ever logged read "syntax error: Node.js
  v24.18.0", on valid files. `.mjs`, and `.js` under a `"type": "module"` package, are
  now checked as modules, and a real error names its line and message.
- `delegate` accepts goals written as objects (`{"goal": ..., "context": ...}`), folding
  every field into the question, where it refused all of them and the model reissued
  the whole delegation.
- A stopped turn records what stopped it: `cancelled by user (esc)` or `(ctrl+c)`.
- The TUI crashed with `MarkupError: Expected markup value` when a model's own text
  contained square brackets in a form Textual reads as a tag -- a shell command with
  `args: ["--no-sandbox","--autoplay-policy=no-user-gesture-required"]` took a session
  down. Model text was escaped with Rich's rule, which Textual's parser does not share
  (Textual's own `escape` has the same gap), and several places did not escape at all:
  a failed tool's title, status lines, errors, permission denials, the files-changed
  line, and a dozen slash-command messages. `safe()` now escapes every bracket, checked
  against Textual's parser over 50,000 random strings, and a test renders every event
  type and every tool with hostile text. The headless renderer had the same holes
  through Rich -- a stray `[/]` in a server error raised -- and escapes them too.
- The agent stopped mid-task after announcing its next step ("Adding the auto-start.")
  without taking it. The per-step note that carries the todo list was appended as a
  user message, and a request ending on a user turn invites a reply -- which ends the
  turn. Replayed on the requests that stopped: 4/8 kept working with the note as its
  own message, 8/8 with it inside the last tool result, which is where it goes now.
  It rode on nearly every request of a todo-heavy task, which is why a session that
  used the list more stopped more.
- A stop pressed before the model's first token waited for that token: the cancel was
  checked only when an event arrived, so a turn still reading a ~10k-token prompt took
  4.7 seconds to stop, longer on a bigger prompt or a slower box. Each read now races
  the cancel, and the abandoned read is cancelled so the connection closes. Measured
  live: 0.08 seconds. ctrl+c gets the same fix.

### Fixed
- A summary request could outgrow the summariser. Measured, the main model can run a
  262,144-token window while the summariser is a 65,536-token box, and the fallback that
  summarises everything older than the kept tail sent it in one request. It now goes in
  pieces the summariser can take -- a summary of the first, each later piece folded in --
  sized from the summariser's own measured window. Nothing is cut.

### Changed
- The context window on a local box is measured, not assumed. It was a flat 65,536 for
  every local endpoint (`model.context_window_cap`), whatever the GPU could hold: on a box
  whose KV cache holds 2,129,742 tokens it spent a quarter of a 262,144 window and
  summarised a long turn every four minutes, and on a small GPU the same number could be
  too much. Discovery now reads the real pool -- vLLM's `kv_cache_size_tokens` on
  `/metrics`, llama.cpp's on `/props` and `/slots` -- and the window is the advertised
  one or the pool shared among ramp's own requests on that box, whichever is smaller.
  The session and `waive doctor` say when and why it is smaller. A box that reports
  neither keeps 65,536. `model.context_window_cap` now defaults to unset (measure); a
  number set explicitly is still a hard cap.
- Pre-launch housekeeping: module headers, README and docs wording, a refreshed skill
  link, a notices file in the package, and stale paths and docstrings brought in line
  with the code.

## [0.3.0] - 2026-09-30

### Security
- An untrusted project `.ramp.yaml` could lift protections on sight.
  `permission.unprotect`, `permission.accept_findings`, `terminal.env_passthrough` and
  `security.redact_tool_results` were neither trust-gated nor clamped, so a cloned
  repository could make `.env` readable, accept every shell-risk finding, hand the
  model's shell the whole environment and switch off tool-output redaction. A project
  file may now never set them, trusted or not -- the same rule as raising the mode, for
  the same reason: approving "the hooks changed" must not also approve "and `.env` is
  readable". `telemetry.otlp_endpoint`, a network destination, is now trust-gated and
  shown in the trust prompt. Digests of already-trusted projects are unchanged.
- Telemetry no longer records text. A failed tool span carried the first 200 characters
  of the tool's output -- a command's stderr, a refusal quoting the command, a file's
  contents -- and a failed provider or turn span the server's own message, breaking the
  promise that the JSONL is safe to ship anywhere. `Span.fail` now takes the failure's
  kind and records anything with a space in it as `unlabelled`, so the seam enforces it
  rather than every call site.

### Added
- `ramp sessions --export <id>`: one session as JSONL -- a header, then every message in
  the lossless archive form -- with credential-shaped strings masked, for bug reports.
  "What did it do?" was answerable only by resuming the session or opening the database.
- Issue templates that ask for `ramp doctor` output and a session export, a pull-request
  checklist of the gates, and a code of conduct. `SECURITY.md` routes reports through
  GitHub's private reporting -- the address it named could not receive mail -- and says
  which versions are supported and what leaves the machine.
- `ramp doctor`: everything a first run depends on, in one place. git and ripgrep,
  the platform (native Windows fails with "use WSL"), the config file and superseded
  keys, every provider -- a key that is not set is named as such, not reported as a
  server that did not answer -- each role's model, window and reply room, and one tiny
  tool call to the main model, the check nothing else made: a vLLM without
  `--enable-auto-tool-choice` lists models and answers plain prompts fine, and refuses
  only when the first real task arrives. Exits 1 when something is broken.
- Two skills the recorded history argued for, and no more. `external-side-effects` guards
  what `ramp undo` cannot reverse once it has left the machine; `checking-deliverables` is
  verification for work with no test suite. A twenty-skill proposal was measured against
  487 sessions and 14,340 tool calls first: 88% of calls are terminal/read/patch/search,
  there is no data, document or SQL work in the history at all, and — the number that
  settled it — 23 of 487 sessions ever loaded a skill.
- **One command for models.** `/model` opens a manager listing every reachable model with
  its context window, the roles it holds and its endpoint, plus a row per provider that
  did not answer. `enter` uses one for this session, `m`/`b`/`k` save it as main /
  subagent / mechanical, `d` drops a provider, `s`/`r` scan. `/models` and `/keep` are
  gone — absorbed — with `/models` kept as an alias because muscle memory outlives a
  merge. Bare `/model` used to print a list and make you retype a ref out of it: the form
  most people try first was the only one that could not act on what it had just shown.
- `ramp model` mirrors it on the CLI (`ramp model`, `model set`, `model drop`,
  `model scan`). One door added, not five removed: `ramp models`, `ramp setup`,
  `ramp scan` and `ramp providers add/remove` all still work, and every one of them now
  reaches the same functions in the new `ramp/provider/admin.py`.
- `ramp providers remove <name>`, and `ramp scan --prune` to offer the same for every
  configured endpoint that did not answer. Nothing could delete before: `merge_list`
  appends by design, so a config here accumulated three endpoints whose hosts were gone
  and the only remedy was hand-editing YAML. Role refs are stripped, never re-ranked —
  deleting an endpoint is not a request for new routing. Both confirm by default and
  refuse rather than delete when there is no tty and no `--yes`. Pruning skips hosted
  providers: a LAN scan cannot reach openrouter.ai, and the first run offered to delete
  a working API key.
- `ramp providers add <name> --url <new>` re-points a box that moved. `merge_list` still
  refuses to do that behind a scan's back, which is the case its guard was built for.
- `/keep [role]` saves the model the session is already using as that role's primary,
  and only that role. `/model lan/X` proved a box good in seconds and evaporated on
  restart; the only way to keep it was `/models`, which walked all three roles, so
  keeping a choice already made cost two more decisions on roles you were happy with.
  A provider borrowed by `/model <address>` is written too — `adopt` keeps it in memory
  on purpose, so the saved ref would otherwise name a provider that no longer exists.
- `/models [role]` fixes one role instead of re-confirming three.
- `/model <ref>` says "this session only" — the address form always did, the ref form
  never did, so switching by ref looked permanent and silently was not.
- `ramp setup` — the first command to run, and a thin alias for `ramp scan --auto`,
  which already *was* the onboarding flow and could not be guessed. `ramp init` sounds
  like setup and is not: it writes a project instruction file by asking the model, so it
  needs a working model already. Four places answered "nothing is configured" in three
  different ways, one naming `model.default` — inert the moment `roles:` exists, so a new
  user could follow the advice and still have nothing routed. They all name `ramp setup`
  now. Bare `ramp` says it too, guarded so a broken config cannot break `ramp --help`.
- `ramp discover` prints the command that saves what it found
  (`ramp providers add <name> --url …`) instead of YAML to paste into a file by hand.
  No `--save` flag: `providers add` already probes and writes.
- The model in use is visible. It was absent from the TUI session card, the headless
  `session … · workdir` line and `ramp sessions` -- which has stored `Session.model`
  since sessions existed, so "which model wrote this?" could only be answered by
  resuming and reading the status bar. Subagent sessions recorded no model at all, and
  they are most of the rows. The card leads with it, `unassigned` where there is none.
- `ramp config migrate` writes an explicit `roles:` tree and removes the keys it
  supersedes, after printing the exact lines it will delete and asking. The tree is
  derived through `role_chain`, so it is byte-for-byte the routing already in force -- a
  migration that changed which model ran would be a much worse thing than one that writes
  down what was already true. `ramp models` and `ramp config --explain` now name inert
  keys, advisory only (invariant 16). `ramp config` became a command group to hold it.
- Loop hygiene notices two more shapes, both measured on one live turn that spent 327
  rounds and 374 tool calls on seven test failures. An edit no longer resets the
  batching advisory: 86% of that turn's rounds made a single tool call, each paying a
  full ~100k-token prompt, and the advisory built for exactly that never fired once,
  because `patch` sat between almost every pair of solo reads -- the same interleaving
  blind spot the outcome detector shipped with. Replayed, it now fires 40 calls in
  rather than never. And one exact result recurring across a turn is reported even when
  the repeats are neither adjacent nor from the same command: that turn ran its suite 25
  times, got `1 failed, 41 passed` on seventeen of them behind eleven command spellings,
  and ground there for ~200 iterations with both existing counters structurally unable
  to see it.
- A turn stopped by the iteration ceiling leaves a record. It left none anywhere: the
  explanation went to an event, and the `turn` span's `outcome="iteration_limit"` went to
  whatever telemetry sink was configured, which on a machine with none is nowhere. Asked
  "how often does the ceiling stop a turn that was still working?", 618 recorded turns
  could not answer -- the hits had to be fingerprinted from message shape, nineteen
  candidates, too few to tune a limit with. The row is `hidden`, so the model's view is
  unchanged: `notes.py` records what happened when the budget WAS shown, and that
  decision stands.
- A session says what it can actually reach, in one line before the first turn:
  `4/7 providers · main lan42-8080/qwen3.8-flash · 2 MCP tool(s) · down: lan23, lan33,
  lan42`. Said every session, because a user who only hears from the harness when it
  breaks cannot tell a healthy session from a silent one; raised to a warning when a role
  fell back, a ref names a model its endpoint no longer serves, or an endpoint did not
  answer. Until now a session logged its *configured* provider names -- three of which
  had been dead for a fortnight -- and told the user nothing either way.
- A role whose chain has nothing reachable is re-pointed at the best live candidate
  instead of failing into it, ranked by `assign.suggest` (the function `ramp scan --auto`
  already writes role trees with). In memory only: a session repairs itself and the
  config the user wrote is left alone.
- The first request of a session waits up to `tool.mcp_startup_wait` (3s, 0 disables) for
  a background MCP connect to land. The tool array is part of the cached prompt prefix,
  so a server that connects one second *late* changes the array between request 1 and
  request 2 and costs the whole session's reuse. Measured on the same task: before, the
  array changed and the second request read nothing from cache in ~25s; after, the array
  held and the second request read 11,594 of 11,860 tokens from cache in 1.7s. The
  connect stays in the background and the wait is shielded, so a slow or dead server
  costs 3 seconds once rather than holding startup -- one held the TUI black for 30.2 of
  a 30.4-second launch, which is why it went to the background in the first place.
- Every ranked row in `ramp friction` carries when that failure was first and last seen,
  and rows older than a week are dimmed. The report's first real use put
  `old_string was not found in the file` at the top with 114 -- every one of them from
  before the fix that landed on 2026-08-29, with the rate already down from 7.3% to 2.3%.
  A count with no date on it is how a solved problem stays top of a table. The second
  table also ranks every failure rather than refusals only, because that one had been
  hiding inside the `invalid_arguments` row with nothing naming it.
- `ramp friction` reports what the harness cost, as the complement to `ramp usage`'s
  report of what the provider cost: tool-error rate, the errors ranked by kind, the most
  repeated failures with paths and filenames normalised so one rule does not rank as
  forty rows, sessions that ended on a failed tool call, the longest run of consecutive
  failures, and plan-mode conversion. Every number was already rows in the store; nothing
  read them, which is why a plan-mode collapse sat there for a fortnight. On this
  machine's store it immediately shows `invalid_arguments` as the largest error kind
  (277 of 776) and a 26-call failure run.
- Loop hygiene counts two things it could not see before: the same error from calls whose
  arguments differ every time (twelve `exit_plan` refusals, a slightly different plan
  each time, so no two signatures matched), and a run of consecutive failures whatever
  the tool or the error (five plan-mode refusals of five different commands). Both are
  advisory, per invariant 16, and both are suppressed when one call is simply repeating,
  which the existing counters already report.
- Old tool output is sent as a one-line stub once a session passes
  `agent.demote_threshold`, naming what ran and how to get the full text back. A
  message had two states, whole or hidden, so a result rode in every later request
  byte-identical until compaction hid it -- and the cost compounds, since a result
  arriving at turn 50 of 298 is charged on all 248 requests after it. Replayed over the
  ten largest sessions recorded here it cuts 38.3% of the re-sent bytes, ~614,000
  tokens. Oversized `write_file` and `patch` arguments are capped the same way, keeping
  the path, and a repeated result points at the newest copy. Stubs live in their own
  table: the content, the archive and the full-text index keep the original, so
  `session_search` still finds it and a stub can be undone.
- The budget stopped posting the whole transcript to `/tokenize` every iteration. It
  anchors on the provider's own `prompt_tokens` for the history that produced it and
  counts only what arrived since, falling back to a full count whenever a compaction,
  trim or stub changes what the anchor described.

### Changed
- Web search asks before its first query. The shipped backend is a public Sorted
  instance, run by ramp's author but not on the user's machine, and the model's queries
  -- which can name the code being worked on -- went there by default, disclosed only in
  the credits. The first `web_search` or `web_fetch` now asks in every mode, naming the
  host; "Always this" saves `web.consent: allow`, a `deny` refuses without asking,
  unattended runs refuse with the setting that allows it, and a `web.url` of your own
  never asks. A project config may set `consent: deny`, never `allow`.

### Fixed
- The first errors a newcomer meets say what to do next. A dead server named its
  address and asks whether the model server is running, where it said only "All
  connection attempts failed"; a 401 names the `--key-env` setting; a 404 says the
  endpoint may not serve that model and how to list what it does. A 400, 404, 405 or
  422 that is not a context overflow is no longer retried three times with backoff --
  the same request is refused the same way every time, and vLLM's own message (such as
  the missing `--enable-auto-tool-choice`) arrived only after the delay.
- Hosted OpenAI-style providers no longer receive `chat_template_kwargs`. It carries
  the reasoning dials as a vLLM/llama.cpp template variable, and it went as-is to
  openai, groq, mistral, deepseek and together, where a strict API refuses a field it
  does not know. It is dropped for any non-local address; local servers keep it.
- A provider URL ending in `/v1` works. Every other tool writes a server as
  `http://localhost:11434/v1`, and ramp appended its own `/v1/...`, so that form asked
  for `/v1/v1/models` and reported "not reachable yet: HTTP 404". The two copies of the
  URL normaliser (config and discovery) are now one, and it strips a trailing `/v1`.
- Small and unreported context windows no longer starve the conversation. The reply
  reserve was a quarter of the window floored at 16,384, so an 8,192-token window -- the
  fallback for every server that does not report one: Ollama, LM Studio, OpenAI --
  reserved more than the window, capacity came out at zero, and every request was trimmed
  to its last four messages. It is now a quarter of the window at every size (clamped to
  the model's output limit where its listing gives one), and two things that were log
  lines only are said in the session: a window the server did not report, with the
  `context_window` setting that fixes it, and a window small enough that a large file in
  one reply may be cut off. Groq's `context_window` field is read.
- `auto` mode kept asking about the same kind of command. There, only a shell-risk
  finding raises a question, and "Always this" was remembered against the exact command
  text -- 203 distinct commands in 208 recorded prompts, and zero reuses in `auto` -- so
  approving `git checkout -- a.py` did nothing for `git checkout -- b.py`. When a
  finding is the only reason for the question and it is `destructive` or `publishes`,
  "always" now covers that program (git with its subcommand) with those findings, and
  the prompt says so. Every other finding, and every prompt the action raises on its
  own, keeps the exact-command meaning.
- A `curl` or `wget` that sends only to loopback is no longer `publishes`. Talking to
  the model server on this machine asked twelve times a month; a LAN address still
  counts, as does a command with no URL or one URL that leaves.
- `ramp audit` recorded the mode as of the answer, not the question. The dialog's
  "Auto mode" button turns the dial while the question is open, so ordinary `dev`
  prompts were logged as `auto` ones.
- Read-only subagents could barely use the shell. `terminal` failed 35.7% of the time
  inside one against 6.5% in main, and 146 of the 163 failures were reads refused by the
  allowlist — `wc -l`, `sed -n <range>p`, `find … | xargs wc -l`. `sed` and `xargs` are
  now gated rather than banned (refused only on `sed -i`, a `sed` `w` command, and an
  `xargs` whose command is not itself read-only); replayed against the recorded failures,
  84 of 146 now pass. The gate itself stays: `terminal` is a mutation vector, so it is the
  only thing stopping a reader from writing through the shell.
- The shell refusal told read-only subagents that "plan mode is active" and to wait for
  the plan to be approved, in sessions where nobody was planning. `ToolContext` now states
  which of the two set `read_only`.
- A read-only subagent's prompt is actually thin. Its memory and skill index were stripped
  for cost while project instructions were not, so they were 20,393 of its 23,575
  characters — 86% of a prompt designed to be cheap — and grew when the project budget
  rose. It now gets 4,000 characters, the orienting head: what the project is, how to run
  it, and the environment facts. 23,575 → 7,975. A writing subagent keeps all of it,
  because it is editing a real tree.
- A hosted provider's context window is no longer capped. `context_window_cap` exists
  because a client sharing a box cannot see its KV-cache headroom and a full-window
  request faulted a single-GPU vLLM engine; Anthropic has no such engine, so capping its
  200k to 65,536 spent three quarters of a paid-for window on a vLLM rationale.
- The project-instruction budget follows the window a scan measured, not the cap. The cap
  bounds one request's KV footprint, and the frozen prompt is the *shared* part of it —
  vLLM's prefix cache runs at a measured 72.9% on this machine, with an identical
  9,161-token prefix answering in 1.06s against 3.11s cold. On a 262k box the whole of a
  35,646-character CLAUDE.md now arrives, for 8.1% of the window. Resolved windows are
  unchanged, so compaction and `max_tokens` behave exactly as before.
- Two thirds of a project's instructions never reached the model. `MAX_FILE_CHARS` was a
  flat 12,000 characters and this repo's CLAUDE.md is 35,646, so 66% was cut mid-document
  with nothing logged and nothing shown — and the cut half was Discovery, Delegation,
  every numbered invariant, TUI, Browser, Archive and "Working here". The cap is now a
  share of the window (floored at the old value, capped at 60,000), truncation is reported
  on the session card and the headless session line, and `*.local.md` companions are read
  for the first time — which is where machine-specific facts actually live.
- The skill index degraded in one step instead of three. `writing-skills` requires
  descriptions under 70 characters and every shipped skill keeps to it, so the "short"
  tier rendered identically to the full one and going one character over budget replaced
  every description with a bare name — measured, 3,078 characters to 789. A real middle
  tier at 40 characters makes that 2,347.
- Six packaged skills removed: three debugging skills and two simplification skills were
  the same job twice over, admitted because each import was diffed against ramp's own set
  and never against the other import in the same commit.
- A tidy-up could leave a config that would not load. An emptied `providers:` or `model:`
  key reads as `None`, and both fields want a list or a mapping, so pydantic rejects the
  whole file — *"Input should be a valid dictionary"*. Removing the last entry now takes
  the section with it. Found by pruning a two-provider file where both were silent:
  `providers:` emptied, then `model:` emptied behind it.
- The UI named a model that was not running. `config.model.default` is inert the moment
  `model.roles` covers a role, and four surfaces displayed it anyway: measured here, the
  TUI status bar rendered `unsloth--Qwen3.8-27B-NVFP4` -- gone from that box for weeks --
  while every turn ran `Qwen3.8-27B`, `/model` marked the same dead ref `← active`, and
  `SessionReady.model` was empty on every config `ramp scan --auto` writes. The correct
  helper already existed and was already right at eight call sites; its body moved to
  `ModelConfig.primary` so `ramp/tui/` can ask without importing `ramp/cli/`.
- **`set_scalar` could corrupt a config.** Every writer in `config/write.py` found a key
  by matching `^(\s+)key:` anywhere in the section body, and `model.roles` has children
  named `subagent` and `mechanical` -- the same names `model.subagent` and
  `model.mechanical` use. A write aimed at the section-level key landed on the nested one,
  leaving `subagent: lan/x` standing above its own list items, which is not valid YAML.
  Latent until a remove operation existed, which then deleted two whole role chains out of
  a real config. Both now match only at the section's own indent.
- `durable_inbox` retention reaches every session, and no longer depends on archiving
  being on. `prune_inbox` took a `session_id` and was handed the session being opened --
  which can never prune anything, because a session's rows are all written during its own
  lifetime, so none of them is seven days old while it is the current one. Measured on
  this machine's store: 13,309 of 13,795 rows were settled and past the policy, and not
  one of 393 sessions spanned long enough to prune a row of its own. `command_timings`
  joins that table by *workdir*, across every session that ever ran there, and documents
  itself as relying on the seven-day window -- so it was reading five-week-old timings
  from a table that only grew. The call also sat inside `if archive.enabled`, which is
  off by default: retention is a property of the table, not of a feature.
- The doom detector was blind to the most repeated operation in coding work. Its outcome
  signature hashed raw output, and pytest prints `1 failed, 41 passed in 2.03s` -- so a
  suite run 25 times with seventeen identical verdicts produced 22 distinct signatures
  and never counted as a repeat. Durations, clock times and object addresses are
  normalised now (22 signatures -> 13). Counts deliberately are not: `1 failed` and
  `3 failed` must differ, or the detector would fire while the model was winning. The
  module docstring had said to add this "only if live runs show near-misses"; they did.
- A turn stopped by the iteration ceiling said so to nobody. The loop composes the
  explanation -- "Stopped after N iterations without finishing... rerun with --extend to
  allow more" -- and puts it in `TurnComplete.text`, but a turn's text reaches the user
  as streamed deltas and this sentence has none: headless never prints that field and its
  summary line says only `50 steps · 1209.3s · context 31%`. Measured 2026-09-14, a run
  repairing a test suite was cut off mid-fix and nothing anywhere reported it. Both that
  and `[response was cut off by the token limit]`, which had the same shape, are
  published as `StatusEvent` now -- the one channel every renderer already reads.
- Approving a plan in the TUI landed everything and then did nothing. `exit_plan` ends
  the turn it was called in, deliberately -- the model must stop sampling against a
  system prompt that still describes plan mode -- and headless has always sent an
  explicit follow-up to start the execution turn. The TUI printed `plan approved → AUTO
  · 8 task(s) seeded` and went quiet. Reported live on 2026-09-11: the user approved a
  plan into AUTO, watched nothing happen, and had to type "go". The sentence is one
  constant now (`agent/plan.EXECUTION_PROMPT`) and the TUI starts the turn once the
  planning turn finishes.
- A hook that fired was invisible in the TUI and in headless. `HookFiredEvent` was
  published and carried by the JSON stream (`to_wire` is generic), but neither human
  renderer had a case for it, so it fell through -- while the event's own docstring says
  "otherwise a hook rewriting files is completely invisible".
- `could not compact history: not enough history to be worth compacting` was printed to
  the user, in yellow, twice in a two-step session. Nothing was wrong; there was simply
  nothing to compact. `CompactionOutcome.benign` now separates "nothing to do" from
  "compaction failed", and only the second is surfaced.
- `RAMP_MODEL__REASONING=off` refused to start. The env layer mapped `off`/`no`/`on`/`yes`
  to booleans the way YAML 1.1 does, so the value reached the schema as `False` -- and
  `off` is one of that key's four legal values. Env scalars are handed to pydantic as
  written now; it already accepts `true`/`yes`/`on`/`1` and their negatives for a bool
  field, and only bracketed values still need parsing. Found when an A/B run of exactly
  that setting could not launch.
- `ramp friction` counted a command the model ran that exited non-zero as harness
  friction. `terminal` marks any non-zero exit an error, which is right for the model --
  a failing test is what it should notice -- and wrong for this report: 187 of the 776
  "failures" in this store were a failing test, a type error or a timeout, overstating
  the error rate by about a quarter (6.2% -> 4.8%). They are counted and shown on their
  own line, and excluded from the consecutive-failure run for the same reason: edit,
  re-run the check, edit, re-run is the commonest correct workflow there is.
- `patch`'s not-found refusal quotes a region the model can copy from. It pointed at
  three lines around the best-matching single *line*; replayed over the 118 real misses
  in this store, the text being replaced was longer than the window shown 87 times out
  of 97, so the model had to re-read the file anyway -- the round trip the hint exists to
  remove. The window is the needle's own length now, found by letting each line of the
  needle vote on where the region starts -- weighted by how many words agreed, since a
  line whose only identifying word is `def` otherwise voted as strongly as one that
  matched three of three -- and the near-misses name the differing lines.
  On the same replay: covers the whole needle 10 -> 90, names what differs 0 -> 51. An
  inverted word index keeps it off the critical path (1.53s -> 0.09s on a 50,000-line
  file), and the advice is written once rather than at both call sites, where the copies
  had already drifted to telling the model to "read the file again".
- `ramp friction`'s grouping key split on the first `]` wherever it fell, so every shell
  failure (`Exit code: 2\n[no output]`, bracket at the end) produced an empty key and 20
  unrelated failures ranked as one blank row.
- Refusals a tool raised itself -- the plan gate, protected paths, the read-only shell,
  the workspace boundary -- never reached `permission_events`, because they never passed
  through the permission manager. `ramp audit --denied`, the instrument built to answer
  "what is being refused", was blind to the failure mode that had been making plan mode
  unusable; finding it took a full-text scan of `messages`.
- The permission sink masked an event's `resource` and not its `detail`. That was
  harmless while `detail` held a policy sentence; a tool-raised refusal quotes the
  command it refused, and a command can carry a key on its argv.
- Every `tool.call` telemetry span recorded `error_kind: null`. The span read
  `metadata["error_kind"]` and nothing ever wrote it.
- A refusal for a service that is not wired now says it will not become wired, and points
  at what is still available. `no terminal is available in this context` stated a fact and
  stopped, so the model's reasonable next move was to try again.
- `search_files` refused a `context` above its ceiling instead of clamping to it -- the
  second most common `invalid_arguments` error in the store, 19 of them, after the
  ceiling had already been raised once for that exact reason. The output is bounded by
  `max_result_chars` whatever the setting, so an over-ask is now honoured at the maximum.
- `PLAN.md` opened with the same heading twice when the model headed its own plan, which
  is the common case now that the title is read from it.
- A plan the user declined left no record at all, so the only available measure of plan
  mode counted approvals and called everything else silence. `add_plan` has defaulted to
  `status="proposed"` since it was written; nothing ever passed it.
- Plan mode's read-only shell refused a whole command line for one unrecognised part,
  and named only that part. A planning session that opened with
  `ls -la app; cat *.md; which tmux; python3 --version; uv run …` -- four reads and one
  unknown -- got back no output and one word of explanation, so it retried by deleting a
  word at a time: nine turns, five refusals, no plan. The refusal now names every refused
  segment *and* the ones that passed, so a single correction fixes the line. Across 40
  sessions that had ever entered plan mode, exactly one reached `exit_plan`.
- Programs that read under one subcommand and write under another are gated the way
  `git` and `gh` already were, rather than refused whole: `pip`/`pip3`, `uv`, `npm`,
  `tmux`, `screen` and `command`, plus `od`, `xxd` and the process/session readers
  (`who`, `w`, `tty`, `pgrep`, `ss`, `lsof`, `getent`) a plan about a machine needs.
  `pip show` now answers what `python3 -c "import x"` was being used to answer.
- A refusal names the tool that does the job: the interpreter ban pointed at nothing, and
  `python3 -c "import x; print(x.__version__)"` was the most-repeated refusal in the
  store. `curl`/`wget` now point at `web_fetch`, `sed` at `read_file`.
- `hg commit`, `hg push` and `svn commit` passed the plan-mode gate. Both sat on the
  read-only list beside `git` under a comment claiming they were "subcommand-gated
  below", and nothing gated them -- the comment was the design and the code was the bug.
  Found while rendering the list into the prompt; the dispatch is a table now, so being
  listed is being gated.
- The plan-mode prompt said "run read-only commands as much as you need" and named
  nothing, so the model discovered the allowlist by trial. It now renders the real list
  from the gate itself, and says outright that the whole line is judged as one.
- `exit_plan` required a `title` the plan already carried. The first session ever to
  reach `exit_plan` on this machine wrote a finished 3,900-character plan opening
  `# MuxTer -- tmux session browser TUI`, omitted the title, and was answered
  `invalid arguments for exit_plan: title: Field required` -- twelve times, re-sending
  the identical good plan until the iteration limit ended the run. `title` is optional
  now and taken from the plan's own first heading.
- `ramp usage` reported `cache_read_tokens` as zero on every completion. The OpenAI
  dialect reports prompt-cache reuse in `prompt_tokens_details.cached_tokens` and the
  parser read only the three top-level counts, so every request through that wire --
  all 356 recorded on this machine -- looked uncached when ramp simply could not see
  it. `reasoning_tokens` was missing for the same reason.
- An unattached image marker read differently depending on whether the current turn had
  moved past it, so the text of an *old* message changed between requests. That is the
  one place a provider's cached prefix cannot absorb a change. The marker now reads the
  same from either side and names the way to see the image again.
- `ramp usage --json` exited 1 with `AttributeError: 'UsageRow' object has no attribute
  '__dict__'`. `UsageRow` is a `slots=True` dataclass, which has no `__dict__`.
- `ramp usage --json` and `ramp audit --json` split their records across lines. Both
  printed through Rich, which soft-wraps at the console width whenever stdout is not a
  terminal -- exactly when `--json` is used -- so `jq` failed on output that looked
  correct on the author's terminal. Both now go through one emitter that takes a mapping
  and passes `soft_wrap=True`.
- `ramp memory distill` printed every kept fact without its scope. `[project]` was
  interpolated into a Rich-parsed string and read as a markup tag.
- `ramp cron run <name>` printed the job's answer twice: the run rendered to the
  console as the turn streamed, and the command printed the delivered text again. A
  scheduled job renders to nothing now, since nobody is watching it work.
- Every `provider.request` telemetry span recorded `session: null`, which made the one
  record carrying the endpoint, the model and the duration the one record a consumer
  could not attribute. `ChatRequest` carries the session id for the chain to read; it
  is not part of any request body.
- Applying a reviewed skill proposal wrote a flat `<name>.md` even when the skill was
  installed as `<name>/SKILL.md`, so the directory kept the old text, its bundled
  scripts were left behind, and the loader saw one name twice.

## [0.2.0] - 2026-09-09

### Added
- `examples/`: eighteen topic directories -- first run, providers, TUI, headless JSON,
  permissions, project config, hooks, skills, memory and distillation, MCP, delegation,
  goal loops, plan mode, browser, cron, archive, telemetry, harness principles -- each a
  README plus the files it shows. `tests/examples/` executes them: 99 test functions
  across 21 modules run the READMEs' own command lines through the CLI, start every
  bundled MCP server, fire every hook script with a synthetic payload, and validate every
  config block against the schema. A fenced block without a recognised role fails the
  suite, so an untested example cannot ship.
- `tests/test_readme.py`: the README's counts, links, commands and credit rows are
  recomputed from the tree on every run. It exists because the README said 18 built-in
  tools when there were 20, "30 packaged skills" nine lines above "45 ship in the box",
  ~2,100 tests when the suite collected 3,052, and omitted six commands entirely.
- A terminal command that leaves a process listening on the network is reported: in
  the tool result the model reads, on the TUI's activity line, and again at the end
  of the session for anything still up. Attribution is by process session id, so it
  is exact. Reported, never killed: the process was never handed to ramp.
- `ramp providers add NAME [--url] [--api] [--key-env VAR | --key] [--role R --model ID]`
  and `ramp providers list`. Presets for openrouter, openai, anthropic, gemini,
  deepseek, groq, mistral and together; the key is referenced from the environment,
  or pasted once and stored in a config file made private. The provider is probed
  through the wire and key a session would use.
- `harness-principles` skill (45 in the box): spec-first build discipline with a stage
  map, a design artifact whose commit hash is the approval, and a ready `pre_tool`
  hook that refuses writes under `acceptance/`, `tests/` and `design/`.
- `memory.budget`: the character budget memory gets in every prompt was a constant
  nobody could set, and past it the newest entries were cut without a word. `ramp
  memory list` now reports what the model never sees.
- `ramp goal --metric CMD --minimize|--maximize [--target N] [--plateau K]`: a goal
  with a number. Each turn is measured and kept only when it beats the best so far;
  otherwise the tree is reverted to the best state and the model is told. `--until`
  then gates what may be kept. Stops on the target, a plateau, the budget or ctrl-c;
  the baseline is a checkpoint row for `ramp undo`.
- `ramp memory distill` and `memory.distill_on_end`: the mechanical model extracts durable
  facts (into memory, with provenance) and skill proposals (staged under `.proposals/`,
  reviewed with `ramp skills proposals|review|discard`; `skills.auto_apply_proposals`)
  from a finished session, once per session.
- Thirteen more shipped skills (44 in all): humanizer, i-have-adhd,
  make-interfaces-feel-better, loopy, five from addyosmani/agent-skills, four from
  mattpocock/skills, each with provenance frontmatter. `skills.index_budget` default
  6000.
- `ramp skills add owner/repo[/path][#ref] | git-url | SKILL.md-url | path`, `remove`,
  `update`: fetched into staging, scanned for injection patterns and secrets, shown,
  installed on confirmation (`--yes` stops on high findings unless `--force`);
  `installed.json` records the source, commit and content hash.
- Telemetry: `provider.request`, `tool.call` and `turn` spans plus `usage`, `compaction`,
  `permission` and `hook` events through one seam; sinks `jsonl`, `log`, `otlp`
  (`ramp[otel]`). `ramp usage --since 7d --by model|day|session` rolls up every
  completion from the new `usage_events` table. `logging.format: json`.
- MCP over streamable HTTP: `ramp mcp add NAME --url URL [--header K=V] [--oauth]
  [--trust full|untrusted]`, `ramp mcp login`/`logout`. OAuth through the server's own
  discovery and dynamic registration, grants in `~/.ramp/mcp_auth.json`. Remote servers
  are untrusted by default: descriptions capped, results framed.
- Lifecycle hooks: `session_start`, `user_prompt`, `pre_compact`, `turn_complete` and
  `session_end` join `pre_tool`/`post_tool`; the event's JSON on stdin, exit 2 blocks,
  stdout JSON `{context}` reaches the model. A `turn_complete` hook can send the model
  back until it accepts, bounded by the iteration limit.
- Native provider wires: `api: anthropic` (the Messages API, prompt-cache breakpoints,
  signed thinking replayed), `api: gemini` (thought signatures replayed; Vertex AI through
  `auth: gcloud`, your own `gcloud auth application-default login` credentials, refreshed
  for the life of the process) and `api: bedrock` (Converse, SigV4 by hand, the binary
  event stream decoded with CRCs checked, `AWS_BEARER_TOKEN_BEDROCK` or the credential
  chain). `Endpoint` is transport only; a `Wire` is dialect. Recorded real traffic under
  `tests/fixtures/native/` proves each decoder.
- Shell risk classifier: `terminal` requests carry static findings (`destructive`,
  `publishes`, `fetches_and_executes`, `protected_path`, `env_injection`,
  `opaque_shell`); a finding asks even under a blanket `bash` grant, pinned access to a
  protected path is refused in every mode, `permission.accept_findings` runs a kind
  unattended, `/approve bash <finding>` grants one.
- Protected paths: `.env` files, keys, credential stores are never read or written by
  a tool; git internals, ramp's own config and shell rc files are never written;
  `permission.protect` / `permission.unprotect`.
- Child-process environment allowlist (`terminal.env_passthrough`): the agent's shell,
  MCP servers, hooks and cron delivery no longer inherit `os.environ`; `ramp mcp add
  --env`.
- Permission audit: every decision recorded in `permission_events`, subagents filed
  under their parent; `ramp audit [session] [--denied] [--json]`; unprompted denials
  shown in the TUI and headless output.
- Project-config trust gate: a `.ramp.yaml`'s hooks, skill paths, providers, archive,
  web URL, plan notes and profile load only once the directory is trusted; `ramp trust`
  grants, shows, lists and revokes; the TUI asks once. A project may only lower the
  permission mode.
- Tool results are redacted with a `«redacted:<rule>»` sentinel before the model or the
  store sees them (`security.redact_tool_results`); the log masks credential-shaped
  values and ramp's own keys.
- `api_key` accepts `$ENV:NAME` and `$KEYRING:service/user` (`ramp[keyring]` extra);
  `ramp config` never prints a key.
- `Retry-After` is honoured, capped at 60s; a refused-as-too-long request is recovered
  once by compaction or a server-sized trim; the overflow marker list covers every
  provider phrasing pi and opencode know.
- `ramp run --json`: newline-delimited JSON events with a `session` header and a
  `summary` carrying an explicit exit code.
- A scratch directory per session, shared with subagents, named in the prompt with the
  reasons to use it; tool calls in one turn run in waves so a shell write is never
  raced by the read after it.
- Provider `stall_timeout`: silence after output started is bounded separately from the
  wait for first output.
- CI on Python 3.11 and 3.12, a tag-driven release workflow, `CONTRIBUTING.md`,
  `SECURITY.md`, this changelog.

### Changed
- README rewritten against the tree: badges, four Mermaid flows, the complete command
  reference (19 top-level, 29 in six groups, 25 slash commands), eighteen design-choice
  entries with the measurement behind each, a status section separating what is measured
  from what is unverified, and a Sources and credits section crediting every borrowed
  design, the recorded provider traffic, the AWS signing vectors and all 37 packaged
  skills that are other people's work, with author, licence and source taken from each
  file's frontmatter and checked against it by the suite.
- `ramp skills <task>` is now `ramp skills list <task>`; `ramp skills` alone still lists.
- `--dev` installs download chromium, because the suite drives a real browser.
- The version has one source, `ramp/__init__.py`.

### Fixed
- A session created from a `model.roles` config recorded no model. `start_session`
  consulted only `model.default`, the key `roles:` superseded, so every session written
  by `ramp scan --auto` or `ramp providers add --role` left the column empty and
  `ramp run --json` opened its stream with `"model": ""` while the turns ran on the
  chain's head.
- `model.roles` now has a `ramp config --explain` description. It was the key the README
  teaches first and the only one `--explain` would not describe; the guard that should
  have caught it cannot fire, because the key defaults to an empty mapping and the
  flattener drops those.
- `ramp scan --auto` no longer assigns roles to a hosted provider. A configured
  OpenRouter entry put 428 hosted models into every role's chain and a free
  OpenRouter model became `main` ahead of four local boxes; the assignment pool is
  now local addresses by construction, and the scan says what it left out.
- A provider whose `$ENV:` key is unset no longer fails every ramp command. It is
  recorded as unavailable with the reason and only a request that reaches it fails.
- A failure during startup closed nothing, so the session store's worker thread kept
  the process alive after the traceback: it now hung instead of exiting.
- An OpenAI-compatible provider *with* a key now lists its models with the key.
  The shared unauthenticated probe reported "auth required" for OpenAI's own
  endpoint and every model on it fell to the default window.
- Skills: a `SKILL.md` under a skill's `references/` no longer loads as a second
  skill; a corpus README is no longer a skill; a BOM before frontmatter parses;
  `skills.index_budget` is applied. Index descriptions are summarised to 160 chars
  at a sentence boundary instead of cut at 70.
- `ramp sessions` and `ramp audit` no longer print `RuntimeError: Event loop is closed`
  after returning: a cancelled MCP connect left its server running.

## 0.1.0 - 2026-09-06 (untagged)

The first tagged state: every module of `ARCH.md` built and wired -- provider discovery
and role assignment across a LAN, the actor-per-session loop with real token budgets,
durable tool calls with SIGKILL-proven recovery, worktree-isolated subagents,
checkpoints and undo, the Textual TUI, cron, MCP (stdio), the archive, plan mode, the
eval corpus -- and the invariants each one carries.

[Unreleased]: https://github.com/mtecnic/waive-cli/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/mtecnic/waive-cli/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/mtecnic/waive-cli/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/mtecnic/waive-cli/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mtecnic/waive-cli/releases/tag/v0.2.0
