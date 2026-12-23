import asyncio
import contextlib
import fnmatch
import inspect
import json
import logging
import random
import re
import shutil
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import compat
from .actions import Actions, _script, raise_for, value_of
from .cdp import CDP
from .document import Document
from .emulation import apply_identity
from .errors import BrowserClosedError, LeanpageError, NavigationError, ProtocolError
from .fingerprint import Fingerprint
from .human import InputState, glide, jump
from .locators import query
from .network import (
    HarRecorder,
    Request,
    ResponseWaiter,
    Route,
    _Expectation,
    as_sent,
    asks_for_login,
    fetch_pattern,
    run_handler,
    url_matcher,
    vanished,
)
from .picture import BOX, capture, print_pdf, shot
from .picture import pdf as pdf_params
from .proxy import Proxy
from .turnstile import ChallengeStatus, Turnstile
from .waits import SETTLED, Navigation, NetworkIdle

log = logging.getLogger(__name__)

# How Chrome ends a page whose site asks for a login (401 with WWW-Authenticate), with its
# own login form over a blank page in place of the site's.
_ASKS_LOGIN = "net::ERR_INVALID_AUTH_CREDENTIALS"


def scoped_script(script: str, pattern: str | None = None) -> str:
    if pattern is None:
        return script
    expression = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return f"if (new RegExp({json.dumps(expression)}).test(location.href)) {{\n{script}\n}}"


class AsyncPage(Actions):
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
        file_filter=None,
        dialogs="accept",
        humanize: bool = False,
        seed: str | None = None,
    ):
        if file_filter is not None and not callable(file_filter):
            raise TypeError("file_filter must be a function that takes a file:// address")
        self._cdp = cdp
        # Input as a person gives it (see human.py); each input method can say otherwise.
        self.humanize = bool(humanize)
        # Where the mouse is and what is held, which frames share; with a seed, the same
        # paths and pauses every time.
        self.input_state = InputState(random.Random(seed) if seed is not None else None)
        self.target_id = target
        self.session_id = session
        self.timeout = timeout
        self._on_close = on_close
        self._blocked = set(block_resources)
        self._proxy = proxy
        self._closed = False
        self._removers = []
        self._auth_attempts: set[str] = set()
        self._logins = False  # A site of this page asked for a login (see _navigate).
        self._handler_error: Exception | None = None
        self._navigation_lock = asyncio.Lock()
        self._frame_id = ""
        self._frames: dict[str, dict] = {}  # Child frames as last navigated: id -> frame.
        self._generations: dict[str, int] = {}  # Bumped when a frame gets a new document.
        self._remote: dict[str, str] = {}  # Out-of-process frame id -> its session.
        self._dialogs: Any = "accept"
        self.dialogs = dialogs  # Checked by the setter.
        self._file_filter = file_filter
        self.last_dialog: dict | None = None
        self._response: dict = {}
        self._elapsed = 0.0
        self.url = "about:blank"
        self._init_script_ids: list[str] = []
        self._turnstile = Turnstile(self, turnstile_timeout) if auto_turnstile else None
        self._close_task: asyncio.Task | None = None
        self._wait_events: set[asyncio.Event] = set()
        # (pattern, test, handler) of route(), newest last: the newest match decides.
        self._routes: list[tuple] = []
        self._listening = False  # Fetch events are listened to: interception is on.
        self._har: HarRecorder | None = None
        # The session's way to make a page of a window this one opens; and those pages.
        self._adopt = None
        self._popups: set = set()
        # Shared with the pages it opened as tabs of its window: which one is in front.
        self._window: _Window | None = None
        self._before_close = None  # The session's last look at the page: its localStorage.

    @property
    def _top(self) -> "AsyncPage":
        return self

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
            # Told once: a dialog handler that failed must not fail every call after it.
            error, self._handler_error = self._handler_error, None
            raise error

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
        self._on("Page.frameDetached", self._frame_detached)
        self._on("Page.javascriptDialogOpening", self._dialog_opening)
        # Runtime.evaluate works without subscribing to Runtime events. Enabling
        # them serializes page console arguments and adds observable side effects.
        # A new tab answers once its renderer runs: these wait for it together.
        *_, tree = await asyncio.gather(
            self.send("Page.enable"),
            self.send("Network.enable"),
            self.send("Page.setLifecycleEventsEnabled", {"enabled": True}),
            self.send("Page.getFrameTree"),
        )
        self._frame_id = tree["frameTree"]["frame"]["id"]
        # A window the page opened may have its document before this page is made.
        self.url = tree["frameTree"]["frame"].get("url") or self.url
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
        # Only once the tab's renderer runs: sent before, it misses file: requests.
        await self._intercept()

    async def _intercept(self) -> None:
        """Stop the requests something here decides about, and only those. One Fetch.enable
        for everything: a second call replaces the patterns of the first, and the proxy's
        login would stop working."""
        auth = bool(self._proxy is not None and self._proxy.http_login)
        patterns = [{"urlPattern": "*", "resourceType": kind} for kind in self._blocked]
        document = {"urlPattern": "*", "resourceType": "Document"}
        if auth:
            # The proxy asks for the login on a context's first request, a document;
            # Chromium keeps it for that context, so scripts, styles and XHR go through
            # without stopping here.
            patterns.append(document)
        if self._logins:  # A site of this page asked for a login: see _navigate.
            patterns.append(document | {"requestStage": "Response"})
        if self._file_filter is not None:
            patterns.append({"urlPattern": "file:*"})
        patterns += [
            {"urlPattern": fetch_pattern(pattern), "requestStage": "Request"}
            for pattern, _test, _handler in self._routes
        ]
        if patterns or auth:
            if not self._listening:
                self._on("Fetch.requestPaused", self._request_paused)
                self._on("Fetch.authRequired", self._auth_required)
                self._listening = True
            await self.send("Fetch.enable", {"patterns": patterns, "handleAuthRequests": auth})
        elif self._listening:
            await self.send("Fetch.disable")  # The last route is gone: nothing stops now.

    async def route(self, pattern, handler) -> None:
        """Decide about the page's requests whose address matches, before they are sent:
        `handler(route)` answers one (`route.fulfill(json=...)`), refuses it
        (`route.abort()`) or sends it on changed (`route.continue_(headers=...)`). It may
        be async. `pattern` takes `*` and `?`, or is a re.Pattern or a function of the
        address. The newest matching route decides; requests no route matches are not
        stopped at all."""
        if not callable(handler):
            raise ValueError("handler must be a function that takes a Route")
        self._routes.append((pattern, url_matcher(pattern), handler))
        await self._intercept()

    async def unroute(self, pattern, handler=None) -> None:
        """Remove the routes of `pattern` (only `handler`'s, when it is given)."""
        self._routes = [
            route
            for route in self._routes
            if not (
                route[0] == pattern and (handler is None or inspect.unwrap(route[2]) is handler)
            )
        ]
        await self._intercept()

    def expect_response(self, pattern, *, timeout: float | None = None):
        """Wait for the next response whose address matches, armed before the action:

            async with page.expect_response("*/api/items*") as items:
                await page.click("#more")
            record = await items.value

        The record is that of `capture`: url, method, status, type, headers, and the body
        as `json`, `text` or `base64`."""
        self._check()
        wait = self.timeout if timeout is None else timeout
        return _Expectation(lambda: ResponseWaiter(self, pattern, wait))

    async def wait_for_response(self, pattern, *, timeout: float | None = None) -> dict:
        """The next response whose address matches, from now on; see `expect_response`
        for one an action of yours sets off."""
        self._check()
        wait = self.timeout if timeout is None else timeout
        return await ResponseWaiter(self, pattern, wait).wait()

    async def har_start(self, *, content: bool = False) -> None:
        """Record every request of the page and its response from now on, for
        `har_save()`. With `content=True` the bodies too, kept in memory until then."""
        self._check()
        if self._har is not None:
            self._har.close()
        self._har = HarRecorder(self._cdp, self.session_id, content=content)

    async def har_save(self, path) -> dict:
        """Stop recording and write what was recorded as a HAR 1.2 file."""
        if self._har is None:
            raise LeanpageError("Nothing is being recorded: call har_start() first")
        recorder, self._har = self._har, None
        title = ""
        with contextlib.suppress(Exception):
            title = await self.title()
        return await recorder.save(path, title=title, url=self.url)

    def _response_received(self, event: dict) -> None:
        if event.get("type") == "Document" and event.get("frameId") == self._frame_id:
            self._response = event["response"]

    def _frame_navigated(self, event: dict) -> None:
        frame = event["frame"]
        self._generations[frame["id"]] = self._generations.get(frame["id"], 0) + 1
        if "parentId" not in frame:
            self._frame_id = frame["id"]
            self.url = frame["url"]
        else:
            self._frames[frame["id"]] = frame

    def _remote_navigated(self, event: dict) -> None:
        frame = event["frame"]  # Never the page's own: that one has no process of its own.
        self._generations[frame["id"]] = self._generations.get(frame["id"], 0) + 1
        self._frames[frame["id"]] = frame

    def _frame_detached(self, event: dict) -> None:
        if event.get("reason") != "swap":  # A swap: it lives on in another process.
            self._frames.pop(event["frameId"], None)

    @property
    def dialogs(self):
        """What happens to alert(), confirm() and prompt(): "accept" (the default), "dismiss",
        a function that gets the dialog and returns True, False or the text for a prompt, or
        None: leanpage does not answer, and the caller answers Page.javascriptDialogOpening
        itself with Page.handleJavaScriptDialog."""
        return self._dialogs

    @dialogs.setter
    def dialogs(self, policy) -> None:
        if policy is not None and not callable(policy) and policy not in {"accept", "dismiss"}:
            raise ValueError('dialogs must be "accept", "dismiss", None or a function')
        self._dialogs = policy

    async def _dialog_opening(self, event: dict) -> None:
        dialog = {
            "type": event.get("type", ""),  # alert, confirm, prompt or beforeunload
            "message": event.get("message", ""),
            "default": event.get("defaultPrompt", ""),
            "url": event.get("url", ""),
        }
        self.last_dialog = dialog
        if self._dialogs is None:
            return  # The caller answers; until then the page waits, as a browser would.
        try:
            policy = self._dialogs
            answer = policy(dialog) if callable(policy) else policy == "accept"
            if inspect.isawaitable(answer):
                answer = await answer
            if isinstance(answer, str):
                params = {"accept": True, "promptText": answer}
            else:
                params = {"accept": bool(answer)}
            await self.send("Page.handleJavaScriptDialog", params, timeout=5)
        except Exception as exc:
            if not self._closed and "No dialog is showing" not in str(exc):
                self._handler_error = exc

    async def _answer(self, method: str, params: dict, timeout: float = 10) -> dict:
        """Answer a paused request. Not through send(): an error the caller has yet to be
        told about must not stop the page's requests too."""
        return await self._cdp.send(method, params, self.session_id, timeout=timeout)

    async def _request_paused(self, event: dict) -> None:
        try:
            params = {"requestId": event["requestId"]}
            if "responseStatusCode" in event or "responseErrorReason" in event:
                # A document of a page whose site asked for a login: see _navigate.
                if asks_for_login(event):
                    headers = {
                        header["name"].lower(): header["value"]
                        for header in event.get("responseHeaders", ())
                    }
                    await as_sent(self._answer, event, headers)
                else:
                    await self._answer("Fetch.continueRequest", params)
                return
            url = event["request"]["url"]
            if self._file_filter is not None and url[:5].lower() == "file:":
                if not await self._file_allowed(url):
                    await self._answer(
                        "Fetch.failRequest", params | {"errorReason": "AccessDenied"}
                    )
                    return
            for _pattern, test, handler in reversed(self._routes):
                if test(url):
                    route = Route(Request(event))
                    try:
                        await run_handler(handler, route)
                    except Exception as exc:  # The page must not hang on a failing handler.
                        log.warning("route handler failed for %s, sent on: %r", url, exc)
                        route = Route(Request(event))
                    method, decided = route.command()
                    await self._answer(method, params | decided)
                    return
            if event.get("resourceType") in self._blocked:
                await self._answer("Fetch.failRequest", params | {"errorReason": "BlockedByClient"})
            else:
                await self._answer("Fetch.continueRequest", params)
        except Exception as exc:
            # Gone with a navigation, or the page is: nothing is left to answer.
            if self._closed or vanished(exc) or isinstance(exc, BrowserClosedError):
                return
            log.warning("request %s could not be answered: %r", event["request"]["url"], exc)
            # Left paused, it would hold up the page until its timeout.
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self._answer(
                    "Fetch.failRequest",
                    {"requestId": event["requestId"], "errorReason": "Failed"},
                )

    async def _file_allowed(self, url: str) -> bool:
        """The file_filter's answer; a filter that fails denies, as a closed door should."""
        try:
            answer = self._file_filter(url)
            if inspect.isawaitable(answer):
                answer = await answer
            return bool(answer)
        except Exception as exc:
            log.warning("file_filter failed for %s, access denied: %r", url, exc)
            return False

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
            await self._answer(
                "Fetch.continueWithAuth",
                {"requestId": request_id, "authChallengeResponse": response},
            )
        except Exception as exc:
            if not (self._closed or vanished(exc) or isinstance(exc, BrowserClosedError)):
                log.warning("proxy login for %s could not be answered: %r", request_id, exc)

    def expect_popup(self, *, timeout: float | None = None):
        """Wait for a window this page opens, by window.open() or a target=_blank link:

            async with page.expect_popup() as popup:
                await page.click("a[target=_blank]")
            other = await popup.value

        The new page has this one's session: cookies, proxy, User-Agent. It is closed with
        this page, and takes no `max_pages` slot of its own."""
        self._check()
        if self._adopt is None:
            raise LeanpageError("This page cannot take the windows it opens")
        wait = self.timeout if timeout is None else timeout
        return _Expectation(lambda: _PopupWaiter(self, wait))

    def expect_download(self, path=None, *, timeout: float | None = None):
        """Wait for a file this page downloads, and keep it:

            async with page.expect_download("exports/") as download:
                await page.click("#export")
            saved = await download.value      # .path, .url, .filename, .size

        `path` is a file, or a folder for the name the site gives; None: a temporary
        folder of its own. Downloads are refused at every other time."""
        self._check()
        wait = self.timeout if timeout is None else timeout
        return _Expectation(lambda: _DownloadWaiter(self, path, wait))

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
        if wait_until not in {"domcontentloaded", "load", "commit", "networkidle", "settled"}:
            raise ValueError(
                "wait_until must be domcontentloaded, load, commit, networkidle or settled"
            )
        scheme = urlsplit(url).scheme
        allowed = {"http", "https", "data", "about"}
        if allow_file:
            allowed.add("file")
        if scheme not in allowed:
            raise ValueError("Navigation requires an http(s), data or about URL")
        return await self._navigate(
            "Page.navigate", {"url": url}, wait_until, timeout, idle_time, max_inflight
        )

    async def reload(
        self,
        *,
        wait_until: str = "domcontentloaded",
        timeout: float | None = None,
        idle_time: float = 0.5,
        max_inflight: int = 0,
    ) -> "AsyncPage":
        """Load the page again, and wait as `goto` does."""
        _wait_until_check(wait_until)
        return await self._navigate("Page.reload", {}, wait_until, timeout, idle_time, max_inflight)

    async def go_back(self, **wait) -> "AsyncPage | None":
        """The previous page of this tab's history, waited for as `goto` waits (same
        options); None when there is none."""
        return await self._history(-1, wait)

    async def go_forward(self, **wait) -> "AsyncPage | None":
        """The next page of this tab's history; None when there is none."""
        return await self._history(1, wait)

    async def _history(self, step: int, wait: dict) -> "AsyncPage | None":
        self._check()
        history = await self.send("Page.getNavigationHistory")
        index = history["currentIndex"] + step
        if not 0 <= index < len(history["entries"]):
            return None
        entry = history["entries"][index]
        wait_until = wait.pop("wait_until", "domcontentloaded")
        _wait_until_check(wait_until)
        unknown = set(wait) - {"timeout", "idle_time", "max_inflight"}
        if unknown:
            raise TypeError(f"Unknown option(s): {', '.join(sorted(unknown))}")
        return await self._navigate(
            "Page.navigateToHistoryEntry",
            {"entryId": entry["id"]},
            wait_until,
            wait.get("timeout"),
            wait.get("idle_time", 0.5),
            wait.get("max_inflight", 0),
        )

    async def _navigate(
        self, command, params, wait_until, timeout, idle_time, max_inflight
    ) -> "AsyncPage":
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
            remove_within = self._cdp.on(
                "Page.navigatedWithinDocument",
                lambda e: events.put_nowait(("within", e)),
                self.session_id,
            )
            self._response = {}
            self._auth_attempts.clear()
            started = time.perf_counter()
            try:
                async with compat.timeout(deadline):
                    navigation = await self.send(command, params, timeout=deadline)
                    if navigation.get("errorText") == _ASKS_LOGIN and not self._logins:
                        # The site asks for a login, and Chrome, having nobody to ask, gave
                        # up on the page. As Chrome does once its question is turned down,
                        # the page is asked for again, and shown as the site sends it (see
                        # network.asks_for_login). Its documents stop at the response from
                        # now on: Chrome would give up on the next one that asks as well.
                        self._logins = True
                        await self._intercept()
                        navigation = await self.send(command, params, timeout=deadline)
                    if navigation.get("errorText"):
                        raise NavigationError(navigation["errorText"])
                    loader = navigation.get("loaderId")
                    top = navigation.get("frameId") or self._frame_id
                    # A reload and a step in the history name no loader: the next document
                    # of the top frame is the one.
                    waits = loader or command != "Page.navigate"
                    # Until this navigation's own document has committed, what the top frame
                    # reports belongs to an earlier one: the error page of a navigation that
                    # failed can commit after this one began.
                    arrived = loader is None
                    address = None  # Where the top frame is, as its events tell.
                    if waits and wait_until != "commit":
                        expected = "load" if wait_until == "load" else "DOMContentLoaded"
                        while True:
                            kind, event = await events.get()
                            if kind == "within":  # Only the address changed: done.
                                if event.get("frameId") == top and arrived:
                                    address = event.get("url") or address
                                    break
                                continue
                            # A script can redirect before DOMContentLoaded. Follow
                            # the committed top frame instead of waiting on its
                            # abandoned loader forever; ignore iframe lifecycle events.
                            if kind == "frame":
                                frame = event["frame"]
                                if "parentId" not in frame:
                                    if not arrived and frame.get("loaderId") != loader:
                                        continue  # Of an earlier navigation.
                                    arrived = True
                                    loader = frame.get("loaderId", loader)
                                    address = frame["url"] + frame.get("urlFragment", "")
                                    if event.get("type") == "BackForwardCacheRestore":
                                        break  # Back from the cache, loaded as it was.
                                continue
                            if (
                                event.get("loaderId") == loader
                                and event.get("frameId") == top
                                and event.get("name") == expected
                            ):
                                break
                    if idle:
                        await idle.wait()
                    if wait_until == "settled":
                        await self.evaluate(SETTLED)  # Then no change in the DOM for half a second.
                    self._check()
                    while address is not None and not events.empty():  # Moved on meanwhile.
                        kind, event = events.get_nowait()
                        if kind == "within" and event.get("frameId") == top:
                            address = event.get("url") or address
                        elif kind == "frame" and "parentId" not in event["frame"]:
                            frame = event["frame"]
                            address = frame["url"] + frame.get("urlFragment", "")
                    self.url = address or await self.evaluate("location.href")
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
                remove_within()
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
            if wait_until == "settled":
                async with compat.timeout_at(deadline):
                    await self.evaluate(SETTLED)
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
        """Run JavaScript in the page and return its value; a promise is awaited."""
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
        return value_of(raise_for(reply))

    async def _object(self, expression: str, group: str) -> str | None:
        reply = await self.send(
            "Runtime.evaluate", {"expression": expression, "objectGroup": group}
        )
        return raise_for(reply).get("objectId")

    async def _send(self, method: str, params: dict | None = None, **options) -> dict:
        return await self.send(method, params, **options)

    async def _to_front(self) -> None:
        """A tab behind another one of its window takes input only after seconds, and is
        drawn by nobody: this one comes to the front first. Only pages that opened windows,
        and those windows, have tabs to switch between."""
        window = self._window
        if window is not None and window.front is not self:
            window.front = self
            await self.send("Page.bringToFront")

    async def _input(self, method: str, params: dict) -> dict:
        await self._to_front()
        return await self.send(method, params)

    async def _inputs(self, calls: list[tuple[str, dict]]) -> None:
        await self._to_front()
        self._check()
        await self._cdp.send_all(calls, self.session_id)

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

    async def click(
        self,
        selector: str,
        *,
        button: str = "left",
        count: int = 1,
        wait_navigation: bool = False,
        wait_until: str = "domcontentloaded",
        timeout: float | None = None,
        idle_time: float = 0.5,
        max_inflight: int = 0,
        humanize: bool | None = None,
    ) -> None:
        """Click the first matching element with the mouse, once it is visible.

        With `wait_navigation=True` it also waits for the page the click leads to.
        """
        options = {"button": button, "count": count, "timeout": timeout, "humanize": humanize}
        if not wait_navigation:
            await super().click(selector, **options)
            return
        async with self.expect_navigation(
            wait_until=wait_until, timeout=timeout, idle_time=idle_time, max_inflight=max_inflight
        ):
            async with compat.timeout(self.timeout if timeout is None else timeout):
                await super().click(selector, **options)

    async def mouse_move(self, x: float, y: float, *, humanize: bool | None = None) -> None:
        """Move the mouse to a point of the page's window, in CSS pixels from its top-left
        corner. With a button down (`mouse_down()`) this drags."""
        x, y = round(x), round(y)
        state = self.input_state
        if not self._human(humanize):
            await jump(self._input, state, x, y)
            return
        await glide(self._input, state, x, y, 40, await self._view())

    async def frame(
        self,
        selector: str | None = None,
        *,
        name: str | None = None,
        url: str | None = None,
        timeout: float | None = None,
    ) -> "AsyncFrame":
        """The document of an <iframe>: by a CSS selector for the iframe element, by the
        frame's name, or by its address (a substring, or a pattern with * and ?).

        It waits until such a frame exists. Frames from other sites work as well.
        """
        return await _find_frame(self, self, selector, name, url, timeout)

    async def frames(self) -> list["AsyncFrame"]:
        """Every frame of the page except the page itself, outer ones first."""
        parents = await _frame_parents(self)
        return [await _scope_of(self, frame, parents) for frame in parents]

    async def _remote_session(self, frame_id: str) -> str | None:
        """The session of a frame Chromium runs in a process of its own, or None."""
        if frame_id in self._remote:
            return self._remote[frame_id]
        targets = await self._cdp.send("Target.getTargets")
        if not any(
            info["type"] == "iframe" and info["targetId"] == frame_id
            for info in targets["targetInfos"]
        ):
            return None
        attached = await self._cdp.send(
            "Target.attachToTarget", {"targetId": frame_id, "flatten": True}
        )
        session = attached["sessionId"]
        self._remote[frame_id] = session
        self._removers.append(self._cdp.on("Page.frameNavigated", self._remote_navigated, session))
        await self._cdp.send("Page.enable", None, session)
        return session

    async def _sent(self, method: str, params: dict | None, timeout: float) -> dict:
        return await self.send(method, params, timeout=timeout)

    async def _box(self, selector: str):
        """Where the element `selector` finds is on the page; None when there is none."""
        return await self._js(
            _script(f"{BOX}(document.querySelector(SELECTOR))", SELECTOR=selector)
        )

    async def screenshot(
        self,
        path: str | Path | None = None,
        *,
        full_page=False,
        selector: str | None = None,
        format: str = "png",
        quality: int | None = None,
        scale: float | None = None,
    ) -> bytes:
        """A picture of the visible part, the whole page (`full_page`) or one element
        (`selector`), as PNG, JPEG or WebP (`format`, with `quality` 0 to 100), at `scale`
        device pixels per CSS pixel. Written to `path` too when it is given."""
        area = selector or ("full" if full_page else "viewport")
        options = shot({"area": area, "format": format, "quality": quality, "scale": scale})
        await self._to_front()
        data = await capture(self._sent, options, self._box if selector else None)
        if path is not None:
            await asyncio.to_thread(Path(path).write_bytes, data)
        return data

    async def pdf(self, path: str | Path | None = None, **options) -> bytes:
        """The page printed as PDF: format ("A4", "Letter"), landscape, margin, scale,
        background, pages, header and footer; see docs/capture.md. Headless Chrome only."""
        data = await print_pdf(self._sent, pdf_params(options or True))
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
        if self._close_task is None and self._before_close is not None and not self._closed:
            last, self._before_close = self._before_close, None
            with contextlib.suppress(Exception):
                await last(self)
        if self._close_task is None:
            if self._window is not None and self._window.front is self:
                self._window.front = None  # Chromium shows another tab: which, it decides.
            for popup in tuple(self._popups):
                with contextlib.suppress(Exception):
                    await popup.close()
            if self._har is not None:
                self._har.close()
                self._har = None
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


class AsyncFrame(Actions):
    """The document inside an <iframe>, with the page's methods for reading and input.

    Its scripts run in a JavaScript world of their own: they see the frame's document, but
    not the variables of the frame's scripts, and those scripts cannot see them.
    """

    def __init__(self, page: AsyncPage, frame_id: str, session: str, parent: "AsyncFrame | None"):
        self.page = page
        self.id = frame_id
        self.parent = parent
        self._session = session
        self._world: tuple[int, int] | None = None  # (document generation, context id)

    @property
    def _top(self) -> AsyncPage:
        return self.page

    async def _area(self) -> tuple[float, float, float, float]:
        """Where the frame shows in the page's window: its <iframe>'s box, cut to the
        window; the whole window when the frame is out of sight."""
        width, height = await self._view()
        outer: Actions = self.parent or self.page
        owner = await outer._send("DOM.getFrameOwner", {"frameId": self.id})
        quads = (
            await outer._send("DOM.getContentQuads", {"backendNodeId": owner["backendNodeId"]})
        )["quads"]
        if not quads:
            return 0.0, 0.0, width, height
        left, top = await outer._offset()
        xs, ys = [x + left for x in quads[0][0::2]], [y + top for y in quads[0][1::2]]
        box = (max(min(xs), 0), max(min(ys), 0), min(max(xs), width), min(max(ys), height))
        if box[2] - box[0] < 1 or box[3] - box[1] < 1:
            return 0.0, 0.0, width, height
        return box

    @property
    def timeout(self) -> float:
        return self.page.timeout

    @property
    def url(self) -> str:
        return self.page._frames.get(self.id, {}).get("url", "")

    @property
    def name(self) -> str:
        return self.page._frames.get(self.id, {}).get("name", "")

    async def _send(self, method: str, params: dict | None = None, **options) -> dict:
        self.page._check()
        return await self.page._cdp.send(method, params, self._session, **options)

    async def _input(self, method: str, params: dict) -> dict:
        await self.page._to_front()
        return await self.page.send(method, params)  # Input goes to the page as a whole.

    async def _inputs(self, calls: list[tuple[str, dict]]) -> None:
        await self.page._inputs(calls)

    async def _run(self, params: dict, timeout: float | None = None) -> dict:
        """Runtime.evaluate in this frame's world, made anew after its document changed."""
        for attempt in (1, 2):
            generation = self.page._generations.get(self.id, 0)
            if self._world is None or self._world[0] != generation:
                world = await self._send(
                    "Page.createIsolatedWorld", {"frameId": self.id, "worldName": "leanpage"}
                )
                self._world = (generation, world["executionContextId"])
            try:
                return await self._send(
                    "Runtime.evaluate", params | {"contextId": self._world[1]}, timeout=timeout
                )
            except ProtocolError as exc:
                if attempt == 2 or "context" not in str(exc).lower():
                    raise
                self._world = None  # Its document was replaced meanwhile.
        raise AssertionError("unreachable")

    async def evaluate(
        self, expression: str, *, timeout: float | None = None, user_gesture: bool = False
    ) -> Any:
        """Run JavaScript in the frame's document and return its value."""
        params = {
            "expression": expression,
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": user_gesture,
        }
        return value_of(raise_for(await self._run(params, timeout)))

    async def _object(self, expression: str, group: str) -> str | None:
        reply = await self._run({"expression": expression, "objectGroup": group})
        return raise_for(reply).get("objectId")

    async def _offset(self) -> tuple[float, float]:
        if self._session == self.page.session_id:
            return 0.0, 0.0  # In the page's process, positions are already the page's.
        if self.parent is not None and self.parent._session == self._session:
            return await self.parent._offset()
        # The top of an out-of-process frame: where its <iframe> shows it in the parent.
        outer: Actions = self.parent or self.page
        owner = await outer._send("DOM.getFrameOwner", {"frameId": self.id})
        model = await outer._send("DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]})
        left, top = await outer._offset()
        return left + model["model"]["content"][0], top + model["model"]["content"][1]

    async def _settled(self) -> None:
        if self._session == self.page.session_id:
            return  # The page's own process finds its elements itself.
        # Chromium routes input to a frame in another process by a map of the screen that
        # is redrawn with the next frames; right after a scroll it still shows the old one.
        both = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
        await asyncio.gather(self.page.evaluate(both), self.evaluate(both))

    async def frame(
        self,
        selector: str | None = None,
        *,
        name: str | None = None,
        url: str | None = None,
        timeout: float | None = None,
    ) -> "AsyncFrame":
        """A frame inside this one; see `AsyncPage.frame`."""
        return await _find_frame(self.page, self, selector, name, url, timeout)

    def __repr__(self) -> str:
        return f"<AsyncFrame {self.name or self.id} {self.url}>"


async def _frame_parents(page: AsyncPage) -> dict[str, str | None]:
    """Every frame of the page but its own, outer ones first: id -> id of its parent. What the
    page knows of each is brought up to date: a frame that was still loading had no address yet,
    and of one that has moved to another process the page itself hears no more."""
    parents: dict[str, str | None] = {}
    before = dict(page._generations)

    def note(frame: dict) -> None:
        if page._generations.get(frame["id"]) == before.get(frame["id"]):
            page._frames[frame["id"]] = frame
        else:  # An event has told of a later document meanwhile.
            page._frames.setdefault(frame["id"], frame)

    def walk(node: dict) -> None:
        for child in node.get("childFrames", ()):
            frame = child["frame"]
            parents[frame["id"]] = frame.get("parentId")
            note(frame)
            walk(child)

    walk((await page.send("Page.getFrameTree"))["frameTree"])
    # Frames from other sites in processes of their own, and the frames inside those.
    targets = (await page._cdp.send("Target.getTargets"))["targetInfos"]
    known = {page._frame_id, *parents}
    added = True
    while added:
        added = False
        for info in targets:
            frame_id = info["targetId"]
            if info["type"] != "iframe" or frame_id in known:
                continue
            parent = info.get("parentFrameId")
            if parent in known:
                parents[frame_id] = parent
                known.add(frame_id)
                added = True
                note(page._frames.get(frame_id, {"id": frame_id}) | {"url": info.get("url", "")})
                session = await page._remote_session(frame_id)
                if session:
                    tree = await page._cdp.send("Page.getFrameTree", None, session)
                    note(tree["frameTree"]["frame"])
                    walk(tree["frameTree"])
                    known.update(parents)
    return parents


async def _scope_of(page: AsyncPage, frame_id: str, parents: dict) -> AsyncFrame:
    parent_id = parents.get(frame_id)
    parent = None
    if parent_id and parent_id != page._frame_id and parent_id in parents:
        parent = await _scope_of(page, parent_id, parents)
    session = await page._remote_session(frame_id)
    if session is None:
        session = parent._session if parent else page.session_id
    return AsyncFrame(page, frame_id, session, parent)


async def _find_frame(page, scope, selector, name, url, timeout) -> AsyncFrame:
    if sum(item is not None for item in (selector, name, url)) != 1:
        raise ValueError("Give exactly one of selector, name or url")
    async with compat.timeout(page.timeout if timeout is None else timeout):
        while True:
            if selector is not None:
                found = await _frame_by_selector(page, scope, selector)
                if found:
                    return found
            else:
                parents = await _frame_parents(page)
                for frame_id in parents:
                    frame = page._frames.get(frame_id, {})
                    address = frame.get("url", "")
                    if name is not None and frame.get("name") != name:
                        continue
                    if (
                        url is not None
                        and url not in address
                        and not fnmatch.fnmatchcase(address, url)
                    ):
                        continue
                    candidate = await _scope_of(page, frame_id, parents)
                    if isinstance(scope, AsyncFrame) and not _inside(candidate, scope):
                        continue
                    return candidate
            await asyncio.sleep(0.05)


def _inside(frame: AsyncFrame, outer: AsyncFrame) -> bool:
    while frame.parent is not None:
        if frame.parent.id == outer.id:
            return True
        frame = frame.parent
    return False


async def _frame_by_selector(page, scope, selector: str) -> AsyncFrame | None:
    """The frame shown by the element `selector` in `scope`, once it has one."""
    group = f"leanpage-frame-{id(scope)}"
    try:
        element = await scope._object(query(selector), group)  # CSS, text=, role=, xpath=
        if element is None:
            return None
        node = (await scope._send("DOM.describeNode", {"objectId": element}))["node"]
    finally:
        await scope._release(group)
    if node.get("nodeName") not in {"IFRAME", "FRAME"}:
        raise LeanpageError(f"{selector!r} is a <{node.get('localName')}>, not an <iframe>")
    frame_id = node.get("frameId")
    if not frame_id:
        return None  # Not attached yet.
    if frame_id not in page._frames:
        # Its name and address come with its first document, which may be still to come:
        # until then the frame tree tells them.
        await _frame_parents(page)
        if frame_id not in page._frames:
            return None  # Not in the tree yet.
    session = await page._remote_session(frame_id)
    if session is None:
        session = scope._session if isinstance(scope, AsyncFrame) else page.session_id
    return AsyncFrame(page, frame_id, session, scope if isinstance(scope, AsyncFrame) else None)


def _wait_until_check(wait_until: str) -> None:
    if wait_until not in {"domcontentloaded", "load", "commit", "networkidle", "settled"}:
        raise ValueError(
            "wait_until must be domcontentloaded, load, commit, networkidle or settled"
        )


async def _discover(cdp) -> None:
    """Have Chromium tell of new pages: once per connection. Nobody listens otherwise, and
    events nobody listens to are dropped unparsed."""
    task = getattr(cdp, "_discovering", None)
    if task is None:

        async def start():
            try:
                await cdp.send(
                    "Target.setDiscoverTargets", {"discover": True, "filter": [{"type": "page"}]}
                )
            except ProtocolError:  # An older Chromium without filters.
                await cdp.send("Target.setDiscoverTargets", {"discover": True})

        task = cdp._discovering = asyncio.ensure_future(start())
    try:
        await asyncio.shield(task)
    except BaseException:
        if task.done() and (task.cancelled() or task.exception() is not None):
            cdp._discovering = None
        raise


class _Window:
    """The tabs of one window: only the one in front takes input at once."""

    __slots__ = ("front",)

    def __init__(self):
        self.front = None


class _PopupWaiter:
    def __init__(self, page, timeout: float):
        self.page = page
        self.timeout = timeout
        self.found: asyncio.Future = asyncio.get_running_loop().create_future()
        self.remove = None

    async def prepare(self) -> None:
        await _discover(self.page._cdp)
        self.remove = self.page._cdp.on("Target.targetCreated", self._created)

    def _created(self, event: dict) -> None:
        info = event.get("targetInfo", {})
        if (
            info.get("type") == "page"
            and info.get("openerId") == self.page.target_id
            and not self.found.done()
        ):
            self.found.set_result(info["targetId"])

    async def wait(self):
        try:
            async with compat.timeout(self.timeout):
                target = await asyncio.shield(self.found)
            popup = await self.page._adopt(target)
            self.page._popups.add(popup)
            # Opened as a tab of the same window, it is in front and its opener behind.
            window = self.page._window or _Window()
            self.page._window = popup._window = window
            window.front = popup
            return popup
        finally:
            self.cancel()

    def cancel(self) -> None:
        if self.remove is not None:
            self.remove()
            self.remove = None


@dataclass(frozen=True)
class PageDownload:
    """A file a page downloaded: where it is, where it came from, the name the site gave
    it, and its size in bytes."""

    path: Path
    url: str
    filename: str
    size: int


class _DownloadWaiter:
    # Contexts that take downloads right now, and how many waiters each: the last one to
    # go refuses them again.
    open: dict = {}

    def __init__(self, page, path, timeout: float):
        self.page = page
        self.path = Path(path) if path is not None else None
        self.timeout = timeout
        self.folder = Path(tempfile.mkdtemp(prefix="leanpage-download-"))
        self.context = None
        self.guid = None
        self.begun = None
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.removers: list = []

    async def prepare(self) -> None:
        cdp = self.page._cdp
        info = await cdp.send("Target.getTargetInfo", {"targetId": self.page.target_id})
        self.context = info["targetInfo"].get("browserContextId")
        key = (id(cdp), self.context)
        self.removers = [
            cdp.on("Browser.downloadWillBegin", self._begins),
            cdp.on("Browser.downloadProgress", self._progress),
        ]
        _DownloadWaiter.open[key] = _DownloadWaiter.open.get(key, 0) + 1
        params = {
            "behavior": "allowAndName",
            "downloadPath": str(self.folder),
            "eventsEnabled": True,
        }
        if self.context:
            params["browserContextId"] = self.context
        await cdp.send("Browser.setDownloadBehavior", params)

    def _begins(self, event: dict) -> None:
        page = self.page
        mine = event.get("frameId") in {page._frame_id, *page._frames}
        if self.guid is None and mine:
            self.guid = event["guid"]
            self.begun = event

    def _progress(self, event: dict) -> None:
        if event.get("guid") != self.guid or self.done.done():
            return
        if event.get("state") == "completed":
            self.done.set_result(event)
        elif event.get("state") == "canceled":
            self.done.set_exception(LeanpageError(f"The download of {self.begun['url']} stopped"))

    async def wait(self) -> PageDownload:
        try:
            async with compat.timeout(self.timeout):
                await asyncio.shield(self.done)
            name = Path(self.begun.get("suggestedFilename") or "download").name or "download"
            target = self.path or self.folder / name
            if target.is_dir():
                target = target / name
            await asyncio.to_thread(shutil.move, str(self.folder / self.guid), str(target))
            size = (await asyncio.to_thread(target.stat)).st_size
            return PageDownload(target, self.begun["url"], name, size)
        finally:
            await self._close()

    async def _close(self) -> None:
        for remove in self.removers:
            remove()
        self.removers = []
        cdp = self.page._cdp
        key = (id(cdp), self.context)
        left = _DownloadWaiter.open.get(key, 0) - 1
        if left > 0:
            _DownloadWaiter.open[key] = left
        else:
            _DownloadWaiter.open.pop(key, None)
            params = {"behavior": "deny"}
            if self.context:
                params["browserContextId"] = self.context
            with contextlib.suppress(LeanpageError, TimeoutError):
                await cdp.send("Browser.setDownloadBehavior", params, timeout=5)
        if self.path is not None:  # The file is where it was asked for: the folder can go.
            await asyncio.to_thread(shutil.rmtree, self.folder, True)

    def cancel(self) -> None:
        spawn = asyncio.ensure_future(self._close())
        spawn.add_done_callback(lambda task: task.cancelled() or task.exception())
