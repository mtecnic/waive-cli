"""Conversation message model (ARCH.md §4).

The wire format is OpenAI's, but the stored form carries more: reasoning, token
counts, timing, and whether a tool result was an error. Those are needed by the UI and
by compaction, and are dropped on the way out to the model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass(slots=True)
class ToolCallRecord:
    """A tool call as stored. ``arguments`` is the raw string the model produced."""

    id: str
    name: str
    arguments: str

    def to_dict(self) -> dict[str, Any]:
        """The lossless form -- storage and archive. Raw string preserved verbatim."""
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }

    def to_openai(self) -> dict[str, Any]:
        # The WIRE form must be valid JSON even when the stored form is not. A
        # 10-character malformed call ('{"limit": ') was once persisted verbatim and
        # replayed to every endpoint on every later request -- HTTP 400 from all five
        # boxes, forever; the session was unrecoverable. Storage stays lossless (the
        # archive round-trip keeps the raw string, and the error tool-result already
        # showed it to the model per invariant 1); only the wire is repaired.
        arguments = self.arguments
        try:
            json.loads(arguments or "{}")
        except (TypeError, ValueError):
            arguments = "{}"
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": arguments},
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ToolCallRecord:
        function = payload.get("function", {})
        return cls(
            id=str(payload.get("id", "")),
            name=str(function.get("name", payload.get("name", ""))),
            arguments=str(function.get("arguments", payload.get("arguments", ""))),
        )


# Bumped when the on-disk archive record shape changes. Written on every record so a
# reader can tell which shape it is holding.
ARCHIVE_VERSION = 1


@dataclass(slots=True)
class Message:
    """One conversation entry."""

    role: Role
    content: str = ""
    id: int | None = None
    session_id: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    tool_call_id: str | None = None
    is_error: bool = False
    model: str | None = None
    tokens: int | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # Messages hidden from the model but kept for the transcript, and vice versa.
    hidden: bool = False
    # Written by ramp in the user's voice rather than typed by the user. The compaction
    # summary is the only one: it must be role='user' because a second system message
    # mid-conversation confuses local models, which left a row in every transcript,
    # search index and archive that nobody had said.
    synthetic: bool = False
    #: What a native wire must replay to continue this turn -- a signed thinking
    #: block, a thought signature -- keyed by wire (`anthropic.thinking`, ...). Rows in
    #: `message_provider_state`; only assistant messages that had some carry any.
    provider_state: dict[str, str] = field(default_factory=dict)
    #: What to send instead of `content`, once this message is worth less than the
    #: tokens it costs to keep re-sending it. Rows in `message_stubs`; `content` is
    #: never touched, so the transcript, the archive and `session_search` still hold
    #: the original and the stub can be undone. Read here and by `message_text`
    #: (what the budget counts) and nowhere else.
    stub: str | None = None

    @property
    def sent(self) -> str:
        """The text a provider receives for this message."""
        return self.stub if self.stub is not None else self.content

    def to_openai(self) -> dict[str, Any]:
        """Render for the chat-completions API.

        Reasoning is deliberately not sent back: providers reject unknown fields on
        assistant messages, and replaying a model's own reasoning tends to make it
        loop on the same thought.
        """
        payload: dict[str, Any] = {"role": self.role.value}

        if self.role is Role.TOOL:
            payload["tool_call_id"] = self.tool_call_id or ""
            payload["content"] = self.sent
            return payload

        if self.role is Role.ASSISTANT and self.tool_calls:
            # The API requires content to be present but allows it to be null when
            # the turn was purely tool calls.
            payload["content"] = self.content or None
            # A stub on an assistant message caps its *arguments*: the file bodies a
            # `write_file` carries are re-sent on every later request and were 42% of
            # the bytes measured here. The stub holds the replacement JSON.
            payload["tool_calls"] = [
                c.to_openai() for c in (self._stubbed_calls() or self.tool_calls)
            ]
            if self.provider_state:
                # For the native wires, which translate it; the OpenAI wire strips
                # it before sending (`ChatRequest.to_payload`). Only on a message
                # with calls: that is the one turn a provider makes replay mandatory.
                payload["provider_state"] = dict(self.provider_state)
            return payload

        payload["content"] = self.content
        return payload

    def _stubbed_calls(self) -> list[ToolCallRecord] | None:
        """The capped form of this message's tool calls, or None to send them whole.

        The stub is a JSON object mapping call id to the replacement `arguments`
        string. Anything unparseable means send the calls as they are: a malformed
        stub must never cost the model the record of what it did.
        """
        if self.stub is None or not self.tool_calls:
            return None
        try:
            capped = json.loads(self.stub)
        except (TypeError, ValueError):
            return None
        if not isinstance(capped, dict):
            return None
        return [
            replace(call, arguments=capped[call.id])
            if isinstance(capped.get(call.id), str)
            else call
            for call in self.tool_calls
        ]

    @property
    def preview(self) -> str:
        text = self.content.strip().replace("\n", " ")
        if self.tool_calls and not text:
            text = ", ".join(f"{c.name}(…)" for c in self.tool_calls)
        return text[:120]

    def to_archive(self, *, detail: str = "advanced") -> dict[str, Any]:
        """Render for the archive: lossless, and not what the API sees.

        ``to_openai`` is lossy by design -- it drops reasoning, tokens, model and
        timestamps, and reshapes the payload per role. ``asdict`` is no good either: it
        chokes on ``datetime`` and emits ``Role`` as an enum. So this is written out by
        hand, and ``from_archive(to_archive(m)) == m`` is the test that makes "usable
        later" a guarantee rather than a hope.

        ``simple`` keeps what a person would read back. ``advanced`` keeps everything.
        """
        payload: dict[str, Any] = {
            "type": "message",
            "v": ARCHIVE_VERSION,
            "id": self.id,
            "role": self.role.value,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
        }
        if detail == "simple":
            return payload

        payload.update(
            {
                "session_id": self.session_id,
                "reasoning": self.reasoning,
                "provider_state": dict(self.provider_state),
                "tool_calls": [c.to_dict() for c in self.tool_calls],
                "tool_call_id": self.tool_call_id,
                "is_error": self.is_error,
                "model": self.model,
                "tokens": self.tokens,
                "hidden": self.hidden,
                "synthetic": self.synthetic,
            }
        )
        return payload

    @classmethod
    def from_archive(cls, payload: dict[str, Any]) -> Message:
        """Rebuild a message from its archived form."""
        return cls(
            role=Role(payload["role"]),
            content=payload.get("content", ""),
            id=payload.get("id"),
            session_id=payload.get("session_id", ""),
            reasoning=payload.get("reasoning", ""),
            tool_calls=[
                ToolCallRecord.from_dict(c) for c in payload.get("tool_calls") or []
            ],
            tool_call_id=payload.get("tool_call_id"),
            is_error=bool(payload.get("is_error", False)),
            model=payload.get("model"),
            tokens=payload.get("tokens"),
            created_at=datetime.fromisoformat(payload["created_at"]),
            hidden=bool(payload.get("hidden", False)),
            synthetic=bool(payload.get("synthetic", False)),
            provider_state={
                str(k): str(v) for k, v in (payload.get("provider_state") or {}).items()
            },
        )

    def encode_tool_calls(self) -> str | None:
        """Storage form -- lossless, so a malformed raw string survives the round
        trip (the wire repair happens only in `to_openai`)."""
        if not self.tool_calls:
            return None
        return json.dumps([c.to_dict() for c in self.tool_calls])

    @staticmethod
    def decode_tool_calls(raw: str | None) -> list[ToolCallRecord]:
        if not raw:
            return []
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(payload, list):
            return []
        return [ToolCallRecord.from_dict(item) for item in payload if isinstance(item, dict)]


def to_openai_messages(messages: list[Message], system: str | None = None) -> list[dict[str, Any]]:
    """Render a transcript for the API, dropping hidden entries.

    Orphan repair: a tool message whose call was compacted away, or an assistant turn
    whose tool results were dropped, both make providers reject the request outright.
    Rather than fail the turn, unmatched entries are pruned here.
    """
    visible = [m for m in messages if not m.hidden]

    call_ids: set[str] = set()
    for message in visible:
        if message.role is Role.ASSISTANT:
            call_ids.update(c.id for c in message.tool_calls)

    result_ids = {
        m.tool_call_id for m in visible if m.role is Role.TOOL and m.tool_call_id is not None
    }

    rendered: list[dict[str, Any]] = []
    if system:
        rendered.append({"role": Role.SYSTEM.value, "content": system})

    for message in visible:
        if message.role is Role.TOOL and message.tool_call_id not in call_ids:
            continue  # result with no surviving call
        if message.role is Role.ASSISTANT and message.tool_calls:
            answered = [c for c in message.tool_calls if c.id in result_ids]
            if not answered:
                # No results survived; keep any text but drop the dangling calls.
                if message.content.strip():
                    rendered.append({"role": Role.ASSISTANT.value, "content": message.content})
                continue
            if len(answered) != len(message.tool_calls):
                trimmed = Message(
                    role=message.role, content=message.content, tool_calls=answered
                )
                rendered.append(trimmed.to_openai())
                continue
        rendered.append(message.to_openai())

    return rendered
