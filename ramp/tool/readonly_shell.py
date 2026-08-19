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
will eventually disagree. `is_read_only` is that function here.

**It fails closed.** Anything not positively recognised is refused. A command is allowed
only if every segment of it -- split on the operators that chain commands -- starts with
a listed program and carries no redirection. That is deliberately strict: the cost of a
false refusal is one message, and the cost of a false allow is a write during a mode
whose entire promise is that nothing gets written.
"""

from __future__ import annotations

import re
import shlex

# Programs that only read. Deliberately short: a name earns its place by being something
# a plan genuinely needs, not by being harmless in the common case.
READ_ONLY_PROGRAMS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "wc", "file", "stat",
    "ls", "dir", "tree", "find", "realpath", "basename", "dirname", "pwd",
    "grep", "egrep", "fgrep", "rg", "ag", "ack",
    "diff", "cmp", "comm", "sort", "uniq", "cut", "column",
    "echo", "printf", "date", "env", "printenv", "which", "type", "whoami", "uname",
    "python3", "python", "node",  # only with a flag that cannot write; see below
    "git", "hg", "svn",           # subcommand-gated below
    "jq", "yq", "xmllint",
    "du", "df", "ps", "top", "uptime", "id", "hostname",
    "man", "help", "true", "false",
})

# `git` is mostly read-only and occasionally not. Only these subcommands pass.
READ_ONLY_GIT = frozenset({
    "log", "show", "status", "diff", "branch", "remote", "tag", "blame",
    "describe", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
    "shortlog", "reflog", "config", "worktree", "stash", "grep", "whatchanged",
    "count-objects", "verify-pack", "check-ignore", "check-attr", "var", "help",
})

# An interpreter can write anything, so only the forms that cannot.
SAFE_INTERPRETER_FLAGS = frozenset({"--version", "-V", "--help", "-h"})

# What splits one command from the next. Redirection is handled separately because it
# writes without any program on this list being involved.
_SEPARATORS = re.compile(r"\|\||&&|\||;|\n")
_REDIRECTS = (">", ">>", "<<", "&>", ">|")

# Substitution runs an arbitrary inner command, and unwrapping it correctly is more
# subtlety than this needs. Refuse.
_SUBSTITUTION = re.compile(r"\$\(|`|<\(")


def _segment_is_read_only(segment: str) -> bool:
    segment = segment.strip()
    if not segment:
        return True
    if _SUBSTITUTION.search(segment):
        return False
    if any(token in segment for token in _REDIRECTS):
        return False

    try:
        words = shlex.split(segment)
    except ValueError:
        return False  # unbalanced quotes: unparseable is not the same as safe
    if not words:
        return True

    # `VAR=x cmd` -- skip the assignments and judge the program.
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    if not words:
        return False  # a bare assignment changes the shell's state

    program = words[0].rsplit("/", 1)[-1]
    if program not in READ_ONLY_PROGRAMS:
        return False

    if program in ("git", "hg", "svn"):
        subcommands = [w for w in words[1:] if not w.startswith("-")]
        if not subcommands:
            return True  # bare `git` prints usage
        if program == "git" and subcommands[0] not in READ_ONLY_GIT:
            return False
        # `git config --global x y` writes; a lone key reads.
        if program == "git" and subcommands[0] == "config" and len(subcommands) > 2:
            return False
        # These read only in their listing forms: `git tag` lists, `git tag v1` creates.
        if (
            program == "git"
            and subcommands[0] in ("stash", "worktree", "tag", "branch", "remote")
            and len(subcommands) > 1
            and subcommands[1] not in ("list", "show")
        ):
            return False

    if program in ("python3", "python", "node"):
        return bool(words[1:]) and all(w in SAFE_INTERPRETER_FLAGS for w in words[1:])

    return True


def is_read_only(command: str) -> bool:
    """Whether ``command`` only reads. Fails closed on anything unrecognised."""
    return all(_segment_is_read_only(part) for part in _SEPARATORS.split(command))


def refusal(command: str) -> str:
    """What the model is told, and what to do instead."""
    return (
        f"plan mode is active, so the shell is limited to commands that only read. "
        f"{command.strip().splitlines()[0][:80]!r} is not one of them. "
        "Read-only git, grep, find, ls and friends are available; anything that writes "
        "waits until the plan is approved."
    )
