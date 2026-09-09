"""What an old tool result is sent as, once it costs more than it is worth.

A ramp message used to have two states: whole, or hidden by compaction. So a tool
result rode in every later request byte-identical until something hid it wholesale.
Measured on this machine: tool results are 52.7% of the bytes re-sent in a long
session's final request and assistant tool-call arguments another 42.3%, and the cost
compounds -- a 20,000-character result arriving at turn 50 of 298 is charged on all 248
requests after it. Stubbing above 2,000 characters would have cut the largest recorded
session by 21.7% of the 40.8M prompt tokens it actually billed.

This is the third state. A stub says what the call was and what it produced, and names
the way back to the full text, which is still in the store, the archive and the
full-text index. Three rules hold it together:

* **Every stub names its recovery.** The content is never destroyed, so "you cannot see
  this any more" would be a lie; `session_search` finds it and `read_file` re-reads the
  file a result came from.
* **A summariser never raises.** It runs over history a model produced, including
  malformed arguments the loop deliberately kept, and a crash here would stop a turn
  that had nothing wrong with it. The fallback names the tool and the size.
* **A capped argument stays valid JSON.** Providers reject a tool call whose arguments
  do not parse, on every subsequent request, until it leaves the window.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from ramp.agent.compaction import KEEP_RECENT
from ramp.session.context import message_text
from ramp.session.message import Message, Role

#: Below this a stub costs more than it saves. 2,000 is where the measurement put the
#: savings: 37% of tool results are larger, and they hold 84% of the bytes.
DEFAULT_MIN_CHARS = 2_000

#: How much of a written file to keep in a capped argument. Enough to see what was
#: being written without carrying the file a second time.
ARG_HEAD_CHARS = 400

RECOVERY = "Recover the full text with session_search."


def _fmt(number: int) -> str:
    return f"{number:,}"


def _arg(call_arguments: str, *names: str) -> str:
    """One named argument out of a raw call, or "" if it is not readable.

    The arguments are whatever the model produced, and the loop keeps malformed ones on
    purpose so it can tell the model to reissue. Reading them must not raise.
    """
    try:
        parsed = json.loads(call_arguments)
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    for name in names:
        value = parsed.get(name)
        if isinstance(value, str) and value:
            return value
        if value not in (None, "", [], {}):
            return str(value)
    return ""


def _terminal(args: str, content: str) -> str:
    command = " ".join(_arg(args, "command").split())
    lines = content.count("\n") + 1
    return f"ran `{command[:120]}` -> {_fmt(lines)} lines"


def _read_file(args: str, content: str) -> str:
    path = _arg(args, "path")
    offset, limit = _arg(args, "offset"), _arg(args, "limit")
    where = f" from line {offset}" if offset else ""
    where += f", {limit} lines" if limit else ""
    return f"read {path}{where}"


def _search_files(args: str, content: str) -> str:
    pattern = _arg(args, "pattern", "query")
    path = _arg(args, "path") or "."
    return f'searched "{pattern[:80]}" in {path}'


def _list_dir(args: str, content: str) -> str:
    return f"listed {_arg(args, 'path') or '.'}"


def _write_file(args: str, content: str) -> str:
    return f"wrote {_arg(args, 'path')}"


def _patch(args: str, content: str) -> str:
    return f"patched {_arg(args, 'path')}"


def _delegate(args: str, content: str) -> str:
    goals = _arg(args, "goals", "goal", "task")
    return f'delegated "{goals[:100]}"'

def _web(args: str, content: str) -> str:
    return f"fetched {_arg(args, 'url', 'query')[:100]}"


#: One per tool that produces bulk. A tool absent from here gets the generic form,
#: which is honest rather than wrong; `tests/test_demote.py` pins that every tool the
#: registry offers either has an entry or is deliberately left to the fallback.
SUMMARISERS: dict[str, Callable[[str, str], str]] = {
    "terminal": _terminal,
    "read_file": _read_file,
    "search_files": _search_files,
    "list_dir": _list_dir,
    "write_file": _write_file,
    "patch": _patch,
    "delegate": _delegate,
    "web_fetch": _web,
    "web_search": _web,
}


def summarise_result(tool: str, arguments: str, content: str) -> str:
    """The one line a tool result becomes.

    Never raises: this runs over a whole session's history, including calls whose
    arguments never parsed, and a stub is not worth failing a turn for.
    """
    try:
        summariser = SUMMARISERS.get(tool)
        detail = summariser(arguments, content) if summariser else ""
    except Exception:
        detail = ""
    body = f"{tool}: {detail}" if detail else tool
    return f"[{body} -- {_fmt(len(content))} chars omitted. {RECOVERY}]"


def cap_arguments(arguments: str, head: int = ARG_HEAD_CHARS) -> str | None:
    """A call's arguments with the bulky values shortened, or None to leave them alone.

    Only string values are shortened, and only the ones long enough to matter, so a
    `path` survives whole and a file body does not. The result is re-serialised from
    the parsed object, which is what keeps it valid JSON: a provider rejects a call it
    cannot parse on every request until the call leaves the window.
    """
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    capped, changed = {}, False
    for key, value in parsed.items():
        if isinstance(value, str) and len(value) > head * 2:
            omitted = len(value) - head
            capped[key] = f"{value[:head]}…[{_fmt(omitted)} more chars; read the file]"
            changed = True
        else:
            capped[key] = value
    if not changed:
        return None
    return json.dumps(capped, ensure_ascii=False)


def result_stub(message: Message, call_by_id: dict[str, Any]) -> str | None:
    """The stub for one tool-result message, or None to leave it whole."""
    if message.role is not Role.TOOL or message.stub is not None:
        return None
    call = call_by_id.get(message.tool_call_id or "")
    tool = getattr(call, "name", "") or "tool"
    arguments = getattr(call, "arguments", "") or ""
    return summarise_result(tool, arguments, message.content)


def argument_stub(message: Message, head: int = ARG_HEAD_CHARS) -> str | None:
    """The stub for an assistant message's oversized call arguments, or None.

    The stub is a JSON object mapping call id to the replacement arguments string,
    which is the shape `Message._stubbed_calls` reads.
    """
    if message.role is not Role.ASSISTANT or message.stub is not None:
        return None
    capped = {}
    for call in message.tool_calls:
        replacement = cap_arguments(call.arguments, head)
        if replacement is not None and len(replacement) < len(call.arguments):
            capped[call.id] = replacement
    return json.dumps(capped, ensure_ascii=False) if capped else None


@dataclass(slots=True)
class DemotionPlan:
    """What one pass would stub, and what it would buy."""

    stubs: list[tuple[int, str, str, int]] = field(default_factory=list)
    reclaimed_chars: int = 0

    def __bool__(self) -> bool:
        return bool(self.stubs)


def plan(
    messages: list[Message],
    *,
    min_chars: int = DEFAULT_MIN_CHARS,
    keep_recent: int = KEEP_RECENT,
    already: set[int] | None = None,
) -> DemotionPlan:
    """Which messages to stub, oldest first, protecting the tail.

    The last `keep_recent` messages are never touched -- the current exchange is the
    one the model is answering, and shrinking it answers a question nobody asked. That
    is the same rule `budget.trim_to_fit` holds, for the same reason.

    Duplicate results are collapsed wherever they are, including the tail, because that
    pass is lossless: the newest copy of a repeated result is always kept whole and the
    older ones point at it.
    """
    done = already or set()
    call_by_id = {
        call.id: call
        for message in messages
        for call in message.tool_calls
    }
    #: message id -> the call it answered, so a duplicate can name the result it
    #: points at. "Identical to a later result" is true and unhelpful on its own.
    by_call = {m.id: m.tool_call_id or "" for m in messages if m.role is Role.TOOL}
    visible = [m for m in messages if not m.hidden and m.id is not None]
    protected = {m.id for m in visible[-keep_recent:]} if keep_recent else set()

    # Newest copy of each repeated tool result wins; older ones become a pointer.
    newest_by_content: dict[str, int] = {}
    for message in visible:
        if message.role is Role.TOOL and len(message.content) >= min_chars and message.id:
            newest_by_content[message.content] = message.id

    out = DemotionPlan()
    for message in visible:
        message_id = message.id
        if message_id is None or message_id in done or message.stub is not None:
            continue
        text = message_text(message)
        if message.role is Role.TOOL:
            if len(message.content) < min_chars:
                continue
            if message_id in protected:
                # Duplicates are lossless and were collapsed anywhere at first,
                # including the tail. A live run showed why that is wrong: the model
                # had asked for four files in one turn, saw three of its own results
                # replaced mid-thought, and fell back to `grep` to answer. Cheap to
                # send twice, expensive to make it work around.
                continue
            duplicate = newest_by_content.get(message.content)
            if duplicate is not None and duplicate != message_id:
                later = call_by_id.get(by_call.get(duplicate, ""))
                names = f"{later.name}: {_arg(later.arguments, 'path', 'command', 'url')}" if later else ""
                where = f" ({names.strip(': ')})" if names.strip(": ") else ""
                pointer = (
                    f"[identical to a later result in this session{where} "
                    f"-- {_fmt(len(message.content))} chars. {RECOVERY}]"
                )
                out.stubs.append((message_id, "duplicate", pointer, len(message.content)))
                out.reclaimed_chars += len(message.content) - len(pointer)
                continue
            summary = result_stub(message, call_by_id)
            if summary is None or len(summary) >= len(message.content):
                continue
            out.stubs.append((message_id, "result", summary, len(message.content)))
            out.reclaimed_chars += len(message.content) - len(summary)
        elif message.role is Role.ASSISTANT and message.tool_calls:
            if message_id in protected or len(text) < min_chars:
                continue
            capped = argument_stub(message)
            if capped is None:
                continue
            saved = len(text) - len(message_text(replace(message, stub=capped)))
            if saved <= 0:
                continue
            out.stubs.append((message_id, "args", capped, len(text)))
            out.reclaimed_chars += saved
    return out
