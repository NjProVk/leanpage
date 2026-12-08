"""Bounded interaction with visible Cloudflare Turnstile checkboxes."""

import asyncio
import contextlib
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from . import compat
from .errors import BrowserClosedError, NavigationError, ProtocolError


@dataclass(frozen=True)
class ChallengeStatus:
    state: str = "disabled"
    detected: bool = False
    clicks: int = 0
    reloads: int = 0
    error: str | None = None


def _nodes(node):
    yield node
    for key in ("children", "shadowRoots"):
        for child in node.get(key, ()):
            yield from _nodes(child)
    if document := node.get("contentDocument"):
        yield from _nodes(document)


def _attributes(node):
    values = node.get("attributes", ())
    return dict(zip(values[::2], values[1::2], strict=True))


def _is_turnstile(url):
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "challenges.cloudflare.com"
        and parsed.path.startswith("/cdn-cgi/challenge-platform/")
    )


_ELEMENT_STATE = """function() {
 const view=this.ownerDocument.defaultView;
 const r=this.getBoundingClientRect(), s=view.getComputedStyle(this);
 const painted=e=>!e.checkVisibility ||
   e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
 const visibleControl=painted(this) || (this.type==='checkbox' &&
   [...(this.labels||[])].some(label=>painted(label)));
 return {x:r.x+r.width/2, y:r.y+r.height/2,
   width:view.innerWidth, height:view.innerHeight,
   checked:!!this.checked, disabled:!!this.disabled,
   visible:r.width>0 && r.height>0 && s.visibility==='visible' && s.display!=='none' &&
     visibleControl};
}"""


class Turnstile:
    def __init__(self, page, timeout):
        self.page = page
        self.cdp = page._cdp
        self.timeout = timeout
        self.status = ChallengeStatus("idle")
        self._sessions = {}
        self._attempts = {}
        self._deadline = None
        self._clear_since = None
        self._frames = {}
        self._interstitial = False
        self._document_ready = False
        self._has_document = False
        self._active = False
        self._suspended = False
        self._wake = asyncio.Event()
        self._finished = asyncio.Event()
        self._finished.set()
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run(), name="leanpage-turnstile")
        for event in ("Page.frameAttached", "Page.frameStoppedLoading"):
            page._on(event, lambda _: self._wake.set())
        page._on("Page.frameNavigated", self._navigated)
        page._on("Page.frameDetached", self._detached)
        page._on("Page.frameRequestedNavigation", self._requested)
        page._on("Page.frameStartedNavigating", self._requested)
        page._on("Page.lifecycleEvent", self._lifecycle)
        page._on("Network.requestWillBeSent", self._request)
        page._on("Network.responseReceived", self._response)

    def _activate(self):
        if self._suspended:
            return
        self._active = True
        self._finished.clear()
        self.status = replace(self.status, detected=True, state="waiting")
        if self._deadline is None:
            self._deadline = time.monotonic() + self.timeout
        self._wake.set()

    def _requested(self, event):
        if _is_turnstile(event.get("url", "")):
            self._frames.setdefault(event["frameId"], None)
            self._activate()

    def _request(self, event):
        if event.get("type") == "Document":
            if event.get("frameId") == self.page._frame_id:
                self._document_ready = False
                self._clear_since = None
            self._requested({**event, "url": event["request"]["url"]})

    def _response(self, event):
        if event.get("type") != "Document":
            return
        response = event["response"]
        if _is_turnstile(response["url"]):
            # Give an automatically completing widget time to finish naturally.
            self._frames[event["frameId"]] = time.monotonic()
            self._activate()
        elif event.get("frameId") == self.page._frame_id:
            headers = {k.lower(): str(v).lower() for k, v in response.get("headers", {}).items()}
            self._interstitial = headers.get("cf-mitigated") == "challenge"
            if self._interstitial:
                self._activate()
            self._wake.set()

    def _lifecycle(self, event):
        if event.get("frameId") == self.page._frame_id and event["name"] == "DOMContentLoaded":
            self._document_ready = True
            self._wake.set()

    def _detached(self, event):
        if event.get("reason") != "swap":
            self._frames.pop(event["frameId"], None)
            self._wake.set()

    def _navigated(self, event):
        if "parentId" not in event["frame"]:
            self._document_ready = False
            self._frames.clear()
            self._clear_since = None
            if self._has_document and self.status.detected and self._active:
                self.status = replace(self.status, reloads=self.status.reloads + 1)
            self._has_document = True
        elif not _is_turnstile(event["frame"].get("url", "")):
            self._frames.pop(event["frame"]["id"], None)
        self._wake.set()

    async def begin_navigation(self):
        async with self._lock:
            self.status = ChallengeStatus("idle")
            self._deadline = None
            self._clear_since = None
            self._frames.clear()
            self._interstitial = False
            self._document_ready = False
            self._has_document = False
            self._attempts.clear()
            self._active = False
            self._suspended = False
            self._finished.set()

    def pause(self):
        self._suspended = True
        self._active = False
        self._finished.set()

    async def wait(self, timeout=None, *, raise_on_timeout=False):
        """Return after a currently present challenge clears; idle pages return immediately."""
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")
        try:
            async with compat.timeout(self.timeout if timeout is None else timeout):
                await self._refresh()
                self._wake.set()
                await self._finished.wait()
        except TimeoutError:
            self.expire()
        if self.status.state == "timeout" and raise_on_timeout:
            raise NavigationError(
                "Cloudflare Turnstile did not clear before the deadline; the page remains open"
            ) from None
        return self.status

    def expire(self):
        self.status = replace(self.status, state="timeout")
        self.pause()

    async def _run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            await self._refresh()
            if self._active:
                # Poll only while a recognized challenge is present, never on idle pages.
                try:
                    async with compat.timeout(0.5):
                        await self._wake.wait()
                except TimeoutError:
                    self._wake.set()

    async def _refresh(self):
        async with self._lock:
            if self._suspended:
                return
            try:
                async with compat.timeout(3):
                    await self._scan()
            except (ProtocolError, BrowserClosedError, TimeoutError) as exc:
                # Frames/documents can disappear between discovery and geometry lookup.
                self.status = replace(self.status, error=str(exc)[:240])
            if self._active and self._deadline is not None and time.monotonic() >= self._deadline:
                self.expire()

    async def _state(self, backend_id, session):
        result = await self.cdp.send("DOM.resolveNode", {"backendNodeId": backend_id}, session)
        obj = result["object"]["objectId"]
        try:
            reply = await self.cdp.send(
                "Runtime.callFunctionOn",
                {"objectId": obj, "functionDeclaration": _ELEMENT_STATE, "returnByValue": True},
                session,
            )
            return reply.get("result", {}).get("value", {})
        finally:
            with contextlib.suppress(Exception):
                await self.cdp.send("Runtime.releaseObject", {"objectId": obj}, session, timeout=1)

    async def _scan(self):
        page = self.page
        # Ordinary pages and naturally completing challenges require no page JS,
        # DOM domain subscription or extra target session from this controller.
        ready_frames = [stamp for stamp in self._frames.values() if stamp is not None]
        may_inspect = ready_frames and time.monotonic() - min(ready_frames) >= 3
        if self._interstitial and not may_inspect:
            return
        if self._frames and not may_inspect:
            return
        if self._suspended:
            return
        frames = []
        response = False
        if may_inspect:
            document = await page.send("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=2)
            nodes = list(_nodes(document["root"]))
            frames = [
                node
                for node in nodes
                if node.get("nodeName") == "IFRAME"
                and _is_turnstile(_attributes(node).get("src", ""))
            ]
            # The standard response control is hidden: its value property reflects
            # the value attribute. Read the protocol DOM, without invoking page JS.
            responses = [
                _attributes(node)
                for node in nodes
                if node.get("nodeName") == "INPUT"
                and _attributes(node).get("name") == "cf-turnstile-response"
            ]
            response = bool(responses) and all(
                attrs.get("type", "").lower() == "hidden" and attrs.get("value")
                for attrs in responses
            )
        live = {node.get("frameId") for node in frames}
        for frame_id in tuple(self._sessions):
            if frame_id not in live:
                session = self._sessions.pop(frame_id)
                with contextlib.suppress(Exception):
                    await self.cdp.send(
                        "Target.detachFromTarget", {"sessionId": session}, timeout=1
                    )
        if response or (not self._frames and not self._interstitial):
            if self.status.detected and not response:
                # Reloads briefly expose an empty document without challenge
                # markers. Require a ready, stable document before declaring clear.
                if not self._document_ready:
                    self._clear_since = None
                    return
                if self._clear_since is None:
                    self._clear_since = time.monotonic()
                if time.monotonic() - self._clear_since < 0.75:
                    return
            self._active = False
            self.status = replace(self.status, state="cleared" if self.status.detected else "idle")
            self._finished.set()
            return
        if self.status.state == "timeout":
            return
        self._clear_since = None
        self._active = True
        self._finished.clear()
        self.status = replace(self.status, detected=True, state="waiting")
        if time.monotonic() >= self._deadline or self.status.clicks >= 3:
            return
        for owner in frames:
            frame_id = owner.get("frameId")
            if not frame_id or not (await self._state(owner["backendNodeId"], page.session_id)).get(
                "visible"
            ):
                continue
            if "contentDocument" in owner:
                session = page.session_id
                root = owner["contentDocument"]
            else:
                if frame_id not in self._sessions:
                    # Chromium exposes existing OOPIF targets to this connection
                    # when queried; DOM discovery alone does not expose targets.
                    targets = (await self.cdp.send("Target.getTargets", timeout=2))["targetInfos"]
                    if not any(
                        target["targetId"] == frame_id and target["type"] == "iframe"
                        for target in targets
                    ):
                        continue
                    attached = await self.cdp.send(
                        "Target.attachToTarget", {"targetId": frame_id, "flatten": True}, timeout=2
                    )
                    self._sessions[frame_id] = attached["sessionId"]
                session = self._sessions[frame_id]
                root = (
                    await self.cdp.send(
                        "DOM.getDocument", {"depth": -1, "pierce": True}, session, timeout=2
                    )
                )["root"]
            for node in _nodes(root):
                if (
                    node.get("nodeName") != "INPUT"
                    or _attributes(node).get("type", "").lower() != "checkbox"
                ):
                    continue
                key = (frame_id, node["backendNodeId"])
                if key in self._attempts:
                    continue  # One click per actual checkbox; at most three per navigation.
                box = await self._state(node["backendNodeId"], session)
                if not box.get("visible") or box.get("checked") or box.get("disabled"):
                    continue
                await page.send(
                    "DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner["backendNodeId"]}
                )
                # Scroll layout can finish before the compositor's OOPIF hit regions.
                await page.evaluate(
                    "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))",
                    timeout=1,
                )
                quad = (
                    await page.send("DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]})
                )["model"]["content"]
                u, v = box["x"] / box["width"], box["y"] / box["height"]
                if not 0 < u < 1 or not 0 < v < 1:
                    continue
                x = quad[0] + u * (quad[2] - quad[0]) + v * (quad[6] - quad[0])
                y = quad[1] + u * (quad[3] - quad[1]) + v * (quad[7] - quad[1])
                viewport = (await page.send("Page.getLayoutMetrics"))["cssVisualViewport"]
                if not 0 <= x < viewport["clientWidth"] or not 0 <= y < viewport["clientHeight"]:
                    continue
                hit = await page.send(
                    "DOM.getNodeForLocation",
                    {
                        "x": round(x + viewport["pageX"]),
                        "y": round(y + viewport["pageY"]),
                        "includeUserAgentShadowDOM": True,
                    },
                )
                if (
                    hit.get("frameId") != frame_id
                    and hit.get("backendNodeId") != owner["backendNodeId"]
                ):
                    continue  # An overlay or a clipped iframe must not receive an unrelated click.
                if self._suspended or time.monotonic() >= self._deadline:
                    return
                for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                    await page.send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": kind,
                            "x": x,
                            "y": y,
                            **({"button": "left", "clickCount": 1} if kind != "mouseMoved" else {}),
                        },
                    )
                self._attempts[key] = True
                self.status = replace(
                    self.status, state="clicked", clicks=self.status.clicks + 1, error=None
                )
                return

    async def close(self):
        self.pause()
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        sessions, self._sessions = tuple(self._sessions.values()), {}
        await asyncio.gather(
            *(
                self.cdp.send("Target.detachFromTarget", {"sessionId": session}, timeout=1)
                for session in sessions
            ),
            return_exceptions=True,
        )
