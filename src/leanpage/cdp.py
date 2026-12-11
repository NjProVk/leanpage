import asyncio
import contextlib
import inspect
import itertools
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import Any

from . import compat
from .errors import BrowserClosedError, ProtocolError

log = logging.getLogger(__name__)


def _closed(error: BaseException) -> bool:
    """Whether the error is the connection closing under a send."""
    from websockets.exceptions import ConnectionClosed  # Loaded by now: a connection exists.

    return isinstance(error, ConnectionClosed)


# The largest message the connection takes. A larger one closes it, and with it every
# session's requests: bodies are read in parts (`read_stream`) to stay well below it.
MAX_MESSAGE = 256 * 1024 * 1024


_SESSION = ',"sessionId":"'


class CDP:
    """One multiplexed WebSocket, bounded command deadlines, flattened target sessions."""

    def __init__(self, websocket, timeout: float):
        self.websocket = websocket
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._listeners: dict[tuple, list[Callable]] = defaultdict(list)
        self._wanted: Counter = Counter()  # Event methods somebody listens for, in any session.
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self._reader = asyncio.create_task(self._read(), name="leanpage-cdp")

    @classmethod
    async def open(cls, url: str, timeout: float) -> "CDP":
        # Imported here, when a browser starts: websockets and what it pulls in take
        # longer to import than the rest of leanpage together.
        from websockets.asyncio.client import connect

        try:
            websocket = await connect(
                url,
                proxy=None,
                max_size=MAX_MESSAGE,
                open_timeout=timeout,
                close_timeout=2,
                compression=None,
            )
        except asyncio.TimeoutError as exc:  # On Python 3.10 not the built-in TimeoutError.
            raise TimeoutError(f"No DevTools connection within {timeout:g} s") from exc
        return cls(websocket, timeout)

    def on(self, method: str, callback: Callable, session: str | None = None) -> Callable:
        key = (session, method)
        self._listeners[key].append(callback)
        self._wanted[method] += 1

        def remove():
            listeners = self._listeners.get(key, [])
            if callback in listeners:
                listeners.remove(callback)
                self._wanted[method] -= 1
                if not self._wanted[method]:
                    del self._wanted[method]
            if not listeners:
                self._listeners.pop(key, None)

        return remove

    async def send(
        self,
        method: str,
        params: dict | None = None,
        session: str | None = None,
        timeout: float | None = None,
    ) -> dict:
        if self._closed:
            raise BrowserClosedError("Chromium connection is closed")
        message_id = next(self._ids)
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        future = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        try:
            async with compat.timeout(self.timeout if timeout is None else timeout):
                await self.websocket.send(json.dumps(message))
                reply = await future
            if "error" in reply:
                raise ProtocolError(method, reply["error"])
            return reply.get("result", {})
        except Exception as exc:
            if not _closed(exc):
                raise
            # send() can race the reader noticing a manually closed browser.
            self._closed = True
            raise BrowserClosedError("Chromium connection is closed") from exc
        finally:
            self._pending.pop(message_id, None)
            if not future.done():
                future.cancel()

    async def send_all(
        self,
        calls: list[tuple[str, dict | None]],
        session: str | None = None,
        timeout: float | None = None,
    ) -> list[dict]:
        """Several commands of one session, written one after another without waiting for
        a reply in between: Chromium runs a session's commands in the order they come. The
        replies, in the same order; the first error is raised once all have come."""
        if self._closed:
            raise BrowserClosedError("Chromium connection is closed")
        loop = asyncio.get_running_loop()
        sent: list[tuple[int, str, asyncio.Future]] = []
        try:
            async with compat.timeout(self.timeout if timeout is None else timeout):
                for method, params in calls:
                    message_id = next(self._ids)
                    message: dict[str, Any] = {
                        "id": message_id,
                        "method": method,
                        "params": params or {},
                    }
                    if session:
                        message["sessionId"] = session
                    future = loop.create_future()
                    self._pending[message_id] = future
                    sent.append((message_id, method, future))
                    await self.websocket.send(json.dumps(message))
                replies = [await future for _, _, future in sent]
            for (_, method, _), reply in zip(sent, replies, strict=True):
                if "error" in reply:
                    raise ProtocolError(method, reply["error"])
            return [reply.get("result", {}) for reply in replies]
        except Exception as exc:
            if not _closed(exc):
                raise
            self._closed = True
            raise BrowserClosedError("Chromium connection is closed") from exc
        finally:
            for message_id, _, future in sent:
                self._pending.pop(message_id, None)
                if not future.done():
                    future.cancel()

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.warning("CDP event handler failed: %s", type(task.exception()).__name__)

    async def _read(self) -> None:
        try:
            async for raw in self.websocket:
                # Chromium writes events as {"method":"Domain.event",...}. One nobody listens
                # for is dropped unparsed: a page can send hundreds of them, network events
                # above all, and parsing each would cost more than everything else here.
                if isinstance(raw, str) and raw.startswith('{"method":"'):
                    method = raw[11 : raw.find('"', 11)]
                    if method not in self._wanted:
                        continue
                    # Chromium appends the target's session last: ...,"sessionId":"ID"}. An
                    # event of a tab nobody listens to is dropped unparsed too, as when one
                    # page waits for responses while other tabs load whole sites.
                    if raw.endswith('"}'):
                        mark = raw.rfind(_SESSION, len(method) + 11)
                        if mark > 0:
                            session = raw[mark + len(_SESSION) : -2]
                            if '"' not in session and (session, method) not in self._listeners:
                                continue
                message = json.loads(raw)
                if "id" in message:
                    future = self._pending.get(message["id"])
                    if future and not future.done():
                        future.set_result(message)
                    continue
                key = (message.get("sessionId"), message.get("method"))
                for callback in tuple(self._listeners.get(key, ())):
                    try:
                        result = callback(message.get("params", {}))
                        if inspect.isawaitable(result):
                            task = asyncio.create_task(result)
                            self._tasks.add(task)
                            task.add_done_callback(self._task_done)
                    except Exception as exc:
                        log.warning("CDP event callback failed: %s", type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Chromium transport ended: %s", type(exc).__name__)
        finally:
            self._closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BrowserClosedError("Chromium disconnected"))

    async def close(self) -> None:
        self._closed = True
        try:
            async with compat.timeout(2.5):
                await self.websocket.close()
        finally:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._listeners.clear()
            self._wanted.clear()
