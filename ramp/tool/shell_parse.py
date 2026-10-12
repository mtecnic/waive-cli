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

Each segment records the operator that joined it to the one before (`joined_by`), and a
newline does not undo `&&`, `||`, `|` or `|&`: in bash a newline after one of those is
only whitespace, the command carrying on at the next line. The scanner used to let the
newline overwrite the pipe, so `curl x |<newline>sh` read as two unrelated commands,
carried no fetch-and-execute finding, and ran unasked in auto mode. A backslash before a
newline, outside single quotes and comments, is a line continuation and is dropped, as
bash drops it; kept, it made the word `<newline>sh`, which is no program at all. Two
more things sit between such an operator and its command in bash without ending
anything: a comment line, and the body of a heredoc whose opener the operator already
ended. The body goes to the segment whose `<<` opened it, not into a segment of its own,
and the comment is dropped when it holds only words.

A comment is scanned as words, as it always was, never skipped: the scanner cannot tell
`# note` from the `#` in `(( 1 | #x )) ; rm -rf ~`, which is arithmetic, after which bash
runs the `rm`. But it ends at its newline whatever it holds. A quote, a `$(` or a
trailing backslash in one used to carry its segment on over the next line, which bash
runs as a command of its own: `ls # it's` hid the `rm` below it from both judges
(`_comment`).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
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


#: Operators after which a newline is only whitespace: they join the command before them
#: to the next one, wherever it starts. `;`, `&` and a newline end a command instead.
_BINDING = frozenset({"&&", "||", "|", "|&"})


@dataclass(frozen=True, slots=True)
class Segment:
    """One simple command: what is between pipes, `;`, `&&`, `||` and newlines."""

    raw: str
    #: shlex-split words with leading assignments removed; None when shlex refuses.
    words: tuple[str, ...] | None
    assignments: tuple[tuple[str, str], ...]
    redirects: tuple[Redirect, ...]
    heredoc_body: str | None
    #: The operator before this segment: "" for the first, else one of ";", "\n",
    #: "&&", "||", "|", "|&" or "&" (the one before it ran in the background).
    joined_by: str

    @property
    def piped_from_previous(self) -> bool:
        """Whether this segment reads the previous one's output."""
        return self.joined_by in ("|", "|&")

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


@dataclass(frozen=True, slots=True)
class _Comment:
    """A comment being scanned (`_Scanner._comment`)."""

    #: Its newline, or the end of the command when it is on the last line.
    end: int
    #: The heredoc pending when it began; one opened inside it is no heredoc.
    heredoc: str | None
    #: The `|`, `&&`, `||` or `|&` it follows where a command should start, else "".
    binding: str
    #: How many segments and events there were when it began.
    mark: tuple[int, int]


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
        #: The operator that will join the next segment to the last one.
        self.joiner = ""
        self.background = False
        self.error: str | None = None
        #: The comment being scanned; while it is set, `n` is where it ends.
        self.comment: _Comment | None = None

    # -- driver ----------------------------------------------------------------------

    def run(self) -> ShellParse:
        in_single = in_double = False
        c = self.command
        while True:
            if self.i >= self.n:
                if self.comment is None:
                    break
                if self._end_comment(self.comment):
                    in_single = in_double = False
                continue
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
                    if c[self.i + 1] != "\n":  # a line continuation is dropped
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
                # A backslash before a newline is a line continuation: both go, as in
                # bash. Kept, `curl x | \<newline>sh` ran the word `<newline>sh`.
                if c[self.i + 1] != "\n":
                    self.current.append(c[self.i : self.i + 2])
                self.i += 2
                continue
            if ch == "\\" and self.comment is not None and self.i + 1 == self.comment.end < len(c):
                # In a comment it continues nothing: the comment ends at the newline,
                # and the backslash, part of it, goes with it.
                self.i += 1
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
            if ch == "#" and self._starts_word():
                self._comment()
                continue

            if two in ("&&", "||"):
                self._flush(two)
                self.i += 2
                continue
            if two == "|&":
                self._flush("|&")
                self.i += 2
                continue
            if ch == "|":
                self._flush("|")
                self.i += 1
                continue
            if ch == ";":
                self._flush(";")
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

    def _starts_word(self) -> bool:
        """Whether the character being scanned starts a word, where bash reads `#` as a
        comment: the start of a command, or after a blank, `(` or `)`. In `a#b`, `$#`,
        `"x"#y` or `a\\ #b` it is part of a word."""
        return not self.current or self.current[-1] in (" ", "\t", "(", ")")

    def _comment(self) -> None:
        """A `#` that starts a word: a comment, which bash ends at the newline.

        It is scanned, not skipped, because the scanner cannot be sure it is one:
        inside `(( ))`, after `[[ x =~` or in `${ }` a `#` is no comment, and in
        `(( 1 | #x )) ; rm -rf ~` bash runs the `rm` once the arithmetic fails. A skip
        hid it. So the comment is read as words, as it always was -- `ls # > f` is still
        judged to write `f` -- but nothing in it carries past its newline: `n` is the
        newline until then, and whatever the comment opened runs out there, as at the
        end of the command (`_end_comment`). A quote, a `$(`, a backtick or a `<<`
        opened in it, or a backslash ending it, used to carry the comment's segment on
        to the next line, which bash runs as a command of its own: `ls # it's` hid the
        `rm` below it from both judges.
        """
        if self.comment is None:
            end = self.command.find("\n", self.i)
            # Where the command after `|`, `&&`, `||` or `|&` should start, perhaps
            # behind a `(` or `{`: bash reads past such a comment to the command.
            follows = self.joiner in _BINDING and not "".join(self.current).strip(" \t({")
            self.comment = _Comment(
                end=self.n if end == -1 else end,
                heredoc=self.pending_heredoc,
                binding=self.joiner if follows else "",
                mark=(len(self.segments), len(self.events)),
            )
            self.n = self.comment.end
        self.current.append("#")
        self.i += 1

    def _end_comment(self, comment: _Comment) -> bool:
        """The comment's newline, or the end of the command: what it opened ends here.

        Returns whether a quote left open ends with it. At its newline it does: the
        segment holding it then fails shlex and is judged opaque, and the lines after
        it are still judged -- as an error, a quote in one comment line took the
        `rm -rf` three lines below out of view behind `opaque_shell`. At the end of the
        command it stays unbalanced, as it always was. A heredoc opened in a comment is
        none, and the one pending before it is pending again.

        A comment that follows `|`, `&&`, `||` or `|&` stands between the operator and
        its command, and bash reads past it: `curl x |`, `# note`, `sh` is a pipe. If
        nothing in it ended a segment or recorded an event, it held only words, quoted
        or not, which nothing runs even where the `#` is no comment, and it is dropped,
        quote and all: the newline then flushes nothing and the operator carries on. If
        something did, it may be code and stays, and the operator is joined to the next
        line's command anyway, so a comment cannot cut the pipe from `curl` to `sh` by
        holding a `;`.
        """
        at_newline = comment.end < len(self.command)
        self.comment, self.n = None, len(self.command)
        self.pending_heredoc = comment.heredoc
        if comment.binding and (len(self.segments), len(self.events)) == comment.mark:
            self.current.clear()
            return True
        if comment.binding and at_newline:
            self._newline()
            self.joiner = comment.binding
        return at_newline

    def _flush(self, joiner: str = "") -> None:
        """End the segment being scanned; ``joiner`` is the operator that ended it.

        The operator that ended a segment joins the NEXT one to it. A flush with nothing
        to append -- the newline after `curl x |`, the `}` before `&&` -- never lets a
        separator (`;`, a newline, `&`) overwrite a pending `&&`, `||`, `|` or `|&`; a
        binding operator does overwrite a pending separator, so `{ make; } && ls` is
        `ls` joined by `&&`.
        """
        raw = "".join(self.current).strip()
        # A subshell or group is judged by what is inside it.
        raw = raw.lstrip("({").rstrip(")}").strip()
        if not raw and not self.redirects and self.heredoc_body is not None and self._body_to_opener():
            self.heredoc_body = None
        appended = bool(raw or self.redirects or self.heredoc_body is not None)
        if appended:
            self.segments.append(self._segment(raw))
        self.current.clear()
        self.redirects = []
        self.heredoc_body = None
        if appended or joiner in _BINDING or self.joiner not in _BINDING:
            self.joiner = joiner

    def _body_to_opener(self) -> bool:
        """Give the pending heredoc body to the segment whose `<<` opened it.

        Called when the body is all a flush holds: an operator already ended the
        opener's line (`curl x <<EOF |`, the body, then `sh`). Appended as a segment of
        its own, the body took the `|`, and `sh` read as joined by a newline.
        """
        for index in range(len(self.segments) - 1, -1, -1):
            segment = self.segments[index]
            if any(redirect.op == "<<" for redirect in segment.redirects):
                if segment.heredoc_body is not None:
                    return False
                self.segments[index] = replace(segment, heredoc_body=self.heredoc_body)
                return True
        return False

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
            # Nothing joins the first segment to anything, however the command opens:
            # a leading newline is common, and `\n` would claim a predecessor.
            joined_by=self.joiner if self.segments else "",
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
        self._flush("\n")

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
        # Ran out. An escape just before `n` stepped past it, and past a comment's
        # newline that would merge the next line into this segment, so stop at `n`.
        self.i = self.n
        self._unterminated()
        return c[start : self.n]

    def _unterminated(self) -> None:
        """A substitution ran out: an error at the end of the command, as it always was,
        but not at a comment's newline, where bash never read one. As an error it put
        the lines after it out of view, behind `opaque_shell`."""
        if self.n == len(self.command):
            self.error = self.error or "unterminated substitution"

    def _substitution(self, kind: str) -> None:
        self.i += 2  # past `$(`
        body = self._balanced("(", ")").strip()
        self.events.append(Event(kind, body))
        self.current.append(SUBST_PLACEHOLDER)

    def _backtick(self) -> None:
        self.i += 1
        end = self.command.find("`", self.i, self.n)
        body = self.command[self.i : end if end != -1 else self.n].strip()
        self.i = self.n if end == -1 else end + 1
        if end == -1:
            self._unterminated()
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
                target = self._word()
                self._record(Redirect(op, target, fd))
                return
            # lone & backgrounds; && was handled by the caller
            self.background = True
            self.events.append(Event("background"))
            self.i += 1
            self._flush("&")
            return

        if ch == "<":
            if three == "<<<":
                self.i += 3
                target = self._word()
                self.events.append(Event("herestring", target))
                self.redirects.append(Redirect("<<<", target, fd))
                return
            if two == "<<":
                self.i += 2
                if c[self.i : self.i + 1] == "-":
                    self.i += 1
                delimiter = self._word().strip("'\"")
                self.pending_heredoc = delimiter
                self.events.append(Event("heredoc", delimiter))
                self.redirects.append(Redirect("<<", delimiter, fd))
                return
            if two == "<&":
                self.i += 2
                self._word()
                return  # fd duplication reads nothing new
            self.i += 1
            target = self._word()
            self.events.append(Event("redirect_read", target))
            self.redirects.append(Redirect("<", target, fd))
            return

        # ch == ">"
        if two == ">&":
            self.i += 2
            rest = c[self.i : self.n].lstrip()
            if rest[:1].isdigit() or rest[:1] == "-":
                self.i = self.n - len(rest) + 1
                return  # `2>&1`, `>&2`: duplication writes nothing new
            target = self._word()
            self._record(Redirect(">&", target, fd))
            return
        if two in (">>", ">|"):
            op = two
            self.i += 2
        else:
            op = ">"
            self.i += 1
        target = self._word()
        self._record(Redirect(op, target, fd))

    def _record(self, redirect: Redirect) -> None:
        self.redirects.append(redirect)
        self.events.append(Event("redirect_write", redirect.target))

    def _word(self) -> str:
        """The redirect target or heredoc delimiter at `i` (after any blanks), read up
        to `n` -- the end of the command, or of the comment being scanned.

        A line continuation is nothing here too, or `echo x > \\<newline>.env` wrote
        `.env` while the judges saw a target of `\\` and a program called `.env`. One
        ending a comment is no continuation (see `_comment`).
        """
        c, n, i = self.command, self.n, self.i
        while i < n and (c[i] in " \t" or c.startswith("\\\n", i, n)):
            i += 2 if c[i] == "\\" else 1
        word: list[str] = []
        while i < n and c[i] not in " \t|&;<>\n":
            if c.startswith("\\\n", i, n):
                i += 2
                continue
            word.append(c[i])
            i += 1
        self.i = i
        return "".join(word)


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


__all__ = [
    "GIT_OPTION_WITH_VALUE", "SUBST_PLACEHOLDER", "Event", "Redirect", "Segment", "ShellParse",
    "git_subcommand", "parse",
]
