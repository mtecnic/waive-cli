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
"""

from __future__ import annotations

import re
import shlex

# Programs that only read. Deliberately short: a name earns its place by being something
# a plan genuinely needs, not by being harmless in the common case.
#
# Deliberately ABSENT, so their absence is a decision and not an oversight:
# `dpkg` writes with -i/-r (`dpkg-query` answers the read-only questions); `ldd`
# executes the target's ELF interpreter, which is arbitrary code on a hostile binary;
# `sed` writes with -i and `awk`/`tee` write through their own syntax where this
# classifier cannot see it -- the pin in tests/test_readonly_shell.py keeps all three
# out on purpose.
READ_ONLY_PROGRAMS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "wc", "file", "stat",
    "ls", "dir", "tree", "find", "realpath", "basename", "dirname", "pwd",
    "grep", "egrep", "fgrep", "rg", "ag", "ack",
    "diff", "cmp", "comm", "sort", "uniq", "cut", "column",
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
})

# `git` is mostly read-only and occasionally not. Only these subcommands pass.
READ_ONLY_GIT = frozenset({
    "log", "show", "status", "diff", "branch", "remote", "tag", "blame",
    "describe", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
    "shortlog", "reflog", "config", "worktree", "stash", "grep", "whatchanged",
    "count-objects", "verify-pack", "check-ignore", "check-attr", "var", "help",
})

# git global options that consume the NEXT word as their argument. `git -C /repo diff`
# was refused because `/repo` was read as the subcommand.
_GIT_OPTION_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})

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

# An interpreter can write anything, so only the forms that cannot.
# `-v` is node's actual version flag; only `-V` was listed, and the model asked
# `node -v` every time, as anyone would.
SAFE_INTERPRETER_FLAGS = frozenset({"--version", "-V", "-v", "--help", "-h"})

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def _scan_segments(command: str) -> tuple[list[str], str | None]:
    """Split ``command`` into pipeline segments, quote-aware, judging operators.

    Returns ``(segments, reason)`` -- reason is None when the operator layer is
    clean, else why it is not. The ONE place quote state is tracked: splitting,
    substitution detection and redirect parsing all happen in this single pass, so
    they can never disagree about what is inside a string.

    Redirect policy, per operator:
      - fd duplication (``2>&1``, ``1>&2``) writes nothing new -- allowed, stripped.
      - ``>`` / ``>>`` / ``&>`` allowed ONLY to ``/dev/null`` -- discarding output is
        reading with the lights off, not writing.
      - ``<`` reads -- allowed.
      - heredocs (``<<``) stay refused: rare, cheap to refuse, and their bodies can
        smuggle anything.
    """
    segments: list[str] = []
    current: list[str] = []
    in_single = in_double = False
    i, n = 0, len(command)

    def flush() -> None:
        segments.append("".join(current))
        current.clear()

    while i < n:
        ch = command[i]

        if in_single:
            current.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == "\\" and i + 1 < n:
                current.append(command[i : i + 2])
                i += 2
                continue
            # Substitution is live inside double quotes.
            if ch == "$" and command[i : i + 2] == "$(":
                return [], "command substitution ($(...)) is refused while planning"
            if ch == "`":
                return [], "command substitution (backticks) is refused while planning"
            current.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue

        # -- outside quotes --
        if ch == "\\" and i + 1 < n:
            current.append(command[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            current.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            current.append(ch)
            i += 1
            continue
        if ch == "$" and command[i : i + 2] == "$(":
            return [], "command substitution ($(...)) is refused while planning"
        if ch == "`":
            return [], "command substitution (backticks) is refused while planning"
        if ch == "<" and command[i : i + 2] == "<(":
            return [], "process substitution (<(...)) is refused while planning"

        # separators, longest first
        two = command[i : i + 2]
        if two in ("&&", "||"):
            flush()
            i += 2
            continue
        if ch in ("|", ";", "\n"):
            flush()
            i += 1
            continue

        # redirects: optional fd digit (only when it stands alone before the operator)
        if ch in (">", "<", "&"):
            fd = ""
            if (
                i > 0
                and command[i - 1].isdigit()
                and (i < 2 or command[i - 2] in " \t")
                and current
                and current[-1].isdigit()
            ):
                fd = current.pop()

            if two == ">&" or command[i : i + 2] == "&>":
                if command[i : i + 2] == "&>":
                    op, i = "&>", i + 2
                else:
                    op, i = ">&", i + 2
                # fd duplication: `2>&1`, `>&2` -- digits only
                rest = command[i:].lstrip()
                if op == ">&" and rest[:1].isdigit():
                    i = n - len(rest) + 1
                    continue  # duplication writes nothing new
                target, i = _read_word(command, i)
                if target == "/dev/null":
                    continue
                return [], f"redirects to {target or 'a file'!r}"
            if two == "<<":
                return [], "heredocs (<<) are refused while planning"
            if two == ">|" or ch == ">":
                i += 2 if two in (">>", ">|") else 1
                target, i = _read_word(command, i)
                if target == "/dev/null":
                    continue
                return [], f"redirects to {target or 'a file'!r}"
            if ch == "<":
                i += 1
                _target, i = _read_word(command, i)
                continue  # reading a file is reading
            if ch == "&":
                # lone & backgrounds; && was handled above
                return [], "backgrounding (&) is refused while planning"
            current.append(fd)  # unreachable in practice; keep the character

        else:
            current.append(ch)
            i += 1
            continue

    if in_single or in_double:
        return [], "unbalanced quotes"
    flush()
    return segments, None


def _read_word(command: str, i: int) -> tuple[str, int]:
    """The redirect target starting at ``i`` (skipping spaces), and the new index."""
    n = len(command)
    while i < n and command[i] in " \t":
        i += 1
    start = i
    while i < n and command[i] not in " \t|&;<>\n":
        i += 1
    return command[start:i], i


def _git_subcommand(words: list[str]) -> str | None:
    """The subcommand of a git invocation, with global option values skipped."""
    rest = words[1:]
    i = 0
    while i < len(rest):
        word = rest[i]
        if not word.startswith("-"):
            return word
        # `-C /repo` and `--git-dir /x` consume the next word; `--git-dir=/x` and
        # `-C/repo` carry it attached and consume nothing extra.
        bare = word.split("=", 1)[0]
        if bare in _GIT_OPTION_WITH_VALUE and "=" not in word and word == bare:
            i += 2
            continue
        if any(word.startswith(opt) and word != opt for opt in ("-C", "-c")):
            i += 1
            continue
        i += 1
    return None


def _check_segment(segment: str) -> str | None:
    """Why this pipeline segment is not read-only, or None if it is."""
    segment = segment.strip()
    if not segment:
        return None

    try:
        words = shlex.split(segment)
    except ValueError:
        return f"could not parse {segment[:60]!r}"
    if not words:
        return None

    # `VAR=x cmd` -- skip the assignments and judge the program.
    while words and _ASSIGNMENT.fullmatch(words[0]):
        words = words[1:]
    if not words:
        return "a bare assignment changes the shell's state"

    program = words[0].rsplit("/", 1)[-1]
    if program not in READ_ONLY_PROGRAMS:
        return f"'{program}' is not on the read-only list"

    if program == "git":
        sub = _git_subcommand(words)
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

    if program == "gh":
        # Subcommand-gated like git. Flags are skipped the simple way; a flag value
        # mistaken for a positional fails closed, never open.
        actions = [w for w in words[1:] if not w.startswith("-")]
        if not actions:
            return None  # bare `gh` prints usage
        group = actions[0]
        if group in ("status", "search"):
            return None
        verb = actions[1] if len(actions) > 1 else None
        if group == "auth":
            if verb == "status":
                return None
            return f"'gh auth {verb or ''}' changes credentials"
        if group in READ_ONLY_GH_GROUPS:
            if verb in ("list", "view", "diff", "checks", "status"):
                return None
            return f"'gh {group} {verb or ''}' is not a read"
        return f"'gh {group}' is not on the read-only list"

    if program in ("python3", "python", "node"):
        if words[1:] and all(w in SAFE_INTERPRETER_FLAGS for w in words[1:]):
            return None
        return f"'{program}' can write anything; only version/help flags are allowed"

    return None


def check_read_only(command: str) -> str | None:
    """Why ``command`` is not read-only, or None when it provably is.

    Fails closed on anything unrecognised -- but the reason it returns is the real
    one, because a refusal that misdescribes the rule teaches the model to try
    twenty-five variations instead of one correction (observed live).
    """
    segments, reason = _scan_segments(command)
    if reason is not None:
        return reason
    for segment in segments:
        if (why := _check_segment(segment)) is not None:
            return why
    return None


def is_read_only(command: str) -> bool:
    """Whether ``command`` only reads. Fails closed on anything unrecognised."""
    return check_read_only(command) is None


def refusal(command: str) -> str:
    """What the model is told, and what to do instead."""
    lines = command.strip().splitlines()
    shown = lines[0][:80] if lines else ""
    reason = check_read_only(command) or "it was not recognised as read-only"
    return (
        f"plan mode is active, so the shell is limited to commands that only read. "
        f"{shown!r} was refused: {reason}. "
        "Anything that writes waits until the plan is approved."
    )
