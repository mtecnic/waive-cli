"""The mode dial.

Permission mode and plan mode are two separate switches internally, but nobody thinks
of them that way. To a user there is one question -- *how much is ramp allowed to do
without asking me?* -- and it wants one control.

The modes below are that question's answer, ordered from least to most autonomous, so
shift+tab reads as "give it more rope". Wrapping from AUTO back to PLAN is deliberate:
the wrap should land on the safest mode, never leave you one keystroke past
fully-autonomous without noticing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ramp.tui.theme import styled


class Mode(StrEnum):
    PLAN = "plan"
    MANUAL = "manual"
    NORMAL = "normal"
    AUTO = "auto"


@dataclass(frozen=True, slots=True)
class ModeSpec:
    mode: Mode
    label: str
    summary: str
    permission: str  # the underlying permission preset
    plan: bool
    # A palette role, never a colour name. Only AUTO carries a real colour: it is the
    # one mode where not noticing has consequences. The rest share the single accent,
    # because a reversed block per mode was the heaviest possible treatment applied to
    # the least-changing information on screen.
    role: str

    @property
    def badge(self) -> str:
        return styled(self.role, self.label)


# Ordered least to most autonomous. The cycle follows this list.
SPECS: tuple[ModeSpec, ...] = (
    ModeSpec(
        Mode.PLAN,
        "PLAN",
        "investigate freely, change nothing — notes and memory stay writable",
        # Its own preset, not `safe`. Plan mode's guarantee comes from the registry
        # withholding mutating tools, so `safe`'s ask-for-everything added prompts on
        # top of a gate that had already decided -- web_fetch stopped a supposedly
        # unattended investigation to ask about a read. Under `plan`, nothing that
        # survives the gate needs a human: reads and network are auto, and the tools
        # that write notes gate themselves per call.
        permission="plan",
        plan=True,
        role="accent",
    ),
    ModeSpec(
        Mode.MANUAL,
        "MANUAL",
        "approve every change and every command",
        permission="safe",
        plan=False,
        role="accent",
    ),
    ModeSpec(
        Mode.NORMAL,
        "NORMAL",
        "edits apply automatically, shell commands ask",
        permission="dev",
        plan=False,
        role="accent",
    ),
    ModeSpec(
        Mode.AUTO,
        "AUTO",
        "never ask — except before deleting a whole project, repo, home or disk",
        permission="auto",
        plan=False,
        role="warning",
    ),
)

BY_MODE: dict[Mode, ModeSpec] = {spec.mode: spec for spec in SPECS}

# What a user might type at /mode, including the internal preset names.
ALIASES: dict[str, Mode] = {
    "plan": Mode.PLAN,
    "manual": Mode.MANUAL,
    "safe": Mode.MANUAL,
    "approve": Mode.MANUAL,
    "normal": Mode.NORMAL,
    "dev": Mode.NORMAL,
    "default": Mode.NORMAL,
    "auto": Mode.AUTO,
    "yolo": Mode.AUTO,
}


def resolve(name: str) -> Mode | None:
    return ALIASES.get(name.strip().lower())


def spec_for(mode: Mode) -> ModeSpec:
    return BY_MODE[mode]


def current(permission_mode: str, plan_mode: bool) -> Mode:
    """Read the dial back off the two underlying switches."""
    if plan_mode:
        return Mode.PLAN
    for spec in SPECS:
        if not spec.plan and spec.permission == permission_mode:
            return spec.mode
    return Mode.NORMAL


def cycle(mode: Mode, step: int = 1) -> Mode:
    """The next mode round the dial. Negative steps go back."""
    order = [spec.mode for spec in SPECS]
    return order[(order.index(mode) + step) % len(order)]


def describe_all() -> list[str]:
    """One line per mode, for /mode with no argument."""
    return [f"{spec.label:<7} {spec.summary}" for spec in SPECS]
