#!/usr/bin/env bash
#
# install.sh -- put `waive` (and its old name, `ramp`) on your PATH.
#
# Builds the project virtualenv (uv if it is available, plain venv+pip otherwise) and
# links the console script into a bin directory. The install is *editable*: the linked
# `waive` runs this checkout, so an edit here takes effect on the next invocation with
# no reinstall step.
#
#   ./scripts/install.sh                 # runtime only
#   ./scripts/install.sh --browser       # + the ~150 MB chromium the browser tool needs
#   ./scripts/install.sh --dev           # + pytest / ruff / mypy, and chromium: the suite needs it
#   ./scripts/install.sh --uninstall     # remove the link and the venv
#
# Exit codes: 0 installed, 1 a prerequisite could not be satisfied.

set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${RAMP_BIN_DIR:-$HOME/.local/bin}"
VENV="$ROOT/.venv"

WANT_DEV=0
WANT_BROWSER=0
WANT_SCAN=0
ASSUME_YES=0
FORCE_PIP=0
UNINSTALL=0

# ---------------------------------------------------------------- output helpers

if [ -t 1 ]; then
    BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'
    YELLOW=$'\033[33m'; RESET=$'\033[0m'
else
    BOLD=''; DIM=''; RED=''; GREEN=''; YELLOW=''; RESET=''
fi

step() { printf '%s==>%s %s\n' "$BOLD" "$RESET" "$*"; }
ok()   { printf '  %s✓%s %s\n' "$GREEN" "$RESET" "$*"; }
warn() { printf '  %s!%s %s\n' "$YELLOW" "$RESET" "$*"; }
note() { printf '    %s%s%s\n' "$DIM" "$*" "$RESET"; }
die()  { printf '  %sx%s %s\n' "$RED" "$RESET" "$*" >&2; exit 1; }

usage() {
    # The header comment above is the help text: print from line 3 to the first line
    # that is not a comment, so editing the header cannot desynchronise a line range.
    awk 'NR > 2 { if (/^#/) { sub(/^# ?/, ""); print; next } exit }' "${BASH_SOURCE[0]}"
    cat <<'EOF'

Options:
  --dev        install the dev extra (pytest, pytest-randomly, ruff, mypy). The env is
               synced to match, so a later run without --dev removes them again.
               Implies --browser: tests/test_browser.py drives a real chromium
  --browser    download chromium for the `browser` tool (~150 MB, once)
  --scan       run `waive scan --auto` afterwards to find models and assign roles
  --pip        skip uv even if it is installed; use python -m venv + pip
  --yes, -y    never prompt (installs uv without asking, if it is missing)
  --uninstall  remove the linked command and .venv, then exit
  --help, -h   this text

Environment:
  RAMP_BIN_DIR  where to link the command (default ~/.local/bin)
EOF
}

# ---------------------------------------------------------------- argument parse

while [ $# -gt 0 ]; do
    case "$1" in
        --dev)       WANT_DEV=1; WANT_BROWSER=1 ;;
        --browser)   WANT_BROWSER=1 ;;
        --scan)      WANT_SCAN=1 ;;
        --pip)       FORCE_PIP=1 ;;
        --yes|-y)    ASSUME_YES=1 ;;
        --uninstall) UNINSTALL=1 ;;
        --help|-h)   usage; exit 0 ;;
        *)           printf 'unknown option: %s\n\n' "$1" >&2; usage >&2; exit 1 ;;
    esac
    shift
done

cd "$ROOT"

# ---------------------------------------------------------------------- uninstall

if [ "$UNINSTALL" = 1 ]; then
    step "Removing waive"
    for name in waive ramp; do
        if [ -L "$BIN_DIR/$name" ] || [ -f "$BIN_DIR/$name" ]; then
            rm -f "$BIN_DIR/$name"; ok "unlinked $BIN_DIR/$name"
        fi
    done
    if command -v uv >/dev/null 2>&1 && uv tool list 2>/dev/null | grep -q '^ramp '; then
        uv tool uninstall ramp >/dev/null 2>&1 && ok "removed the uv tool install"
    fi
    if [ -d "$VENV" ]; then
        rm -rf "$VENV"; ok "removed $VENV"
    fi
    note "config and history under ~/.ramp were left alone"
    exit 0
fi

# --------------------------------------------------------------------- preflight

step "Checking prerequisites"

# ramp shells out to git for checkpoints, worktree delegation and the archive. Not
# optional: `ramp undo` and `delegate` are both git, and so is the whole archive path.
command -v git >/dev/null 2>&1 || die "git is required. Install it: sudo apt install git"
ok "git $(git --version | awk '{print $3}')"

# search_files is ripgrep. Everything else is Python, so this is the one warn-only
# check -- ramp starts without it and reports the install command when the tool runs.
if command -v rg >/dev/null 2>&1; then
    ok "ripgrep $(rg --version | head -1 | awk '{print $2}')"
else
    warn "ripgrep not found -- the search_files tool will not work"
    note "sudo apt install ripgrep   (or: brew install ripgrep)"
fi

# requires-python is >=3.11,<3.14; .python-version pins 3.12. uv will fetch a matching
# interpreter on its own, so this search only has to succeed on the pip path.
find_python() {
    local candidate
    for candidate in python3.12 python3.13 python3.11 python3; do
        command -v "$candidate" >/dev/null 2>&1 || continue
        if "$candidate" -c 'import sys; raise SystemExit(0 if (3,11) <= sys.version_info < (3,14) else 1)' 2>/dev/null; then
            printf '%s' "$candidate"; return 0
        fi
    done
    return 1
}

PYTHON="$(find_python || true)"
PIP_BLOCKED=""
if [ -n "$PYTHON" ]; then
    PY_VERSION="$("$PYTHON" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
    ok "$PYTHON $PY_VERSION"
    # Debian and Ubuntu ship `venv` without `ensurepip`, so `python3 -m venv --help`
    # succeeds and `python3 -m venv .venv` then fails halfway through, leaving a
    # directory with no pip in it. Ask the question that actually predicts the outcome,
    # and record it quietly: it only matters if pip ends up being the backend, since uv
    # builds its own environments without ever asking python to bootstrap one.
    if ! "$PYTHON" -c 'import ensurepip' >/dev/null 2>&1; then
        PIP_BLOCKED="sudo apt install python${PY_VERSION%.*}-venv"
    fi
fi

# ------------------------------------------------------------ pick a build backend

# uv is preferred for one reason: uv.lock. `uv sync` reproduces the exact dependency
# set the suite is green against; pip resolves fresh every time and the pins in
# pyproject.toml only cover direct dependencies.
BACKEND=""
if [ "$FORCE_PIP" = 1 ] && [ -n "$PIP_BLOCKED" ]; then
    die "--pip was asked for, but: $PIP_BLOCKED"
fi
if [ "$FORCE_PIP" = 0 ]; then
    if command -v uv >/dev/null 2>&1; then
        BACKEND="uv"
    elif [ -x "$HOME/.local/bin/uv" ]; then
        PATH="$HOME/.local/bin:$PATH"; BACKEND="uv"
    fi
fi

if [ -z "$BACKEND" ] && [ "$FORCE_PIP" = 0 ]; then
    if [ -n "$PIP_BLOCKED" ]; then
        note "uv is the only backend that works here without installing a system package"
    fi
    if [ "$ASSUME_YES" = 1 ]; then
        reply="y"
    elif [ -t 0 ]; then
        printf '  uv is not installed. Install it from astral.sh? [Y/n] '
        read -r reply || reply="n"
    else
        reply="n"
    fi
    case "${reply:-y}" in
        [Nn]*) [ -n "$PIP_BLOCKED" ] || note "continuing with venv + pip" ;;
        *)
            command -v curl >/dev/null 2>&1 || die "curl is needed to install uv. Re-run with --pip"
            step "Installing uv"
            curl -LsSf https://astral.sh/uv/install.sh | sh
            PATH="$HOME/.local/bin:$PATH"
            # Not `cmd && BACKEND=uv`: that leaves a failed test as the branch's exit
            # status, and under `set -e` the script would end here saying nothing.
            if command -v uv >/dev/null 2>&1; then
                BACKEND="uv"
            else
                die "uv installed but is not on PATH -- open a new shell and re-run"
            fi
            ;;
    esac
fi

if [ -z "$BACKEND" ]; then
    [ -n "$PYTHON" ] || die "no python between 3.11 and 3.13 was found, and uv is not installed"
    [ -z "$PIP_BLOCKED" ] || die "uv was declined and pip cannot work here. Run: $PIP_BLOCKED"
    BACKEND="pip"
fi

# ------------------------------------------------------------------------ install

step "Building the environment ($BACKEND)"

if [ "$BACKEND" = "uv" ]; then
    ok "uv $(uv --version | awk '{print $2}')"
    EXTRAS=""
    [ "$WANT_DEV" = 1 ] && EXTRAS="$EXTRAS --extra dev"
    [ "$WANT_BROWSER" = 1 ] && EXTRAS="$EXTRAS --extra browser"
    # shellcheck disable=SC2086 -- word splitting is the point
    uv sync $EXTRAS
else
    if [ ! -d "$VENV" ]; then
        # A half-built venv is worse than none: the next run sees the directory, skips
        # creation, and fails on a missing bin/python instead of on the real cause.
        "$PYTHON" -m venv "$VENV" || { rm -rf "$VENV"; die "could not create $VENV"; }
        ok "created $VENV"
    else
        note "reusing $VENV"
    fi
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    if [ "$WANT_DEV" = 1 ]; then
        "$VENV/bin/python" -m pip install -e '.[dev,browser]'
    elif [ "$WANT_BROWSER" = 1 ]; then
        "$VENV/bin/python" -m pip install -e '.[browser]'
    else
        "$VENV/bin/python" -m pip install -e .
    fi
fi

# Both backends install the project editable, so this is the one binary either way.
[ -x "$VENV/bin/waive" ] || die "the install finished but $VENV/bin/waive is missing"
ok "installed waive $("$VENV/bin/python" -c 'import importlib.metadata as m; print(m.version("ramp"))')"

# --------------------------------------------------------------------- the browser

if [ "$WANT_BROWSER" = 1 ]; then
    step "Downloading chromium for the browser tool"
    if "$VENV/bin/playwright" install chromium; then
        ok "chromium ready"
    else
        warn "the download failed -- the browser tool will report this when used"
        note "system libraries may be missing: sudo $VENV/bin/playwright install-deps chromium"
    fi
fi

# ------------------------------------------------------------------------ linking

step "Linking the command"

mkdir -p "$BIN_DIR"
existing="$(command -v waive 2>/dev/null || true)"
if [ -n "$existing" ] && [ "$existing" != "$BIN_DIR/waive" ] && [ ! -L "$existing" ]; then
    warn "another waive is already first on PATH: $existing"
    note "it will keep winning until $BIN_DIR comes before $(dirname "$existing")"
fi
ln -sfn "$VENV/bin/waive" "$BIN_DIR/waive"
ok "$BIN_DIR/waive -> $VENV/bin/waive"
# The old name, so existing scripts keep working.
ln -sfn "$VENV/bin/ramp" "$BIN_DIR/ramp"

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        warn "$BIN_DIR is not on your PATH"
        rc="$HOME/.bashrc"
        [ -n "${ZSH_VERSION:-}" ] && rc="$HOME/.zshrc"
        note "echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> $rc && exec \$SHELL"
        PATH="$BIN_DIR:$PATH"
        ;;
esac

# ------------------------------------------------------------------- verification

step "Verifying"
"$BIN_DIR/waive" --help >/dev/null || die "the installed command does not run"
ok "\`waive\` responds"

# ------------------------------------------------------------------- next steps

if [ "$WANT_SCAN" = 1 ]; then
    step "Finding models on this network"
    "$BIN_DIR/waive" scan --auto --yes
else
    printf '\n%sNext%s\n' "$BOLD" "$RESET"
    printf '  waive scan --auto       find every server here and assign the roles\n'
    printf '  waive run "..."         headless\n'
    printf '  waive tui               interactive\n'
    if [ "$WANT_DEV" = 1 ]; then
        if [ "$BACKEND" = "uv" ]; then
            printf '  uv run pytest tests/    the suite (hermetic, random order)\n'
        else
            printf '  .venv/bin/pytest tests/ the suite (hermetic, random order)\n'
        fi
    fi
    if [ "$WANT_BROWSER" = 0 ]; then
        printf '\n%s  the browser tool needs one more step: ./scripts/install.sh --browser%s\n' "$DIM" "$RESET"
    fi
fi

printf '\n'
