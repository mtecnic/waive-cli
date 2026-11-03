"""Choosing which model runs which role, one question at a time.

`waive scan --auto` used to rank what it found, print the tree it had decided on, and ask
one yes/no question. The ranking is sound -- it puts `main` on the largest window and
`subagent` on a box `main` is not using, because the measured throughput knee belongs to
one server -- but accept-all-or-edit-YAML is the wrong shape for the moment it happens.
Setting a machine up is exactly when someone knows things the ranking cannot: which box is
about to be rebooted, which model they actually trust to orchestrate, which endpoint
belongs to a colleague.

So the ranking stays and becomes the *default* at every prompt. Accepting all of it is a
row of enter presses; disagreeing costs one number.

Two decisions here are worth knowing about before changing anything.

**Numbers are assigned once and never move.** Re-sorting the list changes the order it is
printed in and nothing else. A picker that renumbers under a sort is how somebody assigns
the wrong model to `main` and does not find out until a long run behaves oddly.

**`ask` is injected.** The wizard never touches stdin itself, so tests drive it with a
list of scripted answers and assert on the tree it produces -- no tty, no monkeypatched
`input`, and the prompting logic is exercised rather than mocked out.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ramp.provider.assign import (
    MIN_USABLE_CONTEXT,
    ROLE_DETAIL,
    ROLES,
    Candidate,
    RoleChain,
    candidates,
    suggest,
)
from ramp.provider.cache import DiscoveryResult

#: Answer that ends a role's fallback chain here rather than filling it.
DONE = "d"

#: Every rendered line of the model table fits this many columns. 80 because that is the narrowest terminal
#: anyone still uses, and the cost of overflowing it is not a cosmetic one: the row wraps,
#: the number lands on a different line from the context window, and the table reads as
#: unnumbered and out of order. A test holds the budget.
TABLE_WIDTH = 80

#: How the list may be ordered. Alphabetical by model first, because that is the one
#: ordering a person can predict before seeing the screen.
SORTS: dict[str, str] = {
    "n": "name",
    "c": "context",
    "s": "speed",
    "e": "endpoint",
}

#: `ask(prompt, default) -> str`. Returning the default for an empty answer is the
#: caller's job, so a test can distinguish "pressed enter" from "typed the default".
Ask = Callable[[str, str], str]


@dataclass(slots=True)
class Choice:
    """One model, with the number it will keep for the whole wizard."""

    number: int
    candidate: Candidate

    @property
    def ref(self) -> str:
        return self.candidate.ref

    @property
    def name(self) -> str:
        """What to show. `model_id` is `/app/models/<short>` on vLLM, so `label` first."""
        return self.candidate.label or self.candidate.model_id


@dataclass(slots=True)
class Wizard:
    """Turns a scan into a role tree by asking."""

    choices: list[Choice]
    ask: Ask
    say: Callable[[str], None] = print
    sort: str = "name"
    #: Ranked suggestion per role, used as the default at every prompt.
    _suggested: dict[str, RoleChain] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        results: Sequence[DiscoveryResult],
        configured: dict[str, str],
        ask: Ask,
        say: Callable[[str], None] = print,
    ) -> Wizard | None:
        """Number the models and precompute the ranking. None when nothing is usable."""
        found = candidates(results, configured)
        if not found:
            return None
        # Numbered in the default order so a first read of the screen is 1, 2, 3 down the
        # page; the numbers then survive every later re-sort.
        ordered = sorted(found, key=_key("name"))
        wizard = cls(
            choices=[Choice(i, c) for i, c in enumerate(ordered, start=1)],
            ask=ask,
            say=say,
        )
        wizard._suggested = suggest(results, configured)
        return wizard

    # --- display -------------------------------------------------------------------

    def rows(self) -> list[Choice]:
        """The choices in the current display order. Numbers are unaffected."""
        return sorted(self.choices, key=lambda c: _key(self.sort)(c.candidate))

    def render(self) -> list[str]:
        """The list, as lines that fit `TABLE_WIDTH` columns and contain no Rich markup.

        Both constraints are the same bug, seen twice. A row wider than the terminal wraps,
        and a wrapped row puts the number on one line and the context window on the next,
        so the table reads as unnumbered and out of order -- which is precisely how it was
        first reported. And square brackets are Rich markup: `[n]ame` printed through
        `console.print` comes out as `ame`, silently, because `n` is not a known style.
        """
        # 30 is not arbitrary: `cyankiwi--Qwen3.8-27B-AWQ-INT4` is exactly 30 characters,
        # and every model actually served on this network fits inside it uncut.
        lines = [
            f"  {'#':>2}  {'model':30} {'name':6} {'endpoint':18} {'ctx':>9} {'t/s':>4}",
        ]
        flagged = False
        for choice in self.rows():
            c = choice.candidate
            where = c.address.removeprefix("http://").removeprefix("https://")
            speed = f"{c.tokens_per_sec:.0f}" if c.tokens_per_sec else "-"
            window = f"{c.context_window:,}" if c.context_window else "?"
            # The ranking refuses a window this small outright. The wizard still offers it
            # -- an operator may know something the floor does not -- but offering it
            # unmarked, in a column of peers, is how it gets picked by accident. The mark
            # is a one-character column rather than a trailing note so that flagging a row
            # cannot make it the one row wide enough to wrap.
            small = c.context_window < MIN_USABLE_CONTEXT
            flagged = flagged or small
            lines.append(
                f"  {choice.number:>2}{'!' if small else ' '} {_fit(choice.name, 30):30} "
                f"{_fit(c.provider, 6):6} {_fit(where, 18):18} {window:>9} {speed:>4}"
            )
        keys = "  ".join(f"{k}={name}" for k, name in SORTS.items())
        lines.append(f"\n  sort: {keys}    currently: {self.sort}")
        if flagged:
            lines.append(f"  ! context below the {MIN_USABLE_CONTEXT:,} floor -- offered, not advised")
        return lines

    def _show(self) -> None:
        for line in self.render():
            self.say(line)

    # --- asking --------------------------------------------------------------------

    def _resolve(self, answer: str, allowed: list[Choice]) -> Choice | None:
        """A number from ``allowed``, or None if the answer was not one."""
        try:
            wanted = int(answer)
        except ValueError:
            return None
        return next((c for c in allowed if c.number == wanted), None)

    def _pick(self, prompt: str, allowed: list[Choice], default: Choice) -> Choice | str:
        """One prompt. Returns a choice, or DONE, re-asking until the answer is one.

        A wrong answer is re-asked rather than silently taking the default: someone who
        typed 7 meant something by it, and quietly assigning them 3 is worse than saying
        7 is not on the list.
        """
        while True:
            # The number alone is not enough. Rich renders the default as a bare `(3)`,
            # and a bare 3 means nothing unless the reader tracks it back up the table --
            # which is a lookup, several rows away, on the one prompt where being wrong is
            # expensive. Naming the model beside its number makes enter a decision rather
            # than a guess.
            shown = f"{prompt}  ({default.number} = {default.name} @ {default.candidate.provider})"
            answer = self.ask(shown, str(default.number)).strip().lower()
            if not answer:
                return default
            if answer in SORTS:
                self.sort = SORTS[answer]
                self._show()
                continue
            if answer == DONE:
                return DONE
            picked = self._resolve(answer, allowed)
            if picked is not None:
                return picked
            numbers = ", ".join(str(c.number) for c in allowed)
            self.say(
                f"  !! pick one of: {numbers}"
                f"   (or {DONE} to stop, {'/'.join(SORTS)} to sort)"
            )

    def _chain_for(self, role: str) -> RoleChain:
        """Primary then fallbacks, each with the ranked next choice as its default."""
        ranked = [
            choice
            for ref in self._suggested.get(role, RoleChain(role)).refs
            for choice in self.choices
            if choice.ref == ref
        ]
        # Anything the ranking left out is still selectable; it just sorts last.
        ranked += [c for c in self.choices if c not in ranked]

        self.say(f"\n  {role} — {ROLE_DETAIL.get(role, '')}")
        reason = self._suggested.get(role, RoleChain(role)).reason
        if reason:
            self.say(f"  {'':{len(role)}}   why the suggestion: {reason}")

        primary = self._pick("    primary", self.choices, ranked[0])
        assert not isinstance(primary, str), "DONE is not offered for a primary"
        picked = [primary]

        remaining = [c for c in ranked if c is not primary]
        position = 1
        while remaining:
            answer = self._pick(f"    fallback {position}", remaining, remaining[0])
            if answer == DONE:
                break
            assert isinstance(answer, Choice)
            picked.append(answer)
            remaining = [c for c in remaining if c is not answer]
            position += 1

        return RoleChain(role=role, refs=[c.ref for c in picked], reason=reason)

    def run(self) -> dict[str, list[str]]:
        """Ask for every role. Returns the tree, ready for `write.set_block`."""
        self._show()
        return {role: self._chain_for(role).refs for role in ROLES}


def _fit(text: str, width: int) -> str:
    """Shorten from the middle, keeping both ends.

    Truncating the tail is the obvious thing and the wrong one here. Real vLLM ids read
    `vendor--Model-Quantisation`, so the tail is the half that distinguishes them: cutting
    `cyankiwi--Qwen3.8-27B-AWQ-INT4` to fit gives `cyankiwi--Qwen3.8-27B-AWQ` and loses the
    `INT4` -- and two quantisations of one 27B model differ in nothing else. Keeping both
    ends costs one ellipsis and keeps the row identifiable.
    """
    if len(text) <= width:
        return text
    keep = width - 1
    head = keep // 2
    return text[:head] + "\u2026" + text[len(text) - (keep - head) :]


def _name(c: Candidate) -> str:
    return (c.label or c.model_id).lower()


def _key(sort: str) -> Callable[[Candidate], tuple]:
    """Sort keys. Every one ends in the model name so ties are still predictable.

    Unbenchmarked models sort last under `speed` rather than first: `tokens_per_sec` is
    None when `--bench` was skipped or the completion failed, and `-0` would put every
    unmeasured model at the top of a list sorted by measured throughput.
    """
    if sort == "context":
        return lambda c: (-c.context_window, _name(c))
    if sort == "speed":
        return lambda c: (-(c.tokens_per_sec or 0.0), _name(c))
    if sort == "endpoint":
        return lambda c: (c.provider.lower(), _name(c))
    return lambda c: (_name(c), c.provider.lower())
