"""How a tool call is described to a person.

``ToolOutput`` used to head each block with the raw tool name and the first line of
the *model-facing* string, clipped to 70 characters. For ``read_file`` that is a
padded line number and a literal tab; for ``list_dir`` it is the first filename. The
header said nothing you wanted to know, and the thing you did want -- what file, how
much of it, whether anything changed -- was already sitting in ``ToolResult.metadata``
and being thrown away.

Every builtin populates metadata now, so a summary never has to parse a string meant
for the model to find a number.

Two rules keep this honest:

- **Nothing here invents a fact.** A summary reports metadata or it falls back to the
  tool name. A plausible-sounding but wrong summary is worse than a dull one.
- **Every entry is wired.** The research doc records a reference TUI that built a
  gerund table for exactly this and never imported it; ``scripts/deadcode.py`` and the
  per-tool tests exist so that cannot happen quietly here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ramp.tool.base import ToolResult


class Kind(StrEnum):
    """What a tool *does*, for grouping and for tense.

    Coarser than the tool list on purpose: consecutive calls fold into one summary
    line by kind, so ``read_file`` and ``list_dir`` reading around a directory should
    land in different groups only if they read differently.
    """

    READ = "read"
    SEARCH = "search"
    LIST = "list"
    EDIT = "edit"
    WRITE = "write"
    DELETE = "delete"
    RUN = "run"
    CHECK = "check"
    PLAN = "plan"
    MEMORY = "memory"
    SKILL = "skill"
    WEB = "web"
    BROWSE = "browse"
    DELEGATE = "delegate"
    ASK = "ask"
    CODE = "code"
    OTHER = "other"


# Present tense while it happens, past tense once it has. Both forms are needed:
# the activity lane narrates in the present and the transcript records in the past.
_VERBS: dict[Kind, tuple[str, str]] = {
    Kind.READ: ("Reading", "Read"),
    Kind.SEARCH: ("Searching", "Searched"),
    Kind.LIST: ("Listing", "Listed"),
    Kind.EDIT: ("Editing", "Edited"),
    Kind.WRITE: ("Writing", "Wrote"),
    Kind.DELETE: ("Deleting", "Deleted"),
    Kind.RUN: ("Running", "Ran"),
    Kind.CHECK: ("Checking", "Checked"),
    Kind.PLAN: ("Planning", "Planned"),
    Kind.MEMORY: ("Remembering", "Remembered"),
    Kind.SKILL: ("Reading", "Read"),
    Kind.WEB: ("Searching", "Searched"),
    Kind.BROWSE: ("Browsing", "Browsed"),
    Kind.DELEGATE: ("Delegating", "Delegated"),
    Kind.ASK: ("Asking", "Asked"),
    Kind.CODE: ("Resolving", "Resolved"),
    Kind.OTHER: ("Working", "Did"),
}

_NOUNS: dict[Kind, tuple[str, str]] = {
    Kind.READ: ("file", "files"),
    Kind.SEARCH: ("search", "searches"),
    Kind.LIST: ("directory", "directories"),
    Kind.EDIT: ("edit", "edits"),
    Kind.WRITE: ("file", "files"),
    Kind.DELETE: ("file", "files"),
    Kind.RUN: ("command", "commands"),
    Kind.CHECK: ("check", "checks"),
    Kind.PLAN: ("plan", "plans"),
    Kind.MEMORY: ("note", "notes"),
    Kind.SKILL: ("skill", "skills"),
    Kind.WEB: ("page", "pages"),
    Kind.BROWSE: ("page", "pages"),
    Kind.DELEGATE: ("subagent", "subagents"),
    Kind.ASK: ("question", "questions"),
    Kind.CODE: ("symbol", "symbols"),
    Kind.OTHER: ("step", "steps"),
}


def verb(kind: Kind, *, running: bool = False) -> str:
    present, past = _VERBS.get(kind, _VERBS[Kind.OTHER])
    return present if running else past


def noun(kind: Kind, count: int = 1) -> str:
    singular, plural = _NOUNS.get(kind, _NOUNS[Kind.OTHER])
    return singular if count == 1 else plural


def relative_path(path: str | Path, workdir: Path | None = None) -> str:
    """The shortest honest way to write a path.

    Absolute paths are the single largest waste of horizontal room in a summary line,
    and the leading directories are the part nobody is reading.
    """
    text = str(path)
    if not text:
        return text
    try:
        candidate = Path(text).resolve()
    except OSError:  # pragma: no cover - only on a path the OS refuses to resolve
        return text

    if workdir is not None:
        try:
            return str(candidate.relative_to(workdir.resolve()))
        except ValueError:
            pass
    try:
        return "~/" + str(candidate.relative_to(Path.home()))
    except ValueError:
        return text


@dataclass(frozen=True, slots=True)
class Presentation:
    kind: Kind
    summarise: Callable[[ToolResult, dict[str, Any], Path | None], str]


def _first_path(result: ToolResult, workdir: Path | None) -> str:
    return relative_path(result.paths[0], workdir) if result.paths else ""


def _read(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    name = _first_path(result, workdir)
    shown, total = meta.get("shown"), meta.get("total_lines")
    if shown and total and shown < total:
        return f"{name} · {shown} of {total} lines"
    if total:
        return f"{name} · {total} lines"
    return name


def _search(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    pattern = str(meta.get("pattern", "")).strip()
    found = meta.get("total_found")
    quoted = f"{pattern!r}" if pattern else ""
    if found is None:
        return quoted
    hits = "no matches" if found == 0 else f"{found} match{'' if found == 1 else 'es'}"
    return f"{quoted} · {hits}" if quoted else hits


def _list(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    # The workspace root relativizes to ".", which reads as a typo in a sentence.
    # Naming it adds nothing either -- it is where everything already happens.
    name = _first_path(result, workdir)
    entries, directories = meta.get("entries"), meta.get("directories", 0)
    if entries is None:
        return name if name != "." else ""
    files = entries - directories
    parts = [] if name in ("", ".") else [name]
    counts = []
    if directories:
        counts.append(f"{directories} director{'y' if directories == 1 else 'ies'}")
    if files or not counts:
        counts.append(f"{files} file{'' if files == 1 else 's'}")
    return " · ".join([*parts, ", ".join(counts)])


def _edit(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    name = _first_path(result, workdir)
    diff = result.display or ""
    added = sum(1 for x in diff.splitlines() if x.startswith("+") and not x.startswith("+++"))
    removed = sum(1 for x in diff.splitlines() if x.startswith("-") and not x.startswith("---"))
    counts = f"+{added} -{removed}" if diff else ""
    # The fuzzy strategies are worth naming: "matched by whitespace" is the difference
    # between an edit that landed where you meant it and one that merely landed.
    strategy = str(meta.get("strategy", ""))
    note = f" ({strategy})" if strategy and strategy != "exact" else ""
    return f"{name} {counts}{note}".strip()


def _write(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    name = _first_path(result, workdir)
    lines = meta.get("lines")
    what = "new" if meta.get("created") else "replaced"
    return f"{name} · {what}, {lines} lines" if lines else f"{name} · {what}"


def _delete(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    name = _first_path(result, workdir)
    return name or str(meta.get("path") or "")


def _run(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    command = str(meta.get("command", "")).strip().replace("\n", " ")
    if len(command) > 48:
        command = command[:48] + "…"
    if meta.get("killed_by_user"):
        return f"{command} · stopped by you"
    if meta.get("timed_out"):
        return f"{command} · timed out"
    if meta.get("detached"):
        return f"{command} · moved to the background"
    if meta.get("process_id"):
        return f"{command} · running in the background"
    code = meta.get("exit_code")
    text = f"{command} · exit {code}" if code else command
    listeners = meta.get("listeners") or []
    if listeners:
        text += f" · left listening: {'; '.join(str(item) for item in listeners)}"
    return text


def _check(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    errors, total = meta.get("errors", 0), meta.get("total", 0)
    checkers = str(meta.get("checkers", "")).replace(",", ", ")
    if total == 0:
        head = "clean"
    elif errors:
        warnings = total - errors
        head = f"{errors} error{'' if errors == 1 else 's'}"
        if warnings:
            head += f", {warnings} warning{'' if warnings == 1 else 's'}"
    else:
        head = f"{total} warning{'' if total == 1 else 's'}"
    return f"{head} ({checkers})" if checkers else head


def _delegate(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    count, failed = meta.get("subagents", 0), meta.get("failed", 0)
    head = f"{count} {noun(Kind.DELEGATE, count)}"
    # A writing delegation is the one tool call in a turn that can change files the user
    # never saw being edited, so the file count is the thing worth showing.
    changed = meta.get("files_changed") or []
    if meta.get("write") and changed:
        head += f" · {len(changed)} file{'' if len(changed) == 1 else 's'} changed"
    if failed:
        head += f" · {failed} failed"
    if meta.get("background"):
        ids = meta.get("ids") or []
        head += f" · in the background ({', '.join(ids)})" if ids else " · in the background"
    return head


def _tasks(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    """How many background subagents are still at it, from the listing's own lines."""
    lines = [line for line in result.content.splitlines() if line.startswith("t")]
    running = sum("running" in line for line in lines)
    head = "background subagents"
    return f"{head} · {running} running" if running else head


def _browser(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    """Where the browser is, and what it just did there.

    The title rather than the URL: after three clicks a person reading the transcript
    wants to know they are on the checkout page, not to parse a query string.
    """
    where = str(meta.get("title") or meta.get("url") or "")
    if where.startswith(("http://", "https://")):
        where = where.removeprefix("https://").removeprefix("http://")
    if len(where) > 48:
        where = where[:48] + "…"

    # Location first, then what was done to it, so the line reads as a sentence after
    # the verb: "Browsed Checkout · clicked "Pay"".
    target = str(meta.get("target") or "")
    did = {
        "click": f'clicked "{target}"' if target else "clicked",
        "type": f'typed into "{target}"' if target else "typed",
        "scroll": "scrolled",
        "back": "went back",
        "screenshot": "screenshot",
    }.get(str(meta.get("action", "")), "")

    return " · ".join(part for part in (where, did) if part)


def _exit_plan(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    """`{title} · approved` -- the headline is the decision, not the mechanics."""
    del workdir
    title = str(meta.get("title") or "").strip()
    tail = {
        "approved": " · approved",
        "tweak": " · awaiting feedback",
        "recorded": " · recorded",
    }.get(str(meta.get("plan_decision", "")), "")
    return f"{title}{tail}" if title else ""


def _plan(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    done, total = meta.get("done"), meta.get("total")
    if total:
        return f"{done or 0} of {total} done"
    return ""


def _failure_reason(result: ToolResult) -> str:
    """Why a call failed, in a form fit for a headline.

    Tool errors reach the model as "[invalid_arguments] tasks is required…". The
    bracketed kind is an internal name and has no business on screen, but the sentence
    after it is exactly what the user needs -- without it a failed call reads as a bare
    verb ("Planned") with the reason buried in a body they have to open.
    """
    first = result.content.strip().split("\n", 1)[0]
    if first.startswith("["):
        _, _, rest = first.partition("]")
        first = rest.strip() or first
    return first if len(first) <= 70 else first[:70] + "…"


def _skill(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    name = meta.get("skill")
    if name:
        lines = meta.get("lines")
        written = "wrote" if meta.get("created") else None
        if written:
            return f"skill {name}"
        return f"skill {name} · {lines} lines" if lines else f"skill {name}"
    matched = meta.get("matched")
    if matched is not None:
        return f"{matched} skill{'' if matched == 1 else 's'} listed"
    return ""


def _web(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    if (query := meta.get("query")) is not None:
        found = meta.get("results", 0)
        hits = "nothing" if not found else f"{found} result{'' if found == 1 else 's'}"
        return f"{query!r} · {hits}"
    if url := meta.get("url"):
        chars = meta.get("chars")
        shortened = str(url).removeprefix("https://").removeprefix("http://")
        if len(shortened) > 48:
            shortened = shortened[:48] + "…"
        return f"{shortened} · {chars} chars" if chars else shortened
    return ""


def _ask(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    """`'question' · answered` -- the question is the headline, the body has the answer."""
    del workdir
    question = str(meta.get("question") or "").strip()
    if not question:
        return ""
    if len(question) > 50:
        question = question[:50] + "…"
    answered = meta.get("answered")
    tail = "" if answered is None else (" · answered" if answered else " · no answer")
    return f"{question!r}{tail}"


def _code_intel(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    del workdir
    symbol = str(meta.get("symbol") or "").strip()
    if not symbol:
        return ""
    action = str(meta.get("action") or "")
    if action == "rename":
        new_name = str(meta.get("new_name") or "").strip()
        head = f"{symbol} → {new_name}" if new_name else symbol
        files = meta.get("files_changed")
        if files:
            return f"{head} · {files} file{'' if files == 1 else 's'}"
        return head
    count = meta.get("count")
    if action == "references" and count is not None:
        return f"{symbol} · {count} reference{'' if count == 1 else 's'}"
    return symbol


def _bare(result: ToolResult, meta: dict[str, Any], workdir: Path | None) -> str:
    """Fall back to the first line of content, for tools with nothing structured."""
    first = result.content.strip().split("\n", 1)[0]
    return first if len(first) <= 60 else first[:60] + "…"


PRESENTATIONS: dict[str, Presentation] = {
    "read_file": Presentation(Kind.READ, _read),
    "search_files": Presentation(Kind.SEARCH, _search),
    "session_search": Presentation(Kind.SEARCH, _search),
    "list_dir": Presentation(Kind.LIST, _list),
    "patch": Presentation(Kind.EDIT, _edit),
    "write_file": Presentation(Kind.WRITE, _write),
    "delete_file": Presentation(Kind.DELETE, _delete),
    "terminal": Presentation(Kind.RUN, _run),
    "process": Presentation(Kind.RUN, _bare),
    "diagnostics": Presentation(Kind.CHECK, _check),
    "todo": Presentation(Kind.PLAN, _plan),
    "exit_plan": Presentation(Kind.PLAN, _exit_plan),
    "memory": Presentation(Kind.MEMORY, _bare),
    "skill": Presentation(Kind.SKILL, _skill),
    "web_search": Presentation(Kind.WEB, _web),
    "web_fetch": Presentation(Kind.WEB, _web),
    "browser": Presentation(Kind.BROWSE, _browser),
    "skill_write": Presentation(Kind.WRITE, _skill),
    "delegate": Presentation(Kind.DELEGATE, _delegate),
    "tasks": Presentation(Kind.CHECK, _tasks),
    "ask_user": Presentation(Kind.ASK, _ask),
    "code_intel": Presentation(Kind.CODE, _code_intel),
    "mcp_resources": Presentation(Kind.READ, _bare),
}


def kind_of(tool: str) -> Kind:
    entry = PRESENTATIONS.get(tool)
    return entry.kind if entry else Kind.OTHER


def describe(tool: str, result: ToolResult, workdir: Path | None = None) -> str:
    """A person-facing headline for one completed call.

    Never raises: a summary is decoration, and a tool that returned something
    unexpected must still show its output rather than take the transcript down.
    """
    entry = PRESENTATIONS.get(tool)
    kind = entry.kind if entry else Kind.OTHER
    try:
        detail = entry.summarise(result, result.metadata, workdir) if entry else _bare(
            result, result.metadata, workdir
        )
    except Exception:  # pragma: no cover - a summariser must never break rendering
        detail = ""

    head = verb(kind)
    if result.is_error and not detail:
        reason = _failure_reason(result)
        return f"{head} — {reason}" if reason else head
    return f"{head} {detail}" if detail else head


def title_for(tool: str, result: ToolResult, workdir: Path | None = None) -> str:
    """The header line, with the raw tool name kept only when nothing better exists."""
    described = describe(tool, result, workdir)
    if described.split(" ", 1)[0] == verb(Kind.OTHER):
        return tool.replace("_", " ")
    return described
