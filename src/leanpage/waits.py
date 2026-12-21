"""Temporary event listeners for explicitly requested page waits, without new domains; the
one script here watches for a settled DOM."""

import asyncio
import math

from . import compat
from .errors import BrowserClosedError

SETTLE = 0.5
# Resolves once nothing is added, removed or rewritten in the document for QUIET ms.
# Attribute changes do not count: animations make them all the time.
_SETTLED = """new Promise(resolve => {
  let timer = 0;
  const quiet = () => { observer.disconnect(); resolve(true); };
  const observer = new MutationObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(quiet, QUIET);
  });
  observer.observe(document, {childList: true, subtree: true, characterData: true});
  timer = setTimeout(quiet, QUIET);
})"""


def settled(quiet: float) -> str:
    """The script that waits until the document has not changed for `quiet` seconds."""
    return _SETTLED.replace("QUIET", str(int(quiet * 1000)))


SETTLED = settled(SETTLE)


def _idle_options(idle_time: float, max_inflight: int) -> None:
    if not isinstance(idle_time, (int, float)) or not math.isfinite(idle_time) or idle_time <= 0:
        raise ValueError("idle_time must be a finite positive number of seconds")
    if isinstance(max_inflight, bool) or not isinstance(max_inflight, int) or max_inflight < 0:
        raise ValueError("max_inflight must be a non-negative integer")


class _EventWaiter:
    def __init__(self, page):
        page._check()
        self.page = page
        self.changed = asyncio.Event()
        self.removers = []
        self.reader = getattr(page._cdp, "_reader", None)
        self.reader_done = lambda _: self.changed.set()
        if self.reader is not None:
            self.reader.add_done_callback(self.reader_done)
        page._wait_events.add(self.changed)

    def on(self, method, callback):
        self.removers.append(self.page._cdp.on(method, callback, self.page.session_id))

    def check(self):
        self.page._check()
        if self.page._cdp._closed:
            raise BrowserClosedError("Chromium connection is closed")

    def close(self):
        if self.reader is not None:
            self.reader.remove_done_callback(self.reader_done)
        for remove in self.removers:
            remove()
        self.removers.clear()
        self.page._wait_events.discard(self.changed)


class NetworkIdle(_EventWaiter):
    """Only count requests observed after installation, in this target's CDP session."""

    def __init__(self, page, idle_time: float, max_inflight: int):
        _idle_options(idle_time, max_inflight)
        super().__init__(page)
        self.idle_time = idle_time
        self.max_inflight = max_inflight
        self.requests: set[str] = set()
        self.idle_since = asyncio.get_running_loop().time()
        self.on("Network.requestWillBeSent", self.request)
        self.on("Network.responseReceived", self.response)
        self.on("Network.loadingFinished", self.finished)
        self.on("Network.loadingFailed", self.finished)

    def request(self, event):
        # A redirect reuses requestId; a set prevents double-counting it.
        request_id = event["requestId"]
        if event.get("type") in {"WebSocket", "EventSource"}:
            self.requests.discard(request_id)
        else:
            self.requests.add(request_id)
        self.update()

    def response(self, event):
        if event.get("type") in {"WebSocket", "EventSource"}:
            self.requests.discard(event["requestId"])
            self.update()

    def finished(self, event):
        self.requests.discard(event["requestId"])
        self.update()

    def update(self):
        if len(self.requests) > self.max_inflight:
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = asyncio.get_running_loop().time()
        self.changed.set()

    async def wait(self):
        while True:
            self.changed.clear()
            self.check()
            delay = None
            if self.idle_since is not None:
                delay = self.idle_time - (asyncio.get_running_loop().time() - self.idle_since)
                if delay <= 0:
                    return
            if delay is None:
                await self.changed.wait()
            else:
                try:
                    async with compat.timeout(delay):
                        await self.changed.wait()
                except TimeoutError:
                    pass


class Navigation(_EventWaiter):
    """Observe a future main-frame navigation without consuming an old lifecycle event."""

    def __init__(self, page, wait_until: str, deadline: float):
        if wait_until not in {"domcontentloaded", "load", "commit", "networkidle", "settled"}:
            raise ValueError(
                "wait_until must be domcontentloaded, load, commit, networkidle or settled"
            )
        super().__init__(page)
        self.wait_until = wait_until
        self.deadline = deadline
        self.loader = None
        self.frame = None
        self.complete = False
        self.on("Page.frameNavigated", self.navigated)
        self.on("Page.lifecycleEvent", self.lifecycle)
        self.on("Page.navigatedWithinDocument", self.within_document)

    def navigated(self, event):
        if asyncio.get_running_loop().time() > self.deadline:
            return
        frame = event["frame"]
        if "parentId" not in frame:
            self.loader = frame.get("loaderId")
            self.frame = frame["id"]
            # A restored document is already loaded. Chromium does not send
            # DOMContentLoaded/load again when traversing the back-forward cache.
            restored = event.get("type") == "BackForwardCacheRestore"
            self.complete = self.wait_until == "commit" or restored
            self.changed.set()

    def within_document(self, event):
        if asyncio.get_running_loop().time() > self.deadline:
            return
        if event.get("frameId") == self.page._frame_id:
            self.complete = True
            self.page.url = event["url"]
            self.changed.set()

    def lifecycle(self, event):
        if asyncio.get_running_loop().time() > self.deadline:
            return
        expected = "load" if self.wait_until == "load" else "DOMContentLoaded"
        if (
            self.loader is not None
            and event.get("loaderId") == self.loader
            and event.get("frameId") == self.frame
            and event.get("name") == expected
        ):
            self.complete = True
            self.changed.set()

    async def wait(self):
        while True:
            self.changed.clear()
            self.check()
            if self.complete:
                return
            await self.changed.wait()
