---
title: TUI basics
tags: [tui]
needs: [none]
tested-by: tests/examples/test_tui_basics.py
---
# TUI basics

## What

`waive tui` opens the interactive interface. It is not a second program: the TUI and the
headless renderer consume the same typed event stream from the same session actor, over
the same configuration, so anything you can see in one you can see in the other.

What the interface adds is the slash commands -- 25 of them -- and a transcript built
from widgets rather than a flat log, so a diff renders as a diff and a failing test can
be expanded instead of showing its first line. Tool work does not go in the transcript
at all: it narrates in a single line above the prompt while it runs, and a run of
consecutive calls of the same kind folds into one entry. Failures never fold.

## Files

None. The TUI reads `~/.ramp/config.yaml` exactly as `waive run` does; there is nothing
to configure that is specific to it.

## Run

The TUI is interactive, so what is run here is the three commands whose output the
panels mirror. `/tools` shows this table -- every tool, the set it belongs to, the
permission action it asks for, and the first sentence of its description cut at 60
characters. 18 rows on a default configuration; the elisions below stand for
the rows this page does not repeat:

```bash run id=tools
waive tools
```

```text output id=tools
tool            set       permission  description
browser         web       network     Drive a real browser: open a page, read
…
delete_file     file      delete      Delete one file in the workspace
…
list_dir        file      read        List the contents of a directory
…
patch           file      edit        Replace text in a file
…
terminal        terminal  bash        Run a shell command in the workspace
todo            planning  none        Track a multi-step task
…
write_file      file      write       Create a new file or completely replace
```

The count is not a claim about Waive in general: `waive tools` prints what the registry
makes *available*, so a withheld toolset (plan mode) or a connected MCP server changes
it. The test asserts the printed rows against `runtime.registry.available()` and the
number in the sentence above against the same list.

A prompt answered headlessly creates the same kind of session the TUI creates:

```bash run id=ask
waive run --quiet "name the file this project keeps its architecture in"
```

```text output id=ask
ARCH.md holds the specification.
```

`/sessions` in the TUI lists what `waive sessions` lists, newest first, with the message
count each one holds:

```bash run id=sessions
waive sessions
```

```text output id=sessions
id        updated      messages  model      title
…
```

One row per session, newest first. The elided row is the run above: an eight-character
session id, the local time it was last written, `2` messages -- the prompt and the
answer -- the model it ran on, and an em dash where no title has been generated yet. The
test matches that shape rather than the timestamp, which is not something an assertion
may read.

The `model` column reads `Session.model`, which has been recorded since sessions existed
and was shown nowhere: "which model wrote this?" could only be answered by resuming the
session and looking at the status bar.

## What to expect

Every slash command the interface answers, with the argument form each one takes.
`/help` renders exactly these lines -- name padded to 22 columns, then the summary --
from the dispatch table, so the list cannot drift from what exists:

```text tui
/approve [action [finding...]|clear] Standing approvals for this session
/archive [on|off|simple|advanced] Mirror conversations to a git repo
/bg                    Move the running command to the background (ctrl+b)
/clear                 Start a fresh session (ctrl+l)
/compact               Summarise history now
/context               Where the context window is going
/density [compact|normal|airy|auto] How much room the transcript gets
/diff                  Changes since the last checkpoint
/effort [default|low|medium|high] How hard the model thinks when it thinks
/goal [--turns N] [--until CMD] <goal> Work toward a goal across many turns
/help                  Show this list
/init [notes] | /init write Draft a project instruction file for this repo
/last                  Reprint the last run of tool output in full
/memory [add|forget]   Show, add or forget facts
/mode [name]           How much Waive may do without asking (shift+tab cycles)
/model [ref | host[:port]] Scan, choose and assign models — everything in one screen
/plan [off|done]       Toggle plan mode (investigate only)
/processes [log|kill <id>] Background processes the agent started
/reasoning             The thinking behind the last answer
/search [--here] <words> Find things said in earlier sessions
/sessions              Recent sessions
/shell [commands|processes] Every command this session ran, and what is still running
/skills [task]         Skills, and what a task matches
/steps [<n> [save]]    How many steps one turn may take
/tasks [cancel <id ...|all>] Background subagents and watches, and stopping them
/think [off|low|hybrid|high | effort <level>] Show or change how the model thinks
/tools                 Tools by group, and what is withheld
/undo [yes]            Revert to the last checkpoint
```

Two of these are one dial rather than two. Permission mode and plan mode are separate
switches internally, but the badge shows a single answer to a single question -- how
much may Waive do unasked -- and shift+tab cycles it from least to most autonomous,
wrapping at the safe end rather than one keystroke past AUTO.

`/model` takes a ref (`lan/Qwen3.8-27B-NVFP4`) or an address (`192.0.2.42`, optionally
with a port). Given an address it scans that host's known ports, offers what it serves
and borrows the choice for this session only; nothing is written to the config.

## Variations

```bash doc reason=interactive
waive tui --dir ~/code/myproject --plan
```

`--plan` starts in plan mode: the agent investigates and writes nothing. `--safe` and
`--auto` set the permission end of the same dial.

Verified by `test_the_tools_table_is_what_the_tools_panel_shows`,
`test_a_headless_prompt_is_listed_as_a_session`,
`test_the_readme_lists_every_slash_command`,
`test_every_documented_read_only_command_answers_in_the_running_app`,
`test_the_help_block_is_what_help_renders`.
