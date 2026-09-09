---
title: TUI basics
tags: [tui]
needs: [none]
tested-by: tests/examples/test_tui_basics.py
---
# TUI basics

## What

`ramp tui` opens the interactive interface. It is not a second program: the TUI and the
headless renderer consume the same typed event stream from the same session actor, over
the same configuration, so anything you can see in one you can see in the other.

What the interface adds is the slash commands -- 25 of them -- and a transcript built
from widgets rather than a flat log, so a diff renders as a diff and a failing test can
be expanded instead of showing its first line. Tool work does not go in the transcript
at all: it narrates in a single line above the prompt while it runs, and a run of
consecutive calls of the same kind folds into one entry. Failures never fold.

## Files

None. The TUI reads `~/.ramp/config.yaml` exactly as `ramp run` does; there is nothing
to configure that is specific to it.

## Run

The TUI is interactive, so what is run here is the three commands whose output the
panels mirror. `/tools` shows this table -- every tool, the set it belongs to, and the
permission action it asks for:

```bash run id=tools
ramp tools
```

```text output id=tools
tool            set       permission  description
list_dir        file      read
patch           file      edit
read_file       file      read
search_files    file      read
```

A prompt answered headlessly creates the same kind of session the TUI creates:

```bash run id=ask
ramp run --quiet "name the file this project keeps its architecture in"
```

```text output id=ask
ARCH.md holds the specification.
```

`/sessions` in the TUI lists what `ramp sessions` lists, newest first, with the message
count each one holds:

```bash run id=sessions
ramp sessions
```

```text output id=sessions
id        updated      messages  title
```

## What to expect

Every slash command the interface answers. `/help` prints this list, generated from the
dispatch table, so it cannot drift from what exists:

```text tui
/approve    standing approvals for this session
/archive    mirror conversations to a git repo
/clear      start a fresh session (ctrl+l)
/compact    summarise history now
/context    where the context window is going
/density    how much room the transcript gets
/diff       changes since the last checkpoint
/effort     how hard the model thinks when it thinks
/goal       work toward a goal across many turns
/help       show this list
/init       draft a project instruction file for this repo
/last       reprint the last run of tool output in full
/memory     show, add or forget facts
/mode       how much ramp may do without asking (shift+tab cycles)
/model      list models, switch, or borrow one from an address
/models     assign a model to each role
/plan       toggle plan mode (investigate only)
/processes  background processes the agent started
/reasoning  the thinking behind the last answer
/search     find things said in earlier sessions
/sessions   recent sessions
/skills     skills, and what a task matches
/think      show or change how the model thinks
/tools      tools by group, and what is withheld
/undo       revert to the last checkpoint
```

Two of these are one dial rather than two. Permission mode and plan mode are separate
switches internally, but the badge shows a single answer to a single question -- how
much may ramp do unasked -- and shift+tab cycles it from least to most autonomous,
wrapping at the safe end rather than one keystroke past AUTO.

`/model` takes a ref (`lan/Qwen3.8-27B-NVFP4`) or an address (`192.0.2.42`, optionally
with a port). Given an address it scans that host's known ports, offers what it serves
and borrows the choice for this session only; nothing is written to the config.

## Variations

```bash doc reason=interactive
ramp tui --dir ~/code/myproject --plan
```

`--plan` starts in plan mode: the agent investigates and writes nothing. `--safe` and
`--auto` set the permission end of the same dial.

Verified by `test_the_tools_table_is_what_the_tools_panel_shows`,
`test_a_headless_prompt_is_listed_as_a_session`,
`test_the_readme_lists_every_slash_command`,
`test_every_documented_command_answers_in_the_running_app`.
