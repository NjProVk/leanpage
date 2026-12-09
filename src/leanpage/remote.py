"""A Chromium that runs elsewhere: Browserless, Steel, a Chrome in the next container.

leanpage connects to its DevTools address and works in browser contexts of its own there.
It starts, restarts, measures and stops no browser: closing a session closes its contexts
and its connection, and the browser goes on running for whoever else uses it.
"""

import asyncio
import json
import re
import ssl
from urllib.parse import urlsplit

from . import compat
from .cdp import CDP
from .chromium import Chromium
from .errors import LeanpageError
from .workers import Workers


async def websocket_address(url: str, timeout: float) -> str:
    """The DevTools WebSocket of a browser: a ws(s):// address as it is, or the one an
    http(s)://host:port address reports at /json/version."""
    parts = urlsplit(url)
    if parts.scheme in ("ws", "wss"):
        return url
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("browser_url takes ws://, wss://, http:// or https:// addresses")
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                parts.hostname, port, ssl=ssl.create_default_context() if secure else None
            ),
            timeout,
        )
    except (OSError, asyncio.TimeoutError) as error:
        raise LeanpageError(f"No browser answers at {parts.hostname}:{port}: {error}") from None
    try:
        host = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
        writer.write(
            f"GET /json/version HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
        )
        async with compat.timeout(timeout):
            head = await reader.readuntil(b"\r\n\r\n")
            # Chromium keeps the connection open whatever the request says: read what the
            # length says, not until it closes.
            length = re.search(rb"(?im)^content-length:\s*(\d+)", head)
            body = await (reader.readexactly(int(length[1])) if length else reader.read())
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError) as error:
        raise LeanpageError(f"{url} gave no DevTools address: {error!r}") from None
    finally:
        writer.close()
    try:
        found = json.loads(body)["webSocketDebuggerUrl"]
    except (ValueError, KeyError, TypeError):
        status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        raise LeanpageError(f"{url} gave no DevTools address ({status})") from None
    # A browser behind a port mapping names its own host and port; ours is the one to use.
    inner = urlsplit(found)
    scheme = "wss" if secure else "ws"
    return f"{scheme}://{parts.netloc}{inner.path}" + (f"?{inner.query}" if inner.query else "")


class RemoteChromium(Chromium):
    """A Chromium elsewhere, used through its DevTools address (see the module)."""

    def __init__(self, url: str, timeout: float = 30.0):
        super().__init__(timeout=timeout)
        self.url = url
        self._binary = url  # What the User-Agent probe remembers it by.

    async def start(self) -> CDP:
        self.cdp = await CDP.open(await websocket_address(self.url, self.timeout), self.timeout)
        self.workers = Workers(self.cdp)
        return self.cdp

    async def _close(self) -> None:
        try:
            if self.workers:
                await self.workers.close()
        except Exception:
            pass  # The connection may be gone already: nothing of ours is left over it.
        self.workers = None
        if self.cdp:
            await self.cdp.close()  # Its browser contexts go with the connection.
            self.cdp = None

    def memory(self) -> int | None:
        return None  # Not this machine's processes.

    def kill(self) -> None:
        self.cdp = None  # Nothing to kill here; the connection ends with the process.
        self.workers = None
