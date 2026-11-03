"""Telling someone how to install the thing that is missing, for *their* install.

A missing optional dependency produced `ModuleNotFoundError: No module named
'playwright'`, which is true and useless. The useful version names the command that
fixes it — and which command that is depends on how ramp was installed.

That distinction is not academic; it cost a real debugging session. `waive` on this
machine is a `uv tool install --editable` pointing at the source tree, so **code changes
take effect immediately and dependency changes do not**. Adding playwright to
`pyproject.toml` and running `uv sync` populated the development venv, while the tool
environment kept the dependency set it was installed with. The agent installed
playwright into two other interpreters before working out that Waive runs under a third:
"Both Pythons have playwright now, yet the tool still fails — it must use its own
interpreter."

So the remedy is computed from the running environment rather than assumed.

The same question comes up for programs that are not Python packages at all -- ripgrep,
git, and whatever a shell command reached for and did not find. There the answer is a
package manager, so this module also works out which one is on the box.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path


def _tool_root() -> Path | None:
    """The uv tool environment ramp is running from, if it is running from one.

    Keyed on ``sys.prefix``, the environment root, not on the interpreter. Resolving
    ``sys.executable`` follows a symlink out to the real interpreter -- here it lands on
    `.../uv/python/cpython-3.11.15-.../bin/python3.11` -- which throws away the very
    path being looked for.
    """
    prefix = Path(sys.prefix)
    parts = prefix.parts
    if "uv" not in parts or "tools" not in parts:
        return None
    index = parts.index("tools")
    if index + 1 >= len(parts):
        return None
    return Path(*parts[: index + 2])


def source_root() -> Path:
    """The ramp source tree, for an editable install."""
    return Path(__file__).resolve().parent.parent.parent


def remedy(package: str) -> str:
    """The command that would make ``package`` importable by *this* interpreter."""
    tool = _tool_root()
    if tool is not None:
        # Editable or not, the dependency set lives with the tool environment, so the
        # fix is a reinstall rather than a pip install into the wrong place.
        return f"uv tool install --force --editable {source_root()}"

    if sys.prefix != sys.base_prefix:  # inside a virtualenv
        return f"uv pip install {package}"

    return f"pip install --user {package}"


def missing(package: str, purpose: str, extra: str = "") -> str:
    """A sentence that says what is missing, what it was for, and how to get it.

    ``extra`` carries a second step where one exists -- playwright needs its browser
    downloaded after the package is installed, and saying so up front saves a second
    round trip.
    """
    lines = [f"{purpose} needs the {package} package, which is not installed here."]
    lines.append(f"  {remedy(package)}")
    if extra:
        lines.append(f"  {extra}")
    if _tool_root() is not None:
        lines.append(
            "  (Waive is running from a uv tool install, so its dependencies are fixed "
            "at install time -- `uv sync` in the source tree will not reach it. "
            "Restart Waive once the install finishes: it rebuilds the environment this "
            "process is running out of.)"
        )
    return "\n".join(lines)


# --- programs, not packages ----------------------------------------------------------

# Tried in order, first one present wins. brew leads deliberately, and not only for
# macOS: this machine has Homebrew *and* apt, and brew is the better suggestion of the
# two because it needs no sudo. An agent's shell has no tty, so `sudo apt install` does
# not prompt for a password -- it fails, or worse, hangs.
_MANAGERS: tuple[tuple[str, str], ...] = (
    ("brew", "brew install {}"),
    ("apt-get", "sudo apt install {}"),
    ("dnf", "sudo dnf install {}"),
    ("pacman", "sudo pacman -S {}"),
    ("zypper", "sudo zypper install {}"),
    ("apk", "sudo apk add {}"),
)

# Programs whose package is not named after the command. Anything absent from this table
# is assumed to be its own package name, which is right far more often than not.
_PACKAGES: dict[str, dict[str, str]] = {
    "rg": {"*": "ripgrep"},
    "fd": {"apt-get": "fd-find", "dnf": "fd-find", "*": "fd"},
    "node": {"apt-get": "nodejs", "dnf": "nodejs", "*": "node"},
    "npx": {"apt-get": "nodejs", "dnf": "nodejs", "*": "node"},
    "npm": {"apt-get": "nodejs", "dnf": "nodejs", "*": "node"},
    "sg": {"*": "ast-grep"},
    "pdftotext": {"apt-get": "poppler-utils", "dnf": "poppler-utils", "*": "poppler"},
    "pip": {"apt-get": "python3-pip", "dnf": "python3-pip", "*": "python-pip"},
}


def _package_for(program: str, manager: str) -> str:
    names = _PACKAGES.get(program)
    if names is None:
        return program
    return names.get(manager, names.get("*", program))


def program_remedy(program: str) -> str | None:
    """The command that would put ``program`` on PATH, if one can be worked out.

    ``None`` when no known package manager is present -- better to say nothing than to
    hand out an `apt install` on a box with no apt -- and ``None`` for anything that
    looks like a path, because an MCP server configured as `/opt/thing/server` is not a
    package and `brew install /opt/thing/server` is nonsense.
    """
    if "/" in program or "\\" in program:
        return None
    for manager, template in _MANAGERS:
        if shutil.which(manager) is not None:
            return template.format(_package_for(program, manager))
    return None


def missing_program(program: str, purpose: str) -> str:
    """A sentence about a missing *program*, with the install line when there is one."""
    label = _PACKAGES.get(program, {}).get("*", program)
    named = program if label == program else f"{label} ({program})"
    lines = [f"{purpose} needs {named}, which is not on PATH."]
    if (fix := program_remedy(program)) is not None:
        lines.append(f"  {fix}")
    return "\n".join(lines)


# "bash: line 1: foo: command not found" / "sh: 1: foo: not found" / "zsh: command not
# found: foo". Anchored per line because a command that merely *prints* those words
# should not trigger an install suggestion.
_NOT_FOUND = re.compile(
    r"^(?:[\w./-]+: )*(?:line \d+: |\d+: )?"
    r"(?:command not found: (?P<after>[\w.+-]+)|(?P<before>[\w.+-]+): (?:command )?not found)$",
    re.MULTILINE,
)


def not_found_in(stderr: str) -> str | None:
    """The program a shell could not find in ``stderr``, if that is what went wrong."""
    match = _NOT_FOUND.search(stderr)
    if match is None:
        return None
    return match.group("after") or match.group("before")


# Programs that are usually already present under another name. `python` fails on a
# box where `python3` has been there all along -- Debian and Ubuntu ship no bare
# `python` -- and "install it with brew" sends the model off to a package manager when
# retyping the command would do. A live session hit exactly that.
_ALIASES: dict[str, tuple[str, ...]] = {
    "python": ("python3",),
    "pip": ("pip3",),
}


def _present_alias(program: str) -> str | None:
    for alias in _ALIASES.get(program, ()):
        if shutil.which(alias) is not None:
            return alias
    return None


def shell_hint(exit_code: int, stderr: str) -> str | None:
    """Advice for a command that failed because the program is not installed.

    Exit 127 alone is not enough -- a script is free to exit 127 for its own reasons --
    so the message has to say so too.
    """
    if exit_code != 127:
        return None
    program = not_found_in(stderr)
    if program is None:
        return None
    if (alias := _present_alias(program)) is not None:
        return f"{program} is not installed, but {alias} is -- use {alias} instead."
    fix = program_remedy(program)
    if fix is None:
        return f"{program} is not installed."
    return f"{program} is not installed. Install it with: {fix}"
