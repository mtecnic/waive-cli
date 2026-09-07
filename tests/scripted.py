"""A provider that serves recorded SSE **bytes**.

This is the seam ARCH.md requires and the previous implementation got wrong: its fake
sat *above* the SSE parser and yielded ready-made chunk objects, which is how three
parser bugs shipped. Everything here goes through httpx.MockTransport, so a turn built
with these helpers exercises the real endpoint code, the real parser and the real delta
assembler.

Shared rather than local to one test file because more than one module now needs to
drive a whole turn -- see ``tests/test_vision.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

import httpx

from ramp.agent.loop import AgentLoop
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.message import Message
from ramp.session.store import SessionStore


def chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "model": "test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def text_turn(text: str) -> bytes:
    return (
        chunk({"role": "assistant", "content": ""})
        + chunk({"content": text})
        + chunk({}, finish="stop")
        + "data: [DONE]\n\n"
    ).encode()


def tool_turn(*calls: tuple[str, str, dict]) -> bytes:
    """Build a turn whose arguments arrive fragmented, as a real server sends them."""
    body = chunk({"role": "assistant", "content": ""})
    for index, (call_id, name, arguments) in enumerate(calls):
        body += chunk(
            {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                             "function": {"name": name}}]}
        )
        encoded = json.dumps(arguments)
        midpoint = max(1, len(encoded) // 2)
        for fragment in (encoded[:midpoint], encoded[midpoint:]):
            body += chunk(
                {"tool_calls": [{"index": index, "function": {"arguments": fragment}}]}
            )
    body += chunk({}, finish="tool_calls") + "data: [DONE]\n\n"
    return body.encode()


def refusal(status: int, body: str = "", **headers: str) -> httpx.Response:
    """A non-200 answer a scripted provider can serve, headers included."""
    return httpx.Response(status, content=body.encode(), headers=headers)


#: vLLM's real phrasing for a prompt that does not fit.
OVERFLOW_400 = refusal(
    400,
    '{"object":"error","message":"This model\'s maximum context length is 100000 tokens. '
    "However, you requested 100120 tokens (96120 in the messages, 4000 in the completion). "
    'Please reduce the length of the messages or completion.","type":"BadRequestError"}',
)


def in_stream_error(message: str, *, after_text: str = "") -> bytes:
    """An SSE body that opens normally and then carries an error envelope, the way
    a server that has already answered 200 reports a failure."""
    body = chunk({"role": "assistant", "content": ""})
    if after_text:
        body += chunk({"content": after_text})
    body += "data: " + json.dumps({"error": {"message": message}}) + "\n\n"
    return body.encode()


class ScriptedProvider:
    """Serves a queue of prepared SSE bodies -- or whole responses -- recording each
    request."""

    def __init__(self, *bodies: bytes | httpx.Response) -> None:
        self.bodies = list(bodies)
        self.requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "test", "max_model_len": 100000}]}
            )
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 100})

        self.requests.append(json.loads(request.content))
        body = self.bodies.pop(0) if self.bodies else text_turn("done")
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, content=body)

    @property
    def turns(self) -> int:
        return len(self.requests)

    def tools_offered(self, index: int = 0) -> list[str]:
        tools = self.requests[index].get("tools") or []
        return [t["function"]["name"] for t in tools]


async def run_turn(
    store: SessionStore,
    loop: AgentLoop,
    prompt: str,
    session_id: str = "s1",
    seed: Sequence[Message] = (),
) -> list:
    """Run one turn through a real actor and collect its events.

    ``session_id`` is a parameter because a test that runs two turns against one store
    otherwise trips the sessions.id unique constraint -- which reads as a mysterious
    IntegrityError rather than "you asked for the same session twice". ``seed`` is
    history added before the prompt, for tests that need compaction or trimming to
    have something to work with.
    """
    session = await store.create_session(session_id=session_id)
    for message in seed:
        await store.add_message(session.id, message)
    collected: list = []

    actor = SessionActor(session.id, loop.run_turn)
    actor.start()

    async def drain() -> None:
        async for event in actor.events():
            collected.append(event)
            if isinstance(event, (ev.TurnComplete, ev.TurnCancelled, ev.ErrorEvent)):
                break

    task = asyncio.create_task(drain())
    await actor.prompt(prompt)
    await asyncio.wait_for(task, timeout=30)
    await actor.stop()
    return collected


async def until(
    condition: Callable[[], bool], *, timeout: float = 10.0, poll: float = 0.01
) -> None:
    """Wait for ``condition``, or fail saying it never held.

    Sleeping for a fixed duration and hoping enough happened is the commonest way a
    suite becomes untrustworthy: the number is tuned on an idle machine and the test
    fails on a busy one, so a real failure and a loaded CI box look identical. Waiting
    on the condition itself is both deterministic and faster -- it returns as soon as
    the thing is true rather than always paying the worst case.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(poll)
    raise AssertionError(f"condition never held within {timeout}s")
