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

import httpx

from ramp.agent.loop import AgentLoop
from ramp.session import events as ev
from ramp.session.actor import SessionActor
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


class ScriptedProvider:
    """Serves a queue of prepared SSE bodies, recording each request."""

    def __init__(self, *bodies: bytes) -> None:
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
        return httpx.Response(200, content=body)

    @property
    def turns(self) -> int:
        return len(self.requests)

    def tools_offered(self, index: int = 0) -> list[str]:
        tools = self.requests[index].get("tools") or []
        return [t["function"]["name"] for t in tools]


async def run_turn(
    store: SessionStore, loop: AgentLoop, prompt: str, session_id: str = "s1"
) -> list:
    """Run one turn through a real actor and collect its events.

    ``session_id`` is a parameter because a test that runs two turns against one store
    otherwise trips the sessions.id unique constraint -- which reads as a mysterious
    IntegrityError rather than "you asked for the same session twice".
    """
    session = await store.create_session(session_id=session_id)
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
