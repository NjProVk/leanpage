import asyncio
import base64
import contextlib
import json
import re
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import compat
from .cdp import CDP
from .document import Document
from .emulation import apply_identity
from .errors import BrowserClosedError, JavaScriptError, NavigationError, ProtocolError
from .fingerprint import Fingerprint
from .proxy import Proxy
from .turnstile import ChallengeStatus, Turnstile
from .waits import Navigation, NetworkIdle


def _script(template: str, **values) -> str:
    """Substitute each JSON argument once; never rewrite already inserted user data."""
    return re.sub(
        r"\b(?:SELECTOR|VISIBLE|VALUE)\b", lambda match: json.dumps(values[match.group()]), template
    )


def scoped_script(script: str, pattern: str | None = None) -> str:
    if pattern is None:
        return script
    expression = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return f"if (new RegExp({json.dumps(expression)}).test(location.href)) {{\n{script}\n}}"


class AsyncPage:
    def __init__(
        self,
        cdp: CDP,
        target: str,
        session: str,
        *,
        timeout: float,
        on_close,
        block_resources: tuple[str, ...],
        proxy: Proxy | None,
        auto_turnstile: bool = False,
        turnstile_timeout: float = 30.0,
    ):
        self._cdp = cdp
        self.target_id = target
        self.session_id = session
        self.timeout = timeout
        self._on_close = on_close
        self._blocked = set(block_resources)
        self._proxy = proxy
        self._closed = False
        self._removers = []
        self._auth_attempts: set[str] = set()
        self._handler_error: Exception | None = None
        self._navigation_lock = asyncio.Lock()
        self._frame_id = ""
        self._response: dict = {}
        self._elapsed = 0.0
        self.url = "about:blank"
        self._init_script_ids: list[str] = []
        self._turnstile = Turnstile(self, turnstile_timeout) if auto_turnstile else None
        self._close_task: asyncio.Task | None = None
        self._wait_events: set[asyncio.Event] = set()

    @property
    def challenge_status(self) -> ChallengeStatus:
        return self._turnstile.status if self._turnstile else ChallengeStatus()

    async def wait_for_challenge(
        self, *, timeout: float | None = None, raise_on_timeout: bool = False
    ) -> ChallengeStatus:
        self._check()
        if self._turnstile:
            status = await self._turnstile.wait(timeout, raise_on_timeout=raise_on_timeout)
            self._check()
            return status
        return self.challenge_status

    def _check(self) -> None:
        if self._closed:
            raise BrowserClosedError("Page is closed")
        if self._handler_error:
            raise self._handler_error

    async def send(self, method: str, params: dict | None = None, **kwargs) -> dict:
        self._check()
        return await self._cdp.send(method, params, self.session_id, **kwargs)

    def _on(self, method, callback):
        remove = self._cdp.on(method, callback, self.session_id)
        self._removers.append(remove)

    async def _initialize(
        self,
        fingerprint: Fingerprint | None,
        init_scripts: Iterable[str] = (),
        user_agent_profile: dict | None = None,
    ) -> None:
        self._on("Network.responseReceived", self._response_received)
        self._on("Page.frameNavigated", self._frame_navigated)
        await self.send("Page.enable")
        # Runtime.evaluate works without subscribing to Runtime events. Enabling
        # them serializes page console arguments and adds observable side effects.
        await self.send("Network.enable")
        await self.send("Page.setLifecycleEventsEnabled", {"enabled": True})
        tree = await self.send("Page.getFrameTree")
        self._frame_id = tree["frameTree"]["frame"]["id"]
        if fingerprint:
            p = fingerprint
            await apply_identity(self._cdp, self.session_id, p, user_agent_profile)
            window = await self._cdp.send(
                "Browser.getWindowForTarget", {"targetId": self.target_id}
            )
            await self._cdp.send(
                "Browser.setWindowBounds",
                {
                    "windowId": window["windowId"],
                    "bounds": {"width": p.width, "height": p.height, "windowState": "normal"},
                },
            )
            await self.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": p.width,
                    "height": p.height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                    "screenWidth": p.width,
                    "screenHeight": p.height,
                },
            )
            script = p.init_script()
            await self.send("Page.addScriptToEvaluateOnNewDocument", {"source": script})
            await self.evaluate(script)
        for script in init_scripts:
            await self.add_init_script(script)
        auth = self._proxy is not None and self._proxy.username is not None
        if auth or self._blocked:
            self._on("Fetch.requestPaused", self._request_paused)
            self._on("Fetch.authRequired", self._auth_required)
            patterns = (
                [{"urlPattern": "*"}]
                if auth
                else [{"urlPattern": "*", "resourceType": kind} for kind in self._blocked]
            )
            await self.send("Fetch.enable", {"patterns": patterns, "handleAuthRequests": auth})

    def _response_received(self, event: dict) -> None:
        if event.get("type") == "Document" and event.get("frameId") == self._frame_id:
            self._response = event["response"]

    def _frame_navigated(self, event: dict) -> None:
        frame = event["frame"]
        if "parentId" not in frame:
            self._frame_id = frame["id"]
            self.url = frame["url"]

    async def _request_paused(self, event: dict) -> None:
        try:
            params = {"requestId": event["requestId"]}
            if event.get("resourceType") in self._blocked:
                await self.send("Fetch.failRequest", params | {"errorReason": "BlockedByClient"})
            else:
                await self.send("Fetch.continueRequest", params)
        except Exception as exc:
            if not self._closed:
                self._handler_error = exc

    async def _auth_required(self, event: dict) -> None:
        request_id = event["requestId"]
        challenge = event.get("authChallenge", {})
        response = {"response": "CancelAuth"}
        # Never forward proxy credentials to an origin's WWW-Authenticate challenge.
        if challenge.get("source") == "Proxy" and self._proxy:
            if request_id in self._auth_attempts:
                response = {"response": "CancelAuth"}
            else:
                self._auth_attempts.add(request_id)
                response = {
                    "response": "ProvideCredentials",
                    "username": self._proxy.username or "",
                    "password": self._proxy.password or "",
                }
        try:
            await self.send(
                "Fetch.continueWithAuth",
                {
                    "requestId": request_id,
                    "authChallengeResponse": response,
                },
            )
        except Exception as exc:
            if not self._closed:
                self._handler_error = exc

    async def goto(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout: float | None = None,
        idle_time: float = 0.5,
        max_inflight: int = 0,
        allow_file: bool = False,
    ) -> "AsyncPage":
        if wait_until not in {"domcontentloaded", "load", "commit", "networkidle"}:
            raise ValueError("wait_until must be domcontentloaded, load, commit or networkidle")
        scheme = urlsplit(url).scheme
        allowed = {"http", "https", "data", "about"}
        if allow_file:
            allowed.add("file")
        if scheme not in allowed:
            raise ValueError("Navigation requires an http(s), data or about URL")
        deadline = self.timeout if timeout is None else timeout
        async with self._navigation_lock:
            if self._turnstile:
                await self._turnstile.begin_navigation()
            idle = (
                NetworkIdle(self, idle_time, max_inflight) if wait_until == "networkidle" else None
            )
            events: asyncio.Queue = asyncio.Queue()
            remove = self._cdp.on(
                "Page.lifecycleEvent",
                lambda e: events.put_nowait(("lifecycle", e)),
                self.session_id,
            )
            remove_frame = self._cdp.on(
                "Page.frameNavigated", lambda e: events.put_nowait(("frame", e)), self.session_id
            )
            self._response = {}
            self._auth_attempts.clear()
            started = time.perf_counter()
            try:
                async with compat.timeout(deadline):
                    navigation = await self.send("Page.navigate", {"url": url}, timeout=deadline)
                    if navigation.get("errorText"):
                        raise NavigationError(navigation["errorText"])
                    loader = navigation.get("loaderId")
                    if loader and wait_until != "commit":
                        expected = "load" if wait_until == "load" else "DOMContentLoaded"
                        while True:
                            kind, event = await events.get()
                            # A script can redirect before DOMContentLoaded. Follow
                            # the committed top frame instead of waiting on its
                            # abandoned loader forever; ignore iframe lifecycle events.
                            if kind == "frame":
                                frame = event["frame"]
                                if "parentId" not in frame:
                                    loader = frame.get("loaderId", loader)
                                continue
                            if (
                                event.get("loaderId") == loader
                                and event.get("frameId") == navigation["frameId"]
                                and event.get("name") == expected
                            ):
                                break
                    if idle:
                        await idle.wait()
                    self._check()
                    self.url = await self.evaluate("location.href")
                # An interactive challenge has its own budget. Exhausting it is
                # an observable page state, not a failed transport/navigation.
                if self._turnstile and wait_until != "commit":
                    await self._turnstile.wait()
                self._check()
                return self
            except BaseException as exc:
                if self._turnstile:
                    if isinstance(exc, TimeoutError) and self.challenge_status.detected:
                        self._turnstile.expire()
                    else:
                        self._turnstile.pause()
                with contextlib.suppress(Exception):
                    await self.send("Page.stopLoading", timeout=2)
                raise
            finally:
                remove()
                remove_frame()
                if idle:
                    idle.close()
                self._elapsed = time.perf_counter() - started

    async def wait_for_network_idle(
        self,
        *,
        idle_time: float = 0.5,
        max_inflight: int = 0,
        timeout: float | None = None,
    ) -> None:
        """Wait on requests observed from this call; use goto for pre-armed navigation tracking.

        Existing requests whose start preceded this call cannot be counted. WebSocket
        and EventSource are excluded; separate OOPIF/worker sessions are not aggregated.
        """
        idle = NetworkIdle(self, idle_time, max_inflight)
        try:
            async with compat.timeout(self.timeout if timeout is None else timeout):
                await idle.wait()
        finally:
            idle.close()

    @contextlib.asynccontextmanager
    async def expect_navigation(
        self,
        *,
        wait_until: str = "domcontentloaded",
        timeout: float | None = None,
        idle_time: float = 0.5,
        max_inflight: int = 0,
    ):
        """Arm listeners before the action, then await a new main-frame navigation.

        The timeout budget starts on entry; the context cannot interrupt the body,
        which should use its own bounded actions. Action exceptions propagate without
        an additional wait. This observes events without injecting page code.
        """
        deadline = asyncio.get_running_loop().time() + (
            self.timeout if timeout is None else timeout
        )
        idle = NetworkIdle(self, idle_time, max_inflight) if wait_until == "networkidle" else None
        navigation = None
        watcher = None
        try:
            navigation = Navigation(self, wait_until, deadline)

            async def watch():
                async with compat.timeout_at(deadline):
                    while True:
                        await navigation.wait()
                        if idle:
                            await idle.wait()
                        if navigation.complete:
                            return

            watcher = asyncio.create_task(watch(), name="leanpage-navigation-wait")
            yield self
            await watcher
            if self._turnstile and wait_until != "commit":
                await self._turnstile.wait()
            self._check()
        finally:
            if watcher:
                if not watcher.done():
                    watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            if navigation:
                navigation.close()
            if idle:
                idle.close()

    async def evaluate(
        self, expression: str, *, timeout: float | None = None, user_gesture: bool = False
    ) -> Any:
        reply = await self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": user_gesture,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in reply:
            detail = reply["exceptionDetails"]
            raise JavaScriptError(detail.get("exception", {}).get("description", detail["text"]))
        result = reply.get("result", {})
        if "unserializableValue" in result:
            return result["unserializableValue"]
        return result.get("value")

    async def add_init_script(self, script: str, *, url_pattern: str | None = None) -> str:
        """Run source before page scripts on each subsequent new document."""
        result = await self.send(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": scoped_script(script, url_pattern),
            },
        )
        self._init_script_ids.append(result["identifier"])
        return result["identifier"]

    async def remove_init_script(self, identifier: str) -> None:
        await self.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier})
        if identifier in self._init_script_ids:
            self._init_script_ids.remove(identifier)

    async def call(
        self, function: str, *args, timeout: float | None = None, user_gesture: bool = False
    ) -> Any:
        """Evaluate a JS function with JSON arguments and await its result."""
        arguments = ",".join(json.dumps(arg, allow_nan=False) for arg in args)
        return await self.evaluate(
            f"({function})({arguments})", timeout=timeout, user_gesture=user_gesture
        )

    async def content(self) -> str:
        return await self.evaluate("document.documentElement?.outerHTML ?? ''")

    async def text(self, selector: str = "body") -> str | None:
        return await self.evaluate(
            f"document.querySelector({json.dumps(selector)})?.textContent ?? null"
        )

    async def wait_for(
        self, selector: str, *, timeout: float | None = None, visible: bool = False
    ) -> None:
        expression = _script(
            """(() => {
          const e = document.querySelector(SELECTOR);
          if (!e) return false;
          if (!VISIBLE) return true;
          const r = e.getBoundingClientRect(), s = getComputedStyle(e);
          return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
        })()""",
            SELECTOR=selector,
            VISIBLE=visible,
        )
        async with compat.timeout(self.timeout if timeout is None else timeout):
            while not await self.evaluate(expression):
                await asyncio.sleep(0.05)

    async def click(
        self,
        selector: str,
        *,
        wait_navigation: bool = False,
        wait_until: str = "domcontentloaded",
        timeout: float | None = None,
        idle_time: float = 0.5,
        max_inflight: int = 0,
    ) -> None:
        if wait_navigation:
            async with self.expect_navigation(
                wait_until=wait_until,
                timeout=timeout,
                idle_time=idle_time,
                max_inflight=max_inflight,
            ):
                async with compat.timeout(self.timeout if timeout is None else timeout):
                    await self.click(selector, timeout=timeout)
            return
        await self.wait_for(selector, visible=True, timeout=timeout)
        point = await self.evaluate(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          e.scrollIntoView({block:'center', inline:'center'});
          const r = e.getBoundingClientRect();
          return {x:r.left+r.width/2, y:r.top+r.height/2};
        })()""",
                SELECTOR=selector,
            )
        )
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", **point})
        for kind in ("mousePressed", "mouseReleased"):
            await self.send(
                "Input.dispatchMouseEvent",
                {
                    "type": kind,
                    "button": "left",
                    "clickCount": 1,
                    **point,
                },
            )

    async def fill(self, selector: str, value: str) -> None:
        await self.wait_for(selector, visible=True)
        await self.evaluate(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          if (!(e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement))
            throw new Error('fill requires an input or textarea');
          e.focus();
          const proto = e instanceof HTMLTextAreaElement
            ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          Object.getOwnPropertyDescriptor(proto,'value').set.call(e, VALUE);
          e.dispatchEvent(new Event('input', {bubbles:true}));
          e.dispatchEvent(new Event('change', {bubbles:true}));
        })()""",
                SELECTOR=selector,
                VALUE=value,
            )
        )

    async def screenshot(self, path: str | Path | None = None, *, full_page=False) -> bytes:
        params: dict = {"format": "png", "captureBeyondViewport": full_page}
        if full_page:
            metrics = await self.send("Page.getLayoutMetrics")
            size = metrics["cssContentSize"]
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": size["width"],
                "height": size["height"],
                "scale": 1,
            }
        result = await self.send("Page.captureScreenshot", params)
        data = base64.b64decode(result["data"])
        if path is not None:
            await asyncio.to_thread(Path(path).write_bytes, data)
        return data

    async def snapshot(self) -> Document:
        text = await self.content()
        self.url = await self.evaluate("location.href")
        return Document(
            self.url,
            int(self._response.get("status", 0)),
            {k.lower(): str(v) for k, v in self._response.get("headers", {}).items()},
            text.encode("utf-8"),
            text,
            self._elapsed,
            "browser",
        )

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            for changed in tuple(self._wait_events):
                changed.set()
            self._close_task = asyncio.create_task(self._close(), name="leanpage-page-cleanup")
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    async def _close(self) -> None:
        try:
            if self._turnstile:
                await self._turnstile.close()
            try:
                await self._cdp.send("Target.closeTarget", {"targetId": self.target_id}, timeout=2)
            except BrowserClosedError:
                pass  # The user may already have closed Chromium's last window.
            except ProtocolError as exc:
                if exc.code != -32602 or "No target with given id found" not in str(exc):
                    raise
        finally:
            self._closed = True
            for remove in self._removers:
                remove()
            self._removers.clear()
            self._on_close(self)

    async def __aenter__(self) -> "AsyncPage":
        self._check()
        return self

    async def __aexit__(self, *_):
        await self.close()
