"""JSON-RPC 2.0 over a newline-delimited stream, both directions.

Either side may send requests: the client prompts the agent, and the agent asks the
client for permission. Incoming requests are handled on their own tasks, so a prompt
that runs for minutes never blocks the permission answer it is waiting for.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from ramp.util.log import get_logger
from ramp.util.rpc import INTERNAL_ERROR, METHOD_NOT_FOUND, spawn_tracked

log = get_logger(__name__)

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
LINE_LIMIT = 16 * 1024 * 1024


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data




class Connection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter | Any) -> None:
        self.reader, self.writer = reader, writer
        self.requests: dict[str, Handler] = {}
        self.notifications: dict[str, Handler] = {}
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()

    async def send(self, message: dict[str, Any]) -> None:
        data = (json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, default=str) + "\n").encode()
        async with self._write_lock:
            self.writer.write(data)
            with contextlib.suppress(ConnectionError):
                await self.writer.drain()

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.send({"method": method, "params": params})

    async def request(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> Any:
        self._next += 1
        rid = self._next
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        await self.send({"id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(rid, None)

    async def serve(self) -> None:
        """Read until the stream ends. Pending requests fail when it does."""
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                if len(line) > LINE_LIMIT:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    await self.send({"id": None, "error": {"code": -32700, "message": "parse error"}})
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("the other side closed the connection"))
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if isinstance(method, str):
            params = message.get("params") or {}
            if "id" in message and message["id"] is not None:
                self._spawn(self._answer(message["id"], method, params))
            elif method in self.notifications:
                self._spawn(self._quiet(self.notifications[method], params))
            return
        rid = message.get("id")
        future = self._pending.get(rid) if isinstance(rid, int) else None
        if future is None or future.done():
            return
        if "error" in message:
            error = message["error"] or {}
            future.set_exception(RpcError(int(error.get("code", INTERNAL_ERROR)), str(error.get("message", ""))))
        else:
            future.set_result(message.get("result"))

    async def _answer(self, rid: Any, method: str, params: dict[str, Any]) -> None:
        handler = self.requests.get(method)
        if handler is None:
            await self.send({"id": rid, "error": {"code": METHOD_NOT_FOUND, "message": f"no method {method}"}})
            return
        try:
            result = await handler(params)
        except RpcError as exc:
            await self.send({"id": rid, "error": {"code": exc.code, "message": exc.message, "data": exc.data}})
        except Exception as exc:
            log.exception("%s failed", method)
            await self.send({"id": rid, "error": {"code": INTERNAL_ERROR, "message": f"{type(exc).__name__}: {exc}"}})
        else:
            await self.send({"id": rid, "result": result})

    async def _quiet(self, handler: Handler, params: dict[str, Any]) -> None:
        try:
            await handler(params)
        except Exception:
            log.exception("notification handler failed")

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        spawn_tracked(self._tasks, coroutine)


__all__ = ["Connection", "RpcError"]
