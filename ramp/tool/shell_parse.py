"""One quote-aware parse of a shell command, for every judge that needs one.

The read-only classifier (`readonly_shell.py`) used to own the scanner and refuse as it
went: the first substitution or write redirect ended the parse. The risk classifier
(`shell_risk.py`) needs to see *all* of a command -- every segment, every redirect,
the bodies of substitutions and heredocs -- and two scanners would be exactly the shape
`scripts/duplication.py` exists to catch, and could disagree about what is inside a
string. So this module records structure and never refuses; the judges decide.

Everything the old scanner got right is kept: operators count only outside quotes;
an fd digit belongs to the redirect only when it stands alone before it (`ls 2>err`
yes, `x2>err` no); ``2>&1`` is duplication, not a write. The events list preserves
scan order, so a judge that wants "the first thing wrong" gets the same answer the
old scanner gave.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from functools import lru_cache

_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)

#: What the scanner saw, in order. `kind` is one of: subst_dollar, subst_backtick,
#: procsub_in, procsub_out, heredoc, herestring, redirect_write, redirect_read,
#: background, error. `detail` is the substitution body, the redirect target, the
#: heredoc delimiter, or the error text.
@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Redirect:
    op: str  # ">", ">>", ">|", "&>", "&>>", "<", "<<", "<<<", ">&"
    target: str
    fd: str = ""

    @property
    def writes(self) -> bool:
        return self.op not in ("<", "<<", "<<<")


@dataclass(frozen=True, slots=True)
class Segment:
    """One simple command: what is between pipes, `;`, `&&`, `||` and newlines."""

    raw: str
    #: shlex-split words with leading assignments removed; None when shlex refuses.
    words: tuple[str, ...] | None
    assignments: tuple[tuple[str, str], ...]
    redirects: tuple[Redirect, ...]
    heredoc_body: str | None
    piped_from_previous: bool

    @property
    def program(self) -> str | None:
        """The basename of the program word, or None for an empty segment."""
        if not self.words:
            return None
        return self.words[0].rsplit("/", 1)[-1]


@dataclass(frozen=True, slots=True)
class ShellParse:
    segments: tuple[Segment, ...]
    events: tuple[Event, ...]
    background: bool
    error: str | None

    @property
    def substitutions(self) -> tuple[str, ...]:
        return tuple(e.detail for e in self.events if e.kind in ("subst_dollar", "subst_backtick"))

    @property
    def process_substitutions(self) -> tuple[str, ...]:
        return tuple(e.detail for e in self.events if e.kind in ("procsub_in", "procsub_out"))


#: A word standing in for an extracted substitution. It carries `$` on purpose: a
#: program word that is a substitution is, to every judge, a program it cannot see.
SUBST_PLACEHOLDER = "$RAMP_SUBSTITUTION"


@lru_cache(maxsize=512)
def parse(command: str) -> ShellParse:
    """Parse ``command``. Never raises; an unparseable command has ``error`` set."""
    return _Scanner(command).run()


class _Scanner:
    def __init__(self, command: str) -> None:
        self.command = command
        self.n = len(command)
        self.i = 0
        self.events: list[Event] = []
        self.segments: list[Segment] = []
        self.current: list[str] = []
        self.redirects: list[Redirect] = []
        self.pending_heredoc: str | None = None
        self.heredoc_body: str | None = None
        self.piped = False
        self.background = False
        self.error: str | None = None

    # -- driver ----------------------------------------------------------------------

    def run(self) -> ShellParse:
        in_single = in_double = False
        c = self.command
        while self.i < self.n:
            ch = c[self.i]
            two = c[self.i : self.i + 2]

            if in_single:
                self.current.append(ch)
                if ch == "'":
                    in_single = False
                self.i += 1
                continue

            if in_double:
                if ch == "\\" and self.i + 1 < self.n:
                    self.current.append(c[self.i : self.i + 2])
                    self.i += 2
                    continue
                if two == "$(":
                    self._substitution("subst_dollar")
                    continue
                if ch == "`":
                    self._backtick()
                    continue
                self.current.append(ch)
                if ch == '"':
                    in_double = False
                self.i += 1
                continue

            # -- outside quotes --
            if ch == "\\" and self.i + 1 < self.n:
                self.current.append(c[self.i : self.i + 2])
                self.i += 2
                continue
            if ch == "'":
                in_single = True
                self.current.append(ch)
                self.i += 1
                continue
            if ch == '"':
                in_double = True
                self.current.append(ch)
                self.i += 1
                continue
            if two == "$(":
                self._substitution("subst_dollar")
                continue
            if ch == "`":
                self._backtick()
                continue
            if two in ("<(", ">("):
                self._process_substitution("procsub_in" if ch == "<" else "procsub_out")
                continue

            if two in ("&&", "||"):
                self._flush()
                self.i += 2
                continue
            if two == "|&":
                self._flush(pipe=True)
                self.i += 2
                continue
            if ch == "|":
                self._flush(pipe=True)
                self.i += 1
                continue
            if ch == ";":
                self._flush()
                self.i += 1
                continue
            if ch == "\n":
                self._newline()
                continue

            if ch in (">", "<", "&"):
                self._redirect_or_background()
                continue

            self.current.append(ch)
            self.i += 1

        if in_single or in_double:
            self.error = "unbalanced quotes"
            self.events.append(Event("error", self.error))
        if self.pending_heredoc is not None:
            # The command ended before the body did: bash would wait for more input.
            self.heredoc_body = ""
        self._flush()
        return ShellParse(
            segments=tuple(self.segments),
            events=tuple(self.events),
            background=self.background,
            error=self.error,
        )

    # -- pieces ----------------------------------------------------------------------

    def _flush(self, *, pipe: bool = False) -> None:
        raw = "".join(self.current).strip()
        # A subshell or group is judged by what is inside it.
        raw = raw.lstrip("({").rstrip(")}").strip()
        if raw or self.redirects or self.heredoc_body is not None:
            self.segments.append(self._segment(raw))
        self.current.clear()
        self.redirects = []
        self.heredoc_body = None
        # The operator that ended this segment says whether the NEXT one is piped.
        self.piped = pipe

    def _segment(self, raw: str) -> Segment:
        try:
            words: list[str] | None = shlex.split(raw) if raw else []
        except ValueError:
            words = None
        assignments: list[tuple[str, str]] = []
        if words is not None:
            while words and (m := _ASSIGNMENT.fullmatch(words[0])):
                assignments.append((m.group(1), m.group(2)))
                words = words[1:]
        return Segment(
            raw=raw,
            words=tuple(words) if words is not None else None,
            assignments=tuple(assignments),
            redirects=tuple(self.redirects),
            heredoc_body=self.heredoc_body,
            piped_from_previous=self.piped,
        )

    def _newline(self) -> None:
        self.i += 1
        if self.pending_heredoc is not None:
            delimiter, self.pending_heredoc = self.pending_heredoc, None
            lines: list[str] = []
            while self.i < self.n:
                end = self.command.find("\n", self.i)
                line = self.command[self.i : end if end != -1 else self.n]
                self.i = self.n if end == -1 else end + 1
                if line.strip() == delimiter:
                    break
                lines.append(line)
            self.heredoc_body = "\n".join(lines)
        self._flush()

    def _balanced(self, open_ch: str, close_ch: str) -> str:
        """The body of a parenthesised construct starting at `self.i` (just past the
        opener), advancing past the closer. Quote-aware, nesting-aware."""
        depth = 1
        start = self.i
        in_single = in_double = False
        c = self.command
        while self.i < self.n:
            ch = c[self.i]
            if in_single:
                in_single = ch != "'"
            elif in_double:
                if ch == "\\":
                    self.i += 1
                elif ch == '"':
                    in_double = False
            elif ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "\\":
                self.i += 1
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    body = c[start : self.i]
                    self.i += 1
                    return body
            self.i += 1
        self.error = self.error or "unterminated substitution"
        return c[start:]

    def _substitution(self, kind: str) -> None:
        self.i += 2  # past `$(`
        body = self._balanced("(", ")").strip()
        self.events.append(Event(kind, body))
        self.current.append(SUBST_PLACEHOLDER)

    def _backtick(self) -> None:
        self.i += 1
        end = self.command.find("`", self.i)
        body = self.command[self.i : end if end != -1 else self.n].strip()
        self.i = self.n if end == -1 else end + 1
        if end == -1:
            self.error = self.error or "unterminated substitution"
        self.events.append(Event("subst_backtick", body))
        self.current.append(SUBST_PLACEHOLDER)

    def _process_substitution(self, kind: str) -> None:
        self.i += 2
        body = self._balanced("(", ")").strip()
        self.events.append(Event(kind, body))
        self.current.append(SUBST_PLACEHOLDER)

    def _redirect_or_background(self) -> None:
        c = self.command
        ch = c[self.i]
        two = c[self.i : self.i + 2]
        three = c[self.i : self.i + 3]

        fd = ""
        if (
            self.i > 0
            and c[self.i - 1].isdigit()
            and (self.i < 2 or c[self.i - 2] in " \t")
            and self.current
            and self.current[-1].isdigit()
        ):
            fd = self.current.pop()

        if ch == "&":
            if two == "&>":
                op = "&>>" if three == "&>>" else "&>"
                self.i += len(op)
                target, self.i = _read_word(c, self.i)
                self._record(Redirect(op, target, fd))
                return
            # lone & backgrounds; && was handled by the caller
            self.background = True
            self.events.append(Event("background"))
            self.i += 1
            self._flush()
            return

        if ch == "<":
            if three == "<<<":
                self.i += 3
                target, self.i = _read_word(c, self.i)
                self.events.append(Event("herestring", target))
                self.redirects.append(Redirect("<<<", target, fd))
                return
            if two == "<<":
                self.i += 2
                if c[self.i : self.i + 1] == "-":
                    self.i += 1
                delimiter, self.i = _read_word(c, self.i)
                delimiter = delimiter.strip("'\"")
                self.pending_heredoc = delimiter
                self.events.append(Event("heredoc", delimiter))
                self.redirects.append(Redirect("<<", delimiter, fd))
                return
            if two == "<&":
                self.i += 2
                _dup, self.i = _read_word(c, self.i)
                return  # fd duplication reads nothing new
            self.i += 1
            target, self.i = _read_word(c, self.i)
            self.events.append(Event("redirect_read", target))
            self.redirects.append(Redirect("<", target, fd))
            return

        # ch == ">"
        if two == ">&":
            self.i += 2
            rest = c[self.i :].lstrip()
            if rest[:1].isdigit() or rest[:1] == "-":
                self.i = self.n - len(rest) + 1
                return  # `2>&1`, `>&2`: duplication writes nothing new
            target, self.i = _read_word(c, self.i)
            self._record(Redirect(">&", target, fd))
            return
        if two in (">>", ">|"):
            op = two
            self.i += 2
        else:
            op = ">"
            self.i += 1
        target, self.i = _read_word(c, self.i)
        self._record(Redirect(op, target, fd))

    def _record(self, redirect: Redirect) -> None:
        self.redirects.append(redirect)
        self.events.append(Event("redirect_write", redirect.target))


# git global options that consume the NEXT word as their argument. `git -C /repo diff`
# was refused because `/repo` was read as the subcommand.
GIT_OPTION_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


def git_subcommand(words: tuple[str, ...] | list[str]) -> str | None:
    """The subcommand of a git invocation, with global option values skipped.

    Shared by the read-only judge and the risk judge: two copies of "which word is
    the subcommand" would eventually disagree about `-C`.
    """
    rest = list(words[1:])
    i = 0
    while i < len(rest):
        word = rest[i]
        if not word.startswith("-"):
            return word
        # `-C /repo` and `--git-dir /x` consume the next word; `--git-dir=/x` and
        # `-C/repo` carry it attached and consume nothing extra.
        bare = word.split("=", 1)[0]
        if bare in GIT_OPTION_WITH_VALUE and "=" not in word and word == bare:
            i += 2
            continue
        if any(word.startswith(opt) and word != opt for opt in ("-C", "-c")):
            i += 1
            continue
        i += 1
    return None


def _read_word(command: str, i: int) -> tuple[str, int]:
    """The redirect target starting at ``i`` (skipping spaces), and the new index."""
    n = len(command)
    while i < n and command[i] in " \t":
        i += 1
    start = i
    while i < n and command[i] not in " \t|&;<>\n":
        i += 1
    return command[start:i], i


__all__ = [
    "GIT_OPTION_WITH_VALUE", "SUBST_PLACEHOLDER", "Event", "Redirect", "Segment", "ShellParse",
    "git_subcommand", "parse",
]
