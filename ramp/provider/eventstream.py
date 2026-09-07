"""The AWS event-stream binary framing (`application/vnd.amazon.eventstream`).

Each message is a prelude -- total length, headers length, a CRC over those eight
bytes -- then headers, the payload, and a CRC over everything before it. A header is
a length-prefixed name, a type byte and a typed value; Bedrock only ever sends type 7
(a length-prefixed string) for `:event-type`, `:content-type` and `:message-type`,
and the other types are decoded only far enough to skip. Both CRCs are checked: a
frame that does not verify is a corrupt stream, not a message to guess at.

Transport-free, like `parse_sse`: an async iterator of byte chunks in, decoded
messages out, so a recorded body proves the decoder.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from ramp.error.types import LLMError, LLMErrorKind

_PRELUDE = struct.Struct(">IIi")
_CRC = struct.Struct(">i")


@dataclass(slots=True)
class EventMessage:
    headers: dict[str, str] = field(default_factory=dict)
    payload: bytes = b""

    @property
    def event_type(self) -> str:
        return self.headers.get(":event-type", "")

    @property
    def message_type(self) -> str:
        return self.headers.get(":message-type", "")

    @property
    def exception_type(self) -> str:
        return self.headers.get(":exception-type", "")


async def decode_events(chunks: AsyncIterator[bytes]) -> AsyncIterator[EventMessage]:
    """Frames from a chunk stream, whatever the chunk boundaries."""
    buffer = bytearray()
    async for chunk in chunks:
        buffer.extend(chunk)
        while True:
            message, consumed = _decode_one(bytes(buffer))
            if message is None:
                break
            del buffer[:consumed]
            yield message
    if buffer:
        raise LLMError(
            LLMErrorKind.NETWORK,
            f"event stream ended inside a frame ({len(buffer)} bytes short)",
        )


def _decode_one(data: bytes) -> tuple[EventMessage | None, int]:
    if len(data) < _PRELUDE.size:
        return None, 0
    total, headers_len, prelude_crc = _PRELUDE.unpack_from(data)
    if _crc(data[:8]) != prelude_crc:
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "event stream prelude CRC mismatch")
    if total < _PRELUDE.size + headers_len + _CRC.size:
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "event stream frame length is impossible")
    if len(data) < total:
        return None, 0
    (message_crc,) = _CRC.unpack_from(data, total - _CRC.size)
    if _crc(data[: total - _CRC.size]) != message_crc:
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "event stream message CRC mismatch")
    headers = _headers(data[_PRELUDE.size : _PRELUDE.size + headers_len])
    payload = data[_PRELUDE.size + headers_len : total - _CRC.size]
    return EventMessage(headers=headers, payload=payload), total


def _crc(data: bytes) -> int:
    value = zlib.crc32(data) & 0xFFFFFFFF
    return value - (1 << 32) if value >= 1 << 31 else value


#: Header value type -> fixed width, for the types that have one.
_FIXED = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}


def _headers(data: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    pos = 0
    while pos < len(data):
        name_len = data[pos]
        pos += 1
        name = data[pos : pos + name_len].decode("utf-8", "replace")
        pos += name_len
        kind = data[pos]
        pos += 1
        if kind in (6, 7):
            (length,) = struct.unpack_from(">H", data, pos)
            pos += 2
            value = data[pos : pos + length]
            pos += length
            if kind == 7:
                out[name] = value.decode("utf-8", "replace")
        elif kind in _FIXED:
            pos += _FIXED[kind]
        else:
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE, f"event stream header type {kind} is unknown"
            )
    return out
