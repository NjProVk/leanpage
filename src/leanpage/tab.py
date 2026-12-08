"""A browser tab that serves one page load at a time, and is then reused for the next."""

import asyncio
import base64
import contextlib
import functools
import json
import re
from dataclasses import dataclass

from .engine import create
from .errors import (
    BrowserClosedError,
    JavaScriptError,
    LeanpageError,
    NavigationError,
    ProtocolError,
    ProxyError,
)
from .proxy import Proxy

LIFECYCLE = {
    "commit": None,
    "domcontentloaded": "DOMContentLoaded",
    "load": "load",
    "networkidle": "networkIdle",
}
BLOCKABLE = frozenset({"Image", "Media", "Font", "Stylesheet", "Script", "Other"})
_REDIRECTS = {301, 302, 303, 307, 308}
_PROXY_FAILURES = ("ERR_PROXY", "ERR_TUNNEL", "ERR_SOCKS", "ERR_NO_SUPPORTED_PROXIES")
# A response arrived, but there is no document to show: 204, a download, an empty error page.
_BODYLESS = {"net::ERR_ABORTED", "net::ERR_HTTP_RESPONSE_CODE_FAILURE"}

# Chromium wraps JSON and plain text in <pre>, and XML in a viewer that keeps the source.
_SNAPSHOT = """(() => {
  const d = document, type = d.contentType || '';
  const xml = d.getElementById('webkit-xml-viewer-source-xml');
  let text;
  if (xml) text = xml.innerHTML;
  else if (!/html|xml/.test(type))
    text = (d.querySelector('pre') || d.body || d.documentElement || {}).textContent || '';
  else text = (d.doctype ? new XMLSerializer().serializeToString(d.doctype) + '\\n' : '')
    + (d.documentElement ? d.documentElement.outerHTML : '');
  return {url: location.href, text};
})()"""


def fold(*sources) -> dict[str, tuple[str, str]]:
    """Merge header mappings case-insensitively; later sources win."""
    merged: dict[str, tuple[str, str]] = {}
    for source in sources:
        for name, value in (source or {}).items():
            merged[name.lower()] = (name, str(value))
    return merged


def _vanished(error: Exception) -> bool:
    """Chromium dropped a paused request before we answered it, as it does when a navigation
    supersedes that request. There is nothing left to decide, and nothing went wrong."""
    return isinstance(error, ProtocolError) and "InterceptionId" in str(error)


@functools.lru_cache(maxsize=64)
def _url_matcher(patterns: tuple[str, ...]):
    """One regular expression for a set of DevTools URL patterns (`*` and `?` wildcards)."""
    if not patterns:
        return None
    translated = (
        "".join(
            ".*" if char == "*" else "." if char == "?" else re.escape(char) for char in pattern
        )
        for pattern in patterns
    )
    return re.compile("(?:" + "|".join(translated) + ")", re.DOTALL)


@dataclass(frozen=True)
class Plan:
    """Everything one attempt needs. The same plan is reused when a request is retried."""

    method: str
    url: str
    headers: dict  # Folded: lower-case name -> (name as given, value).
    body: bytes | None
    referer: str | None
    verify: bool
    timeout: float
    mode: str  # "full", "fast" or "raw"
    wait_until: str
    wait_for: str | None
    blocked: frozenset
    block_urls: tuple[str, ...]
    viewport: tuple[int, int] | None
    evaluate: str | None
    screenshot: str | None  # "viewport" or "full"
    pdf: bool


class Tab:
    """One tab of one browser context.

    Starting a tab means starting a renderer process, which is most of what a page load
    costs here. So a tab is not closed after its request: it is emptied and kept for the next
    request of the same context. Settings that a request needs are applied as differences
    from what the tab already has.
    """

    def __init__(self, cdp, context: str, proxy: Proxy | None, owner=None):
        self.cdp = cdp
        self.context = context
        self.proxy = proxy
        self.owner = owner  # The session; a tab is not kept for a session that has closed.
        self.key = (id(owner), proxy)  # Whose requests this tab can serve.
        self.target = ""
        self.session = ""
        self.frame = ""
        self.closed = False
        self.dirty = False  # Left about:blank; must be emptied before it is reused.
        self.idle_since = 0.0
        self.changed = asyncio.Event()
        self._applied: dict = {}  # Settings in force on this target.
        self._removers: list = []
        self._begin(None)

    def _begin(self, plan: Plan | None) -> None:
        """Forget the previous request."""
        self.plan = plan
        self.headers = dict(plan.headers) if plan else {}
        self.agent = self.headers.pop("user-agent", None)
        # CDP calls must outlast the request budget, not preempt it.
        self.timeout = (plan.timeout if plan else 30.0) + 5
        self.ours: str | None = None  # Loader of the navigation we started.
        self.commits: list[str] = []  # Top-level documents committed during this request.
        self.loader: str | None = None  # The document to wait for: ours, or one that replaced it.
        self.reached: dict[str | None, set[str]] = {}
        self.status = 0
        self.response_headers: dict[str, str] = {}
        self.final_url: str | None = None
        self.body: bytes | None = None
        self.first = True  # The request we were asked to send has not left yet.
        self.answered = False  # Its final, non-redirect response has arrived.
        self.committed = False
        self.bodyless = False
        self.failure: Exception | None = None
        self._challenged: set[str] = set()

    @property
    def reusable(self) -> bool:
        return not (self.closed or self.failure or self.cdp._closed)

    async def _send(self, method: str, params: dict | None = None, timeout=None) -> dict:
        return await self.cdp.send(method, params, self.session, timeout=timeout or self.timeout)

    def abort(self, failure: Exception) -> None:
        if self.failure is None:
            self.failure = failure
        self.changed.set()

    def _alive(self) -> None:
        if self.failure:
            raise self.failure
        if self.cdp._closed:
            raise BrowserClosedError("Chromium exited during the request")

    def _wake(self, *_) -> None:
        self.changed.set()

    async def create(self) -> None:
        cdp = self.cdp
        created = await create(
            cdp,
            "Target.createTarget",
            {"url": "about:blank", "browserContextId": self.context},
            lambda result: ("Target.closeTarget", {"targetId": result["targetId"]}),
        )
        self.target = self.frame = created["targetId"]  # A page's main frame shares its id.
        attached = await cdp.send(
            "Target.attachToTarget", {"targetId": self.target, "flatten": True}
        )
        self.session = session = attached["sessionId"]
        for method, callback in (
            ("Page.lifecycleEvent", self._lifecycle),
            ("Page.frameNavigated", self._navigated),
            ("Page.javascriptDialogOpening", self._dialog),
            ("Fetch.requestPaused", self._paused),
            ("Fetch.authRequired", self._auth_required),
            ("Inspector.targetCrashed", self._crashed),
        ):
            self._removers.append(cdp.on(method, callback, session))
        cdp._reader.add_done_callback(self._wake)
        self._removers.append(lambda: cdp._reader.remove_done_callback(self._wake))

    def _patterns(self) -> list[dict]:
        # The network stream (Network.enable) is never subscribed. Only document requests
        # stop here: at the response for status and headers, and at the request when there
        # is something to add or a proxy to authenticate. Chromium caches the credentials
        # per context, so scripts, XHR and later requests go straight through.
        plan = self.plan
        document = {"urlPattern": "*", "resourceType": "Document"}
        patterns = [document | {"requestStage": "Response"}]
        auth = self.proxy is not None and self.proxy.username is not None
        if auth or self.headers or plan.method != "GET":
            patterns.append(document | {"requestStage": "Request"})
        if plan.mode != "raw":  # A raw fetch never gets as far as subresources.
            patterns += [
                {"urlPattern": "*", "resourceType": kind, "requestStage": "Request"}
                for kind in sorted(plan.blocked)
            ]
            patterns += [
                {"urlPattern": pattern, "requestStage": "Request"} for pattern in plan.block_urls
            ]
        return patterns

    async def prepare(self, plan: Plan, identity: dict | None) -> None:
        """Make this tab ready for `plan`, sending only what differs from its current state."""
        self._begin(plan)
        self.changed.clear()
        auth = self.proxy is not None and self.proxy.username is not None
        override = dict(identity or {})
        if self.agent:
            override["userAgent"] = self.agent[1]
        if "accept-language" in self.headers and override:
            override["acceptLanguage"] = self.headers["accept-language"][1]
        if not override and self._applied.get("agent"):
            override = {"userAgent": ""}  # Back to the browser's own.
        wanted = {
            "page": True,
            "fetch": {"patterns": self._patterns(), "handleAuthRequests": auth},
            "agent": override or None,
            "insecure": not plan.verify,
            "viewport": plan.viewport,
            "bare": bool(plan.screenshot or plan.pdf),
        }
        calls = []
        for name, value in wanted.items():
            if self._applied.get(name, False if name in {"insecure", "bare"} else None) == value:
                continue
            if name == "page":
                calls.append(self._send("Page.enable"))
                calls.append(self._send("Page.setLifecycleEventsEnabled", {"enabled": True}))
            elif name == "fetch":
                calls.append(self._send("Fetch.enable", value))
            elif name == "agent":
                calls.append(self._send("Emulation.setUserAgentOverride", value))
            elif name == "insecure":
                calls.append(self._send("Security.setIgnoreCertificateErrors", {"ignore": value}))
            elif name == "viewport" and value:
                metrics = {"width": value[0], "height": value[1]}
                metrics |= {"deviceScaleFactor": 1, "mobile": False}
                calls.append(self._send("Emulation.setDeviceMetricsOverride", metrics))
            elif name == "viewport":
                calls.append(self._send("Emulation.clearDeviceMetricsOverride"))
            elif name == "bare":
                # Only for pictures: a scrollbar would narrow the layout and show in the image.
                calls.append(self._send("Emulation.setScrollbarsHidden", {"hidden": value}))
        if calls:
            self._applied = {}  # Unknown until every call has succeeded.
            await asyncio.gather(*calls)
        self._applied = wanted

    def _lifecycle(self, event: dict) -> None:
        if event.get("frameId") == self.frame:
            self.reached.setdefault(event.get("loaderId"), set()).add(event.get("name"))
            self.changed.set()

    def _navigated(self, event: dict) -> None:
        frame = event["frame"]
        if "parentId" in frame:
            return
        self.frame = frame["id"]
        loader = frame.get("loaderId")
        self.commits.append(loader)
        # Our own document, or one that replaced it: a script redirect, a challenge reload.
        # A commit from before our navigation (the tab being emptied) is not ours to follow.
        if self.ours is not None and self.ours in self.commits:
            self.loader = loader
        self.changed.set()

    def _crashed(self, _event: dict) -> None:
        self.abort(LeanpageError("The page crashed (often: out of memory)"))

    async def _dialog(self, _event: dict) -> None:
        # alert(), confirm(), prompt() and "leave this page?" would freeze the tab forever.
        with contextlib.suppress(LeanpageError, TimeoutError):
            await self._send("Page.handleJavaScriptDialog", {"accept": True}, timeout=5)

    async def _paused(self, event: dict) -> None:
        params: dict = {"requestId": event["requestId"]}
        plan = self.plan
        if plan is None:  # Between requests: the old page is being dropped, and its wishes too.
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self._send(
                    "Fetch.failRequest", params | {"errorReason": "Aborted"}, timeout=5
                )
            return
        try:
            kind = event.get("resourceType")
            top = kind == "Document" and event.get("frameId") == self.frame
            if "responseStatusCode" in event or "responseErrorReason" in event:
                status = event.get("responseStatusCode")
                if top and status:
                    headers: dict[str, str] = {}
                    for header in event.get("responseHeaders", ()):
                        name = header["name"].lower()
                        value = header["value"]
                        headers[name] = f"{headers[name]}, {value}" if name in headers else value
                    if not (status in _REDIRECTS and "location" in headers):
                        if plan.mode == "raw":
                            await self._take_body(event, status, headers)
                            return
                        self.status, self.response_headers = status, headers
                        self.final_url = event["request"]["url"]
                        self.answered = True
                        self.changed.set()
            elif top and not self.answered:
                if self.headers:
                    sent = fold(event["request"]["headers"]) | self.headers
                    params["headers"] = [
                        {"name": name, "value": value} for name, value in sent.values()
                    ]
                if self.first and plan.method != "GET":
                    params["method"] = plan.method
                    if plan.body is not None:
                        params["postData"] = base64.b64encode(plan.body).decode("ascii")
                self.first = False
            elif not top and self._unwanted(kind, event["request"]["url"]):
                await self._send("Fetch.failRequest", params | {"errorReason": "BlockedByClient"})
                return
            await self._send("Fetch.continueRequest", params)
        except Exception as exc:
            if not self.closed and self.plan is plan and not _vanished(exc):
                self.abort(exc)

    def _unwanted(self, kind: str | None, url: str) -> bool:
        plan = self.plan
        if kind in plan.blocked:
            return True
        matcher = _url_matcher(plan.block_urls)
        return bool(matcher and matcher.fullmatch(url))

    async def _take_body(self, event: dict, status: int, headers: dict) -> None:
        """Raw mode: read what the server sent, then stop before anything is rendered."""
        request = {"requestId": event["requestId"]}
        reply = await self._send("Fetch.getResponseBody", request)
        body = reply.get("body", "")
        self.body = base64.b64decode(body) if reply.get("base64Encoded") else body.encode("utf-8")
        self.status, self.response_headers = status, headers
        self.final_url = event["request"]["url"]
        self.answered = True
        await self._send("Fetch.failRequest", request | {"errorReason": "Aborted"})
        self.changed.set()

    async def _auth_required(self, event: dict) -> None:
        request = event["requestId"]
        reply: dict = {"response": "CancelAuth"}
        # Proxy credentials never answer a website's own WWW-Authenticate challenge,
        # and a proxy that rejected them once is not offered them again.
        if (
            self.proxy
            and event.get("authChallenge", {}).get("source") == "Proxy"
            and request not in self._challenged
        ):
            self._challenged.add(request)
            reply = {
                "response": "ProvideCredentials",
                "username": self.proxy.username or "",
                "password": self.proxy.password or "",
            }
        plan = self.plan
        try:
            await self._send(
                "Fetch.continueWithAuth", {"requestId": request, "authChallengeResponse": reply}
            )
        except Exception as exc:
            if not self.closed and plan is not None and self.plan is plan and not _vanished(exc):
                self.abort(exc)

    async def navigate(self) -> None:
        plan = self.plan
        params = {"url": plan.url}
        if plan.referer:
            params["referrer"] = plan.referer
        self.dirty = plan.mode != "raw"  # A raw fetch is stopped before it replaces the page.
        result = await self._send("Page.navigate", params)
        self._alive()
        error = result.get("errorText")
        if error:
            if self.answered and error in _BODYLESS:
                self.bodyless = self.committed = True
                return
            kind = ProxyError if any(mark in error for mark in _PROXY_FAILURES) else NavigationError
            raise kind(f"{error} for {plan.url}")
        self.committed = True
        self.ours = result.get("loaderId")
        # Usually our commit is the latest. If a script already navigated on, follow that.
        self.loader = self.commits[-1] if self.ours in self.commits else self.ours

    async def wait(self) -> None:
        if self.bodyless:
            return
        name = LIFECYCLE[self.plan.wait_until]
        while name:
            self.changed.clear()
            self._alive()
            if name in self.reached.get(self.loader, ()):
                break
            await self.changed.wait()
        selector = self.plan.wait_for
        if selector is None:
            return
        expression = f"!!document.querySelector({json.dumps(selector)})"
        while True:
            self._alive()
            try:
                reply = await self._send(
                    "Runtime.evaluate", {"expression": expression, "returnByValue": True}
                )
            except ProtocolError:
                reply = {}  # The document is being replaced by a navigation: ask the next one.
            if reply.get("result", {}).get("value") is True:
                return
            if "SyntaxError" in str(reply.get("exceptionDetails", "")):
                raise ValueError(f"Invalid CSS selector: {selector!r}")
            await asyncio.sleep(0.05)

    async def stop(self) -> None:
        with contextlib.suppress(LeanpageError, TimeoutError):
            await self._send("Page.stopLoading", timeout=2)

    async def evaluate(self):
        """Run the caller's script in the page and return its JSON-serialisable value."""
        reply = await self._send(
            "Runtime.evaluate",
            {
                "expression": self.plan.evaluate,
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": False,
            },
            timeout=30,
        )
        self._alive()
        details = reply.get("exceptionDetails")
        if details:
            thrown = details.get("exception", {})
            raise JavaScriptError(thrown.get("description") or details.get("text", "error"))
        return reply.get("result", {}).get("value")

    async def snapshot(self) -> tuple[str, str]:
        for attempt in range(3):
            self._alive()
            try:
                reply = await self._send(
                    "Runtime.evaluate",
                    {"expression": _SNAPSHOT, "returnByValue": True},
                    timeout=15,
                )
            except ProtocolError:
                reply = {}
            value = reply.get("result", {}).get("value")
            if isinstance(value, dict):
                return value["url"], value["text"]
            if attempt < 2:
                await asyncio.sleep(0.1)  # Mid-navigation; the next document is a moment away.
        raise NavigationError("The page was replaced while its content was being read")

    async def screenshot(self) -> bytes:
        params: dict = {"format": "png"}
        if self.plan.screenshot == "full":
            size = (await self._send("Page.getLayoutMetrics", timeout=15))["cssContentSize"]
            params["captureBeyondViewport"] = True
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": size["width"],
                "height": size["height"],
                "scale": 1,
            }
        reply = await self._send("Page.captureScreenshot", params, timeout=60)
        return base64.b64decode(reply["data"])

    async def pdf(self) -> bytes:
        reply = await self._send(
            "Page.printToPDF", {"printBackground": True, "preferCSSPageSize": True}, timeout=60
        )
        return base64.b64decode(reply["data"])

    async def empty(self) -> None:
        """Drop the page it holds: its memory, timers and connections. Then it can wait."""
        self._begin(None)
        if self.dirty:
            # sessionStorage belongs to the tab and would be seen by the next page of the
            # same site. It has to be gone before the page is, hence one call after the other.
            forget = {"expression": "try { sessionStorage.clear() } catch (error) {}"}
            with contextlib.suppress(ProtocolError):
                await self._send("Runtime.evaluate", forget, timeout=2)
            reply = await self._send("Page.navigate", {"url": "about:blank"}, timeout=3)
            if reply.get("errorText"):
                raise NavigationError(reply["errorText"])
            self.dirty = False

    async def close(self) -> None:
        self.closed = True
        for remove in self._removers:
            remove()
        self._removers.clear()
        if self.target and not self.cdp._closed:
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self.cdp.send("Target.closeTarget", {"targetId": self.target}, timeout=5)
