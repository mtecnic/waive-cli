"""Which shell commands are safe to run while planning.

Plan mode withholds every mutating tool, and `terminal` is mutating, so until now the
planning agent could not run `git log` to learn a project's commit conventions or
`git diff` to see what was already in flight. Those are read-only questions, and a plan
written without their answers is worse.

The four harnesses surveyed all take the opposite trade: Claude Code, grok build and
opencode leave the shell available in plan mode and rely on the prompt to stop it
writing. opencode's older prompt is the only one that names the vectors -- *"Do NOT use
sed, tee, echo, cat, or ANY other bash command to manipulate files"* -- which is an
admission that nothing structural is stopping it.

This is the third option: allow the shell, allow only commands on a list.

**One predicate, used everywhere.** grok build's plan-mode gate and its permission
bypass share a single function, on the grounds that two copies of "what is allowed"
will eventually disagree. `check_read_only` is that function here; `is_read_only` is
its boolean face.

**It fails closed.** Anything not positively recognised is refused. That stays -- but
the first classifier failed closed on things that plainly read, and the cost was not
"one message": measured across a week of real sessions it was **45% of every tool
error the harness produced** (79 refusals in 13 sessions). `ls X 2>/dev/null` was
refused because `>` was a substring test and discarding stderr looked like a write;
`grep -n "a\\|b" f` was refused because the separator regex split inside the quotes and
the fragments failed to parse; `cd /repo && git diff` was refused because `cd` --
which writes nothing, and whose persistence via ShellState is a *feature* -- was not
on the list; `git -C /repo diff` was refused because the option's argument was
mistaken for the subcommand; and `node -v` was refused because only `-V` was listed.
One live session spent 26 refusals trying to learn a Node version and ended up
running `strings /usr/bin/node`. Refused too, of course.

So the scanner is now quote-aware and single-pass: operators only count outside
quotes, redirects are parsed rather than substring-matched (suppressing stderr is not
writing; `> /dev/null` is not writing), and the refusal names the actual reason
instead of claiming tools are available that the caller just watched be denied.

The scanner itself lives in `shell_parse.py` now, shared with the risk classifier in
`shell_risk.py`: one parse, two judges, and they cannot disagree about what is inside a
string. This module keeps the lists and the refusals -- the *policy* of plan mode.

**The verdict is per segment, and it reports every one.** Fixing the parser fixed the
false refusals and left the expensive half in place: the judge stopped at the *first*
bad segment and the refusal printed the first 80 characters of the line. A model that
writes `ls -la app; cat *.md; which tmux; python3 --version; uv run python -c ...` --
four reads and one unknown -- got back no output and one word of explanation, so it
shaved a word per turn. Measured on 2026-09-11: nine turns, five refusals, no plan, and
the user left. Across 40 sessions that ever entered plan mode, exactly one reached
`exit_plan`. So `explain` returns *all* the refused segments and names the ones that
passed, because the model's next command is only as good as what it was told.

**And a refusal names the way through.** `python3 -c "import x; print(x.__version__)"`
is the most-repeated refusal in the store, because "is this package installed" had no
allowed answer at all -- the interpreter ban is right and the dead end was not. The
programs below that read under one subcommand and write under another are gated the way
`git` and `gh` already were, and `ALTERNATIVES` points the rest at the tool that does
the job.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ramp.tool.shell_parse import Segment, ShellParse, git_subcommand, parse

# Programs that only read. Deliberately short: a name earns its place by being something
# a plan genuinely needs, not by being harmless in the common case. The 2026-09-11 block
# is the store speaking -- every one of `uv`, `pip`, `tmux`, `command`, `od`, `xxd` and
# `npm` was refused in a real planning session -- plus the process/session introspection
# a plan about *this machine* has to survey, which is what the session that finally
# forced this was asking for.
#
# Deliberately ABSENT, so their absence is a decision and not an oversight:
# `dpkg` writes with -i/-r (`dpkg-query` answers the read-only questions); `ldd`
# executes the target's ELF interpreter, which is arbitrary code on a hostile binary;
# `sed` writes with -i and `awk`/`tee` write through their own syntax where this
# classifier cannot see it; `curl`/`wget` write with -o/-O and fetching is `web_fetch`'s
# job anyway -- the pin in tests/test_readonly_shell.py keeps all of them out on purpose.
READ_ONLY_PROGRAMS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "wc", "file", "stat",
    "ls", "dir", "tree", "find", "realpath", "basename", "dirname", "pwd",
    "grep", "egrep", "fgrep", "rg", "ag", "ack",
    "diff", "cmp", "comm", "sort", "uniq", "cut", "column",
    # Both subcommand-gated below. `sed` prints unless asked to write, and `xargs` is
    # read-only exactly when the command it runs is -- refusing the programs outright
    # cost 146 of the 163 shell refusals a read-only subagent hit, nearly all of them
    # `sed -n <range>p` and `find … | xargs wc -l`.
    "sed", "xargs",
    "echo", "printf", "date", "env", "printenv", "which", "type", "whoami", "uname",
    "python3", "python", "node",  # only with a flag that cannot write; see below
    "git", "hg", "svn",           # subcommand-gated below
    "gh",                         # subcommand-gated below; `gh api` can POST
    "jq", "yq", "xmllint",
    "du", "df", "ps", "top", "uptime", "id", "hostname",
    "man", "help", "true", "false",
    # `cd` writes nothing; the persistent working directory is ShellState's feature,
    # and refusing it killed every `cd X && <read>` a planning agent naturally types.
    "cd",
    "readlink", "sha256sum", "md5sum", "nproc", "strings", "dpkg-query",
    # Byte readers, peers of `strings`, both refused live while reading a binary.
    "od", "xxd",
    # Who and what is running: a plan about processes, terminals or sessions cannot be
    # written without them, and none of them changes anything.
    "who", "w", "tty", "pgrep", "ss", "lsof", "getent",
    # Subcommand-gated below, exactly as git and gh are: each reads under one verb and
    # writes under another, and refusing the whole program refused the read.
    "pip", "pip3", "uv", "npm", "tmux", "screen", "command",
})

# `git` is mostly read-only and occasionally not. Only these subcommands pass.
READ_ONLY_GIT = frozenset({
    "log", "show", "status", "diff", "branch", "remote", "tag", "blame",
    "describe", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
    "shortlog", "reflog", "config", "worktree", "stash", "grep", "whatchanged",
    "count-objects", "verify-pack", "check-ignore", "check-attr", "var", "help",
})

# `git config` flags that write however few positional arguments follow them.
# `git config --unset user.name` passed the positional-count check and wrote.
_GIT_CONFIG_WRITE_FLAGS = frozenset({
    "--unset", "--unset-all", "--add", "--replace-all", "--edit", "-e",
    "--remove-section", "--rename-section",
})

# `gh` command groups whose `list`/`view`/`diff`/`checks`/`status` forms only read.
# Everything else under gh is refused: `gh api` can POST, `gh pr merge` merges, and
# the create/edit/delete verbs are exactly what plan mode exists to withhold.
READ_ONLY_GH_GROUPS = frozenset({
    "pr", "issue", "repo", "run", "release", "workflow", "label", "gist",
})

# `hg` and `svn` sat beside git under a comment promising they were "subcommand-gated
# below", and they were not: `hg commit`, `hg push` and `svn commit` all passed the gate.
# The comment was the design and the code was the bug -- fixed 2026-09-11.
READ_ONLY_HG = frozenset({
    "log", "status", "diff", "cat", "annotate", "blame", "id", "identify", "paths",
    "summary", "heads", "branches", "tags", "manifest", "root", "version", "help",
    "parents", "tip", "grep", "files", "show",
})

READ_ONLY_SVN = frozenset({
    "log", "status", "diff", "cat", "info", "list", "ls", "blame", "annotate", "praise",
    "propget", "proplist", "help",
})

# `pip list` answers the question `python3 -c "import x"` was being used to answer.
# `install`, `uninstall`, `download` and `wheel` all write; `config` writes with `set`.
READ_ONLY_PIP = frozenset({"list", "show", "freeze", "check", "inspect", "help"})

# uv is a group-and-verb CLI. `uv run` executes whatever it is handed -- the single
# most dangerous word here and the one the model reached for first.
READ_ONLY_UV_GROUPS: dict[str, frozenset[str] | None] = {
    "version": None,          # no verb; prints and exits
    "tree": None,
    "pip": READ_ONLY_PIP,
    "python": frozenset({"list", "dir", "find"}),
    "tool": frozenset({"list", "dir"}),
    "cache": frozenset({"dir"}),  # `cache clean` deletes
}

# `npm view`/`ls` read (the registry read is a network read, which plan mode allows via
# web_fetch); `install`, `run`, `exec` and `publish` are exactly what it withholds.
READ_ONLY_NPM = frozenset({"ls", "list", "view", "info", "show", "outdated", "why", "help"})

# tmux and screen read through their list/show verbs and start a session when bare --
# the same trap as `git stash`, where the bare form is the writing form.
READ_ONLY_TMUX = frozenset({
    "ls", "list-sessions", "list-windows", "list-panes", "list-clients", "list-buffers",
    "list-keys", "list-commands", "show-options", "show-window-options",
    "show-environment", "show-buffer", "info", "server-info", "display-message",
})

#: The interpreters that are ON the read-only list, admitted only in the forms that
#: cannot run a script. Narrower than `shell_risk.INTERPRETERS` on purpose: perl, ruby
#: and php are not on the list at all, so they are refused as unknown programs and never
#: reach this check. Named apart from that set so the two cannot be confused for one.
VERSION_ONLY_INTERPRETERS = ("python", "python3", "node")

# An interpreter can write anything, so only the forms that cannot.
# `-v` is node's actual version flag; only `-V` was listed, and the model asked
# `node -v` every time, as anyone would.
SAFE_INTERPRETER_FLAGS = frozenset({"--version", "-V", "-v", "--help", "-h"})

# What to do instead. A refusal that only says no teaches the model to try twenty-five
# variations; the interpreter ban ran for weeks with no signposted alternative and
# produced the most-repeated refusal in the store.
ALTERNATIVES = {
    "python3": "to check an installed package run `pip show <name>` or `uv pip show <name>`; "
               "to read a file use `read_file`",
    "python": "to check an installed package run `pip show <name>` or `uv pip show <name>`; "
              "to read a file use `read_file`",
    "node": "to check an installed package run `npm ls <name>`; to read a file use `read_file`",
    "curl": "to fetch a URL use the `web_fetch` tool",
    "wget": "to fetch a URL use the `web_fetch` tool",
    "sed": "reading with `sed` is fine (`sed -n '1,20p' f`); only `-i` and a `w` "
           "command write -- to edit a file use `patch` once the plan is approved",
    "awk": "to filter a pipeline use `grep`, `cut`, `sort` or `column`; to read a file use "
           "`read_file`, to search one use `search_files`",
    "tee": "writing waits for the plan; to read use `read_file`",
}


@dataclass(frozen=True, slots=True)
class Refused:
    """One segment of the command line that plan mode will not run."""

    raw: str
    reason: str


@dataclass(frozen=True, slots=True)
class Verdict:
    """What plan mode makes of a whole command line.

    `blocker` is a refusal that belongs to the line rather than to any one segment --
    a substitution, a heredoc, a write redirect -- and when it is set the segments were
    never judged, because the parse cannot be trusted to say what would run.
    """

    allowed: tuple[str, ...]
    refused: tuple[Refused, ...]
    blocker: str | None = None

    @property
    def ok(self) -> bool:
        return self.blocker is None and not self.refused

    @property
    def reason(self) -> str | None:
        """The first thing wrong, in scan order -- what `check_read_only` returns."""
        if self.blocker is not None:
            return self.blocker
        return self.refused[0].reason if self.refused else None


def _gated(words: tuple[str, ...] | list[str]) -> tuple[str | None, str | None]:
    """The first two non-flag words after the program: (group, verb).

    Flags are skipped the simple way. A flag *value* mistaken for a positional fails
    closed -- it can only turn a read into a refusal, never the other way.
    """
    actions = [w for w in words[1:] if not w.startswith("-")]
    return (
        actions[0] if actions else None,
        actions[1] if len(actions) > 1 else None,
    )


def _check_vcs(program: str, allowed: frozenset[str], words: tuple[str, ...]) -> str | None:
    verb, _ = _gated(words)
    if verb is None:
        return None  # bare `hg`/`svn`, or a flag like --version: usage
    if verb not in allowed:
        return f"'{program} {verb}' is not a read"
    return None


def _check_pip(program: str, words: tuple[str, ...]) -> str | None:
    group, _ = _gated(words)
    if group is None:
        return None  # `pip --version`, bare `pip`: usage
    if group not in READ_ONLY_PIP:
        return f"'{program} {group}' writes; only {', '.join(sorted(READ_ONLY_PIP))} read"
    return None


def _check_uv(words: tuple[str, ...]) -> str | None:
    group, verb = _gated(words)
    if group is None:
        return None  # `uv --version`, bare `uv`: usage
    if group not in READ_ONLY_UV_GROUPS:
        if group == "run":
            return "'uv run' executes whatever it is handed"
        return (
            f"'uv {group}' is not a read; only "
            f"{', '.join(sorted(READ_ONLY_UV_GROUPS))} read, and not 'uv run'"
        )
    verbs = READ_ONLY_UV_GROUPS[group]
    if verbs is None:
        return None
    if verb is None:
        return None  # `uv pip`, `uv tool`: usage
    if verb not in verbs:
        return f"'uv {group} {verb}' writes; only {', '.join(sorted(verbs))} read"
    return None


def _check_npm(words: tuple[str, ...]) -> str | None:
    group, _ = _gated(words)
    if group is None:
        return None  # `npm -v`, bare `npm`: usage
    if group not in READ_ONLY_NPM:
        return f"'npm {group}' is not a read; only {', '.join(sorted(READ_ONLY_NPM))} read"
    return None


def _check_tmux(words: tuple[str, ...]) -> str | None:
    verb, _ = _gated(words)
    if verb is None:
        if len(words) > 1:
            return None  # `tmux -V`
        # Bare `tmux` IS `tmux new-session`: it starts one, during the mode whose
        # promise is that nothing changes. Same trap as bare `git stash`.
        return "bare 'tmux' starts a session; its list and show verbs read"
    if verb not in READ_ONLY_TMUX:
        return f"'tmux {verb}' changes the server; its list and show verbs read"
    if verb == "display-message" and "-p" not in words:
        return "'tmux display-message' without -p writes to the status line"
    return None


def _check_screen(words: tuple[str, ...]) -> str | None:
    flags = {w for w in words[1:] if w.startswith("-")}
    if flags & {"-ls", "-list", "-version"}:
        return None
    return "'screen' starts a session; only 'screen -ls' reads"


def _check_command_builtin(words: tuple[str, ...]) -> str | None:
    # `command -v foo` is `which`. `command foo` runs foo, bypassing every function and
    # alias -- which is the whole point of the builtin, and exactly what to refuse.
    if any(w in ("-v", "-V") for w in words[1:]):
        return None
    return "'command <program>' runs that program; only 'command -v' looks one up"


def _check_git(words: tuple[str, ...]) -> str | None:
    sub = git_subcommand(words)
    if sub is None:
        return None  # bare `git` prints usage
    if sub not in READ_ONLY_GIT:
        return f"'git {sub}' writes"
    # Positionals AFTER the subcommand, not after `git`: counting from `git` made
    # `-C /repo`'s value shift every later position, so `git -C /repo stash list`
    # was judged on the wrong word.
    actions = [w for w in words[words.index(sub) + 1 :] if not w.startswith("-")]
    if sub == "config":
        # `git config user.name` reads; a value writes -- and so do these flags
        # however few positionals follow, which the count alone missed.
        flags = {w.split("=", 1)[0] for w in words[1:] if w.startswith("-")}
        if flags & _GIT_CONFIG_WRITE_FLAGS:
            return "'git config' with a write flag writes"
        if len(actions) > 1:
            return "'git config' with a value writes"
        return None
    # Bare `git stash` IS `git stash push` -- it takes the working tree's changes
    # away, during the one mode whose promise is that nothing changes. So stash
    # demands an explicit read form where the others may run bare: `git tag`
    # lists, `git reflog` shows, but bare stash writes.
    if sub == "stash" and (not actions or actions[0] not in ("list", "show")):
        return "'git stash' writes; only 'git stash list' and 'git stash show' read"
    # These read only in their listing forms: `git tag` lists, `git tag v1`
    # creates, `git reflog` shows, `git reflog expire` destroys undo history.
    if (
        sub in ("worktree", "tag", "branch", "remote", "reflog")
        and actions
        and actions[0] not in ("list", "show")
    ):
        return f"'git {sub} {actions[0]}' writes"
    return None


def _check_gh(words: tuple[str, ...]) -> str | None:
    # Subcommand-gated like git. Flags are skipped the simple way; a flag value
    # mistaken for a positional fails closed, never open.
    group, verb = _gated(words)
    if group is None:
        return None  # bare `gh` prints usage
    if group in ("status", "search"):
        return None
    if group == "auth":
        if verb == "status":
            return None
        return f"'gh auth {verb or ''}' changes credentials"
    if group in READ_ONLY_GH_GROUPS:
        if verb in ("list", "view", "diff", "checks", "status"):
            return None
        return f"'gh {group} {verb or ''}' is not a read"
    return f"'gh {group}' is not on the read-only list"


#: How `sed` writes: in place, or with a `w`/`W` command, or a `w` flag on a
#: substitution. Everything else it does prints to stdout, which is reading.
_SED_WRITE_FLAGS = ("-i", "--in-place")
_SED_WRITE_COMMAND = re.compile(r"(?:^|[;{])\s*[wW]\s|/[a-zA-Z0-9]*[wW]\s*\S")


def _check_sed(words: tuple[str, ...]) -> str | None:
    """`sed` reads unless it is asked to write, and it usually is not.

    Refused outright before this, which cost 146 of the 163 shell refusals a read-only
    subagent hit -- `sed -n 290,340p file` is how you read a line range inside a
    pipeline, and the alternative offered (`read_file` with offset/limit) cannot be
    piped. The three write forms are narrow and detectable, so the gate is on those
    rather than on the program.
    """
    for word in words[1:]:
        if word.startswith(_SED_WRITE_FLAGS[0]) or word == _SED_WRITE_FLAGS[1]:
            return "'sed -i' edits files in place"
    scripts = [w for w in words[1:] if not w.startswith("-")]
    if any(_SED_WRITE_COMMAND.search(script) for script in scripts):
        return "that 'sed' script has a 'w' command, which writes a file"
    return None


#: `xargs` flags that take a value, so the program it runs is not mistaken for one.
_XARGS_VALUE_FLAGS = frozenset({"-n", "-I", "-i", "-P", "-d", "-L", "-a", "-E", "-s", "-e"})


def _check_xargs(words: tuple[str, ...]) -> str | None:
    """`xargs` is read-only exactly when the command it runs is.

    `find src -type f | xargs wc -l` is a read; `xargs rm` is not. Refusing the program
    outright refused both, and the read is the common one -- it appeared in the measured
    subagent failures. Judged by asking `_words_reason` about the argv xargs will
    execute, so xargs can never be a hole in the list it is checked against.
    """
    rest = list(words[1:])
    while rest:
        word = rest[0]
        if not word.startswith("-"):
            break
        rest.pop(0)
        base = word.split("=", 1)[0]
        if base in _XARGS_VALUE_FLAGS and "=" not in word and rest:
            rest.pop(0)
    if not rest:
        return None  # bare xargs runs `echo`
    if (why := _words_reason(rest)) is not None:
        return f"'xargs' would run it: {why}"
    return None


#: program -> the checker that decides its subcommand. A dict rather than an if-chain
#: because the chain is what let `hg` and `svn` sit in READ_ONLY_PROGRAMS under a comment
#: claiming they were gated while nothing gated them: here, being listed IS being gated,
#: and `GATED_PROGRAMS` is what the prompt renders, so the two cannot drift apart.
_GATES: dict[str, Callable[[str, tuple[str, ...]], str | None]] = {
    "git": lambda _program, words: _check_git(words),
    "gh": lambda _program, words: _check_gh(words),
    "hg": lambda program, words: _check_vcs(program, READ_ONLY_HG, words),
    "svn": lambda program, words: _check_vcs(program, READ_ONLY_SVN, words),
    "pip": _check_pip,
    "pip3": _check_pip,
    "uv": lambda _program, words: _check_uv(words),
    "npm": lambda _program, words: _check_npm(words),
    "tmux": lambda _program, words: _check_tmux(words),
    "screen": lambda _program, words: _check_screen(words),
    "command": lambda _program, words: _check_command_builtin(words),
    "sed": lambda _program, words: _check_sed(words),
    "xargs": lambda _program, words: _check_xargs(words),
}

#: The subcommand-gated names, for anything that has to describe the policy.
GATED_PROGRAMS = tuple(_GATES)


def _segment_reason(segment: Segment) -> str | None:
    """Why this pipeline segment is not read-only, before the alternative is added."""
    if not segment.raw:
        return None
    if segment.words is None:
        return f"could not parse {segment.raw[:60]!r}"
    words = segment.words
    if not words:
        # `VAR=x cmd` was judged on the program; a bare assignment has none.
        return "a bare assignment changes the shell's state" if segment.assignments else None

    return _words_reason(words)


def _words_reason(words: tuple[str, ...] | list[str]) -> str | None:
    """Why this argv is not read-only. Shared with `_check_xargs`, which runs one.

    Factored rather than copied: `xargs` has to ask the same question about the command
    it will execute, and two copies of "is this program allowed" is exactly the drift
    `scripts/duplication.py` exists to catch.
    """
    if not words:
        return None
    program = words[0].rsplit("/", 1)[-1]
    if program not in READ_ONLY_PROGRAMS:
        return f"'{program}' is not on the read-only list"

    if (gate := _GATES.get(program)) is not None:
        return gate(program, tuple(words))

    if program in VERSION_ONLY_INTERPRETERS:
        if words[1:] and all(w in SAFE_INTERPRETER_FLAGS for w in words[1:]):
            return None
        return f"'{program}' can write anything; only version/help flags are allowed"

    return None


def _check_segment(segment: Segment) -> str | None:
    """Why this pipeline segment is not read-only, or None if it is."""
    reason = _segment_reason(segment)
    if reason is None:
        return None
    program = segment.program
    hint = ALTERNATIVES.get(program) if program else None
    return f"{reason} -- {hint}" if hint else reason


def explain(command: str) -> Verdict:
    """Judge every segment of ``command``, not just the first bad one.

    Returning after the first refusal is what made a five-part probe cost five turns:
    the model could not see that four of its parts had been fine.
    """
    parsed = parse(command)
    if (blocker := _operator_refusal(parsed)) is not None:
        return Verdict(allowed=(), refused=(), blocker=blocker)
    allowed: list[str] = []
    refused: list[Refused] = []
    for segment in parsed.segments:
        if (why := _check_segment(segment)) is not None:
            refused.append(Refused(segment.raw, why))
        elif segment.raw:
            allowed.append(segment.raw)
    return Verdict(allowed=tuple(allowed), refused=tuple(refused))


def check_read_only(command: str) -> str | None:
    """Why ``command`` is not read-only, or None when it provably is.

    Fails closed on anything unrecognised -- but the reason it returns is the real
    one, because a refusal that misdescribes the rule teaches the model to try
    twenty-five variations instead of one correction (observed live).
    """
    return explain(command).reason


def _operator_refusal(parsed: ShellParse) -> str | None:
    """The first operator the parse saw that plan mode refuses, in scan order.

    Redirect policy: fd duplication (``2>&1``) writes nothing and never reaches the
    events; ``>``/``>>``/``&>`` are allowed only to ``/dev/null`` -- discarding output
    is reading with the lights off; ``<`` reads; heredocs stay refused: rare, cheap to
    refuse, and their bodies can smuggle anything.
    """
    for event in parsed.events:
        match event.kind:
            case "subst_dollar":
                return "command substitution ($(...)) is refused while planning"
            case "subst_backtick":
                return "command substitution (backticks) is refused while planning"
            case "procsub_in":
                return "process substitution (<(...)) is refused while planning"
            case "procsub_out":
                return "process substitution (>(...)) is refused while planning"
            case "heredoc" | "herestring":
                return "heredocs (<<) are refused while planning"
            case "redirect_write" if event.detail != "/dev/null":
                return f"redirects to {event.detail or 'a file'!r}"
            case "background":
                return "backgrounding (&) is refused while planning"
            case "error":
                return event.detail
    return None


def is_read_only(command: str) -> bool:
    """Whether ``command`` only reads. Fails closed on anything unrecognised."""
    return explain(command).ok


#: How much of one segment to quote back. Long enough to recognise, short enough that a
#: refusal listing six of them stays smaller than the output the command would produce.
_SHOWN = 70
_MAX_LISTED = 6


def _quote(parts: tuple[str, ...]) -> str:
    shown = [f"{p[:_SHOWN]}…" if len(p) > _SHOWN else p for p in parts[:_MAX_LISTED]]
    listed = "; ".join(repr(p) for p in shown)
    extra = len(parts) - len(shown)
    return f"{listed} (+{extra} more)" if extra > 0 else listed


def refusal(command: str, *, planning: bool = True) -> str:
    """What the model is told, and what to do instead.

    The parts that passed are named, because the next command is only as good as what
    this one said: a model told one word of a five-part failure retries by deletion.

    ``planning`` picks the reason, because there are two and this module cannot see
    which. `ToolContext.read_only` is set both by plan mode and by a read-only subagent,
    so the message asserted "plan mode is active" to subagents whose parent was not
    planning at all -- 146 refusals told a reader to wait for a plan that did not exist.
    The caller knows: a plan handler is wired in plan mode and is None for a subagent.
    """
    verdict = explain(command)
    if planning:
        lead = "plan mode is active, so the shell is limited to commands that only read."
        tail = "Anything that writes waits until the plan is approved."
    else:
        lead = "this is a read-only errand, so the shell is limited to commands that only read."
        tail = (
            "Report what you found instead; the parent makes the changes. Reading is "
            "fine: `sed -n`, `grep`, `wc`, `find … | xargs wc -l` all pass."
        )

    if verdict.blocker is not None:
        lines = command.strip().splitlines()
        shown = lines[0][:80] if lines else ""
        return f"{lead} {shown!r} was refused: {verdict.blocker}. {tail}"

    if not verdict.refused:
        # Reached only when a caller refuses something this module would have allowed.
        # It still has to read as a refusal: `refusal("   ")` is a pinned case, and a
        # message that explains nothing is how the first classifier taught the model to
        # guess twenty-five times.
        lines = command.strip().splitlines()
        shown = lines[0][:80] if lines else ""
        return f"{lead} {shown!r} was refused: it was not recognised as read-only. {tail}"

    total = len(verdict.refused) + len(verdict.allowed)
    if total == 1:
        only = verdict.refused[0]
        return f"{lead} {only.raw[:80]!r} was refused: {only.reason}. {tail}"

    detail = "; ".join(f"{r.raw[:_SHOWN]!r} ({r.reason})" for r in verdict.refused[:_MAX_LISTED])
    message = f"{lead} Refused {len(verdict.refused)} of {total} parts: {detail}."
    if verdict.allowed:
        message += (
            f" These parts were fine and will run if you send them without the rest: "
            f"{_quote(verdict.allowed)}."
        )
    return f"{message} {tail}"
