"""`AsyncSession` and `Session`: page loads shaped like an HTTP client call.

    async with AsyncSession(proxy="http://user:password@host:8080", timeout=30) as session:
        response = await session.get("https://example.com")
        response.status_code, response.text

    with Session(proxy="http://user:password@host:8080", timeout=30) as session:
        response = session.get("https://example.com")

One hidden Chromium serves every session of the process. A session is an isolated browser
context with its own cookies, cache and proxy. A request takes a tab for one page load;
the tab is then emptied and kept briefly for the session's next request. Chromium starts
with the first request and is stopped, and its temporary profile removed, when the last
session closes.
"""

import asyncio
import contextlib
import json as json_module
import logging
import threading
import time
from collections import Counter, OrderedDict
from urllib.parse import urldefrag, urlencode, urlsplit

from .blocking import FAST_RESOURCES, TRACKERS
from .engine import Engine, create, engine_for_running_loop, spawn
from .errors import (
    BrowserClosedError,
    LeanpageError,
    NavigationError,
    ProxyError,
    RequestTimeout,
)
from .proxy import Proxy
from .proxypool import ProxyPool
from .response import Response, decode
from .retry import RateLimit, Retry, is_transient
from .tab import BLOCKABLE, LIFECYCLE, Plan, Tab, fold

log = logging.getLogger("leanpage")

MODES = ("full", "fast", "raw")
_FULL_RESOURCES = frozenset({"Image", "Media", "Font"})
# Contexts kept per session when it rotates through a large proxy pool. Each holds the
# cookies of one proxy; beyond this the least recently used idle one is dropped.
_MAX_CONTEXTS = 64
# Addresses remembered per session, as hashes (about 50 bytes each), to know what may be in
# its cache. Beyond this every page request is treated as a revisit: still correct, it
# merely adds one header. A collision has the same harmless effect.
_SEEN_LIMIT = 10_000
# Answers that say "not you": they count against the proxy that received them.
_REFUSED = frozenset({403, 407, 429})
_SESSION_OPTIONS = frozenset(
    {
        "proxy",
        "proxies",
        "headers",
        "timeout",
        "verify",
        "mode",
        "wait_until",
        "block_resources",
        "block_urls",
        "fresh",
        "retry",
        "rate_limit",
        "viewport",
        "impersonate",
    }
)
_RENDER_ONLY = ("wait_for", "evaluate", "screenshot", "pdf", "viewport")


def _seconds(timeout) -> float:
    value = float(sum(timeout) if isinstance(timeout, (tuple, list)) else timeout)
    if value <= 0:
        raise ValueError("timeout must be positive")
    return value


def _mode(value: str) -> str:
    if value not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    return value


def _wait_until(value: str | None) -> str | None:
    if value is not None and value not in LIFECYCLE:
        raise ValueError(f"wait_until must be one of {sorted(LIFECYCLE)}")
    return value


def _blocked(kinds) -> frozenset | None:
    if kinds is None:
        return None
    chosen = frozenset(kinds)
    if not chosen <= BLOCKABLE:
        raise ValueError(f"block_resources must contain only {sorted(BLOCKABLE)}")
    return chosen


def _urls(patterns) -> tuple[str, ...] | None:
    if patterns is None:
        return None
    if isinstance(patterns, str):
        patterns = (patterns,)
    return tuple(str(pattern) for pattern in patterns)


def _viewport(size) -> tuple[int, int] | None:
    if size is None:
        return None
    width, height = (int(side) for side in size)
    if width < 1 or height < 1:
        raise ValueError("viewport must be (width, height) in positive pixels")
    return width, height


def _proxies(proxy, proxies) -> tuple[Proxy | None, ProxyPool | None]:
    source = proxy if proxy is not None else proxies
    if isinstance(source, dict):  # The requests/curl_cffi form.
        source = source.get("https") or source.get("http") or source.get("all")
    if source is None or source == "":
        return None, None
    if isinstance(source, ProxyPool):
        if not len(source):
            raise ValueError("The proxy pool is empty")  # Never a silent direct connection.
        return None, source
    if isinstance(source, str):
        single = Proxy.lenient(source)
        single.validate_browser()
        return single, None
    pool = ProxyPool(source)
    if not len(pool):
        raise ValueError("The proxy list is empty")
    return None, pool


class AsyncSession:
    """An isolated browser identity: its own cookies, cache and proxy.

    proxy            one proxy, a list of them, or a `ProxyPool` to rotate through.
                     "http://user:password@host:port", "host:port:user:password",
                     "socks5://host:port" (Chromium has no SOCKS authentication).
                     `proxies={"https": ...}` also works. None means a direct connection.
    headers          sent with the page request itself, not with its subresources.
    timeout          seconds for one attempt. Waiting for a free tab is not counted.
    verify           False accepts invalid TLS certificates.
    mode             how much of a browser each request uses:
                     "full"  the page is loaded and its scripts run; read at `load`. Default.
                     "fast"  the same, but read as soon as the HTML is parsed and its scripts
                             ran, and without stylesheets, images, fonts, media and trackers.
                     "raw"   nothing is rendered: the bytes the server sent, fetched by the
                             browser's network stack with this session's cookies and proxy.
    wait_until       "load", "domcontentloaded", "networkidle" or "commit".
                     Default: "load"; in fast mode "domcontentloaded", except for a request
                     that takes a screenshot or a PDF.
    block_resources  resource types that are never downloaded. Default: images, media and
                     fonts; in fast mode also stylesheets.
    block_urls       URL patterns (`*` and `?` wildcards) that are never requested.
                     Default: none; in fast mode `leanpage.TRACKERS`.
    fresh            True (default): an address this session has loaded before is asked for
                     again, like a page being refreshed, instead of being answered from the
                     browser's cache. Scripts and stylesheets still come from the cache.
                     False leaves it to the cache whenever the server allowed caching.
    retry            a number of extra attempts, or a `Retry` with your own rules.
    rate_limit       page loads per second and host, or a `RateLimit` shared by sessions.
    viewport         (width, height) of the page in CSS pixels.
    impersonate      accepted for curl_cffi compatibility and ignored: this is a real Chromium.
    """

    def __init__(
        self,
        *,
        proxy=None,
        proxies=None,
        headers=None,
        timeout=30.0,
        verify: bool = True,
        mode: str = "full",
        wait_until: str | None = None,
        block_resources=None,
        block_urls=None,
        fresh: bool = True,
        retry=0,
        rate_limit=None,
        viewport=None,
        impersonate=None,
    ):
        self._mode = _mode(mode)
        self._wait_until = _wait_until(wait_until)
        self._blocked = _blocked(block_resources)
        self._block_urls = _urls(block_urls)
        self._fresh = bool(fresh)
        self._seen: set[int] = set()  # Hashes of addresses that may be in its cache.
        self._proxy, self._pool = _proxies(proxy, proxies)
        self._headers = fold(headers)
        self._timeout = _seconds(timeout)
        self._verify = verify
        self._retry = Retry.of(retry)
        self._rate = RateLimit.of(rate_limit)
        self._viewport = _viewport(viewport)
        self._engine: Engine | None = None
        self._contexts: OrderedDict[Proxy | None, str] = OrderedDict()
        self._busy: Counter = Counter()
        self._bound = 0
        self._lock = asyncio.Lock()
        self._tabs: set[Tab] = set()
        self._closed = False
        self._closing: asyncio.Task | None = None

    def _attach(self) -> Engine:
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        if self._engine is None:
            self._engine = engine_for_running_loop()
            self._engine.sessions.add(self)
        elif self._engine.loop is not asyncio.get_running_loop():
            raise RuntimeError("Use an AsyncSession from one event loop only")
        return self._engine

    async def _context(self, engine: Engine, cdp, proxy: Proxy | None) -> str:
        if self._bound != engine.generation:
            self._contexts.clear()  # They died with the Chromium that held them.
            self._bound = engine.generation
        if proxy in self._contexts:
            self._contexts.move_to_end(proxy)
            return self._contexts[proxy]
        async with self._lock:
            if proxy in self._contexts:
                return self._contexts[proxy]
            params: dict = {"disposeOnDetach": True, "proxyServer": "direct://"}
            if proxy:
                params |= {"proxyServer": proxy.server, "proxyBypassList": "<-loopback>"}
            created = await create(
                cdp,
                "Target.createBrowserContext",
                params,
                lambda result: (
                    "Target.disposeBrowserContext",
                    {"browserContextId": result["browserContextId"]},
                ),
            )
            context = created["browserContextId"]
            try:
                await cdp.send(
                    "Browser.setDownloadBehavior",
                    {"behavior": "deny", "browserContextId": context},
                )
            except BaseException:
                self._dispose(engine, cdp, context)
                raise
            self._contexts[proxy] = context
            for old in tuple(self._contexts):
                if len(self._contexts) <= _MAX_CONTEXTS:
                    break
                if old != proxy and not self._busy[old]:
                    self._dispose(engine, cdp, self._contexts.pop(old))
            return context

    @staticmethod
    def _dispose(engine: Engine, cdp, context: str) -> None:
        engine.forget((context,))
        if not cdp._closed:
            spawn(
                cdp.send("Target.disposeBrowserContext", {"browserContextId": context}, timeout=5)
            )

    def _plan(self, method: str, url: str, options: dict) -> Plan:
        options = dict(options)
        options.pop("impersonate", None)
        params = options.pop("params", None)
        headers = options.pop("headers", None)
        data = options.pop("data", None)
        json = options.pop("json", None)
        timeout = options.pop("timeout", None)
        mode = _mode(options.pop("mode", None) or self._mode)
        wait_until = _wait_until(options.pop("wait_until", None)) or self._wait_until
        wait_for = options.pop("wait_for", None)
        verify = options.pop("verify", None)
        blocked = _blocked(options.pop("block_resources", None))
        block_urls = _urls(options.pop("block_urls", None))
        fresh = options.pop("fresh", None)
        viewport = options.pop("viewport", None)
        evaluate = options.pop("evaluate", None)
        screenshot = options.pop("screenshot", False)
        pdf = bool(options.pop("pdf", False))
        if options:
            raise TypeError(f"Unknown request option(s): {', '.join(sorted(options))}")

        if urlsplit(url).scheme not in {"http", "https"}:
            raise ValueError("The URL must be http(s)")
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params, doseq=True)
        if screenshot in (True, "viewport"):
            screenshot = "viewport"
        elif screenshot == "full":
            pass
        elif not screenshot:
            screenshot = None
        else:
            raise ValueError('screenshot must be True, "viewport" or "full"')
        if mode == "raw":
            asked = {
                "wait_for": wait_for,
                "evaluate": evaluate,
                "screenshot": screenshot,
                "pdf": pdf,
                "viewport": viewport,
            }
            unusable = [name for name in _RENDER_ONLY if asked[name]]
            if unusable:
                raise ValueError(
                    f"{', '.join(unusable)} need a rendered page; raw mode does not render"
                )
        sent = self._headers | fold(headers)
        body = None
        if json is not None:
            body = json_module.dumps(json).encode("utf-8")
            sent.setdefault("content-type", ("Content-Type", "application/json"))
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                body = bytes(data)
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = urlencode(data, doseq=True).encode("ascii")
            form = ("Content-Type", "application/x-www-form-urlencoded")
            sent.setdefault("content-type", form)
        if body is not None and method == "GET":
            raise ValueError("A GET request cannot carry a body; use post()")
        referer = sent.pop("referer", None)
        if (
            (self._fresh if fresh is None else fresh)
            and method == "GET"
            and "cache-control" not in sent
            and (len(self._seen) > _SEEN_LIMIT or hash(urldefrag(url)[0]) in self._seen)
        ):
            # What a browser sends when a page is refreshed: ask the server, do not trust
            # the cached copy. A first visit is left exactly as Chromium makes it.
            sent["cache-control"] = ("Cache-Control", "max-age=0")

        # What the request says wins, then the session, then what the mode implies.
        fast = mode == "fast"
        picture = bool(screenshot or pdf)
        if blocked is None:
            blocked = self._blocked
        if blocked is None:
            if picture:
                blocked = frozenset()  # A picture of a page without its images helps nobody.
            else:
                blocked = FAST_RESOURCES if fast else _FULL_RESOURCES
        if block_urls is None:
            block_urls = self._block_urls
        if block_urls is None:
            block_urls = TRACKERS if fast else ()
        return Plan(
            method=method,
            url=url,
            headers=sent,
            body=body,
            referer=referer[1] if referer else None,
            verify=self._verify if verify is None else bool(verify),
            timeout=self._timeout if timeout is None else _seconds(timeout),
            mode=mode,
            # Content is ready at DOMContentLoaded; a picture of the page needs it loaded.
            wait_until=wait_until or ("domcontentloaded" if fast and not picture else "load"),
            wait_for=wait_for,
            blocked=blocked,
            block_urls=block_urls,
            viewport=None
            if mode == "raw"
            else self._viewport
            if viewport is None
            else _viewport(viewport),
            evaluate=evaluate,
            screenshot=screenshot,
            pdf=pdf,
        )

    async def request(self, method: str, url: str, *, retry=None, **options) -> Response:
        """Load `url` and return what came back.

        params, headers, data, json   as in any HTTP client; `data`/`json` need `post`.
        mode, timeout, wait_until, verify, block_resources, block_urls, fresh, viewport,
        retry                         override the session's setting for this request.
        wait_for    a CSS selector that must appear after `wait_until` was reached.
        evaluate    JavaScript run in the loaded page; its value becomes `response.result`.
                    A promise is awaited. A script that throws raises `JavaScriptError`.
        screenshot  True for the visible part, "full" for the whole page: `response.screenshot`.
        pdf         True: `response.pdf`. Headless only.

        Screenshots and PDFs load images and fonts unless `block_resources` says otherwise.
        The last four options need a rendered page and are rejected in raw mode.

        Raises `RequestTimeout` when no document arrives in time. When it has arrived but
        the page did not finish (`wait_until`, `wait_for`), what is rendered so far is
        returned with `response.complete == False`.
        """
        plan = self._plan(method.upper(), url, options)
        policy = self._retry if retry is None else Retry.of(retry)
        repeatable = plan.method in policy.methods
        host = urlsplit(plan.url).hostname or ""
        engine = self._attach()
        tried: list[Proxy] = []
        attempt = 0
        revived = False
        while True:
            attempt += 1
            proxy = self._pool._pick(tried) if self._pool else self._proxy
            if self._rate:
                await self._rate.wait(host)
            try:
                response = await self._load(engine, plan, proxy)
            except BrowserClosedError:
                # Chromium itself died (crash, OOM kill). The next connect() starts a new
                # one; a GET is safe to repeat there, anything else is the caller's call.
                if self._closed or engine.alive or plan.method != "GET" or revived:
                    raise
                revived = True
                attempt -= 1
                log.warning("Chromium exited; repeating GET %s on a new one", plan.url)
                continue
            except (NavigationError, RequestTimeout) as error:
                if proxy and self._pool and is_transient(error):
                    self._pool._report(proxy, False)
                if attempt > policy.total or not repeatable or not policy.covers_error(error):
                    if attempt > 1:
                        error.add_note(f"leanpage: gave up after {attempt} attempts")
                    raise
                log.info("Attempt %d for %s failed: %s", attempt, plan.url, error)
                tried.append(proxy)
                await asyncio.sleep(policy.pause(attempt))
                continue
            if proxy and self._pool:
                accepted = response.status_code not in _REFUSED
                self._pool._report(proxy, accepted, response.elapsed)
            response.attempts = attempt
            response.proxy = proxy.label if proxy else None
            if response.status_code not in policy.statuses or attempt > policy.total:
                return response
            if not repeatable:
                return response
            log.info("Attempt %d for %s answered %d", attempt, plan.url, response.status_code)
            tried.append(proxy)
            await asyncio.sleep(policy.pause(attempt, response.headers.get("retry-after")))

    async def _load(self, engine: Engine, plan: Plan, proxy: Proxy | None) -> Response:
        await engine.take_slot((id(self), proxy))
        tab: Tab | None = None
        reusable = False
        self._busy[proxy] += 1
        try:
            cdp = await engine.connect()
            context = await self._context(engine, cdp, proxy)
            started = time.perf_counter()
            complete = True
            try:
                async with asyncio.timeout(plan.timeout) as budget:
                    tab = await engine.checkout(context, lambda: Tab(cdp, context, proxy, self))
                    self._tabs.add(tab)
                    # Reading the browser's own User-Agent is part of its start, which no
                    # timeout counts. It runs while the first tab opens; waiting for the
                    # rest of it does not use up this request's budget.
                    clock = asyncio.get_running_loop().time
                    before = clock()
                    identity = await engine.identity()
                    budget.reschedule(budget.when() + (clock() - before))
                    await tab.prepare(plan, identity)
                    await tab.navigate()
                    await tab.wait()
            except TimeoutError:
                if tab is None or not tab.committed:
                    message = f"No document from {plan.url} within {plan.timeout:g} s"
                    raise RequestTimeout(message) from None
                complete = False
                await tab.stop()
            if tab.status == 407 and proxy:
                raise ProxyError(f"The proxy rejected the credentials (407) for {plan.url}")
            elapsed = time.perf_counter() - started
            status, headers = tab.status, tab.response_headers
            if plan.mode == "raw":
                body = tab.body or b""
                text = decode(body, headers.get("content-type", ""))
                response = Response(
                    tab.final_url or plan.url, status, headers, text, elapsed, mode="raw", body=body
                )
            elif tab.bodyless:
                response = Response(
                    plan.url, status, headers, "", elapsed, complete, mode=plan.mode
                )
            else:
                result = await tab.evaluate() if plan.evaluate is not None else None
                final, text = await tab.snapshot()
                elapsed = time.perf_counter() - started
                response = Response(final, status, headers, text, elapsed, complete, mode=plan.mode)
                response.result = result
                if plan.screenshot:
                    response.screenshot = await tab.screenshot()
                if plan.pdf:
                    response.pdf = await tab.pdf()
            if plan.method == "GET" and len(self._seen) <= _SEEN_LIMIT:
                visited = (urldefrag(plan.url)[0], urldefrag(response.url)[0])
                self._seen.update(hash(address) for address in visited)
            # A page that was still loading is in an unknown state: that tab is not kept.
            reusable = complete
            return response
        except (LeanpageError, TimeoutError) as error:
            # Whatever the tab reported while dying, the cause is what ended it.
            if tab is not None and tab.failure is not None and error is not tab.failure:
                raise tab.failure from error
            raise
        finally:
            self._busy[proxy] -= 1
            if tab is None:
                engine.slots.release()
            else:
                self._tabs.discard(tab)
                engine.give_back(tab, reusable)

    async def get(self, url: str, **options) -> Response:
        return await self.request("GET", url, **options)

    async def post(self, url: str, **options) -> Response:
        return await self.request("POST", url, **options)

    async def warm(self) -> None:
        """Start Chromium and this session's context now instead of with the first request.

        Call it while your service starts, and the first request is as fast as the rest.
        With a proxy pool the context of the first proxy in turn is prepared.
        """
        engine = self._attach()
        cdp = await engine.connect()
        proxy = self._pool._pick() if self._pool else self._proxy
        await self._context(engine, cdp, proxy)
        await engine.identity()

    async def get_cookies(self) -> list[dict]:
        """This session's cookies as Chromium reports them (name, value, domain, path, ...).

        With a proxy pool every proxy has its own cookie jar; all of them are returned.
        """
        engine = self._engine
        if not (engine and engine.alive and self._bound == engine.generation):
            return []
        cookies: list[dict] = []
        for context in tuple(self._contexts.values()):
            result = await engine.cdp.send("Storage.getCookies", {"browserContextId": context})
            cookies.extend(result["cookies"])
        return cookies

    async def close(self) -> None:
        """Drop this session's tabs, cookies and cache. The last close stops Chromium."""
        if self._closing is None:
            self._closed = True
            self._closing = asyncio.ensure_future(self._close())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await asyncio.shield(self._closing)  # Finish cleaning up, then honour the cancel.
            raise

    async def _close(self) -> None:
        for tab in tuple(self._tabs):
            tab.abort(BrowserClosedError("Session was closed during the request"))
        engine = self._engine
        if engine is None:
            return
        contexts = tuple(self._contexts.values())
        self._contexts.clear()
        try:
            if contexts and engine.alive and self._bound == engine.generation:
                engine.forget(contexts)
                await asyncio.gather(
                    *(
                        engine.cdp.send(
                            "Target.disposeBrowserContext",
                            {"browserContextId": context},
                            timeout=5,
                        )
                        for context in contexts
                    ),
                    return_exceptions=True,
                )
        finally:
            await engine.release(self)

    async def __aenter__(self) -> "AsyncSession":
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        return self

    async def __aexit__(self, *_) -> None:
        await self.close()


class _Worker:
    """The one background event loop behind every blocking Session of the process.

    One loop means one engine, so blocking sessions share a Chromium exactly like async ones.
    The thread lives while a Session is open. It is a daemon: a Session nobody closed must
    not keep the interpreter from exiting, and the exit hook then stops Chromium itself.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._users = 0
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None

    def acquire(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                ready = threading.Event()

                def serve() -> None:
                    with asyncio.Runner() as runner:  # Cancels leftovers and joins helpers.
                        self._loop = runner.get_loop()
                        self._stop = asyncio.Event()
                        ready.set()
                        runner.run(self._stop.wait())

                self._users = 0
                self._thread = threading.Thread(target=serve, name="leanpage-sessions", daemon=True)
                self._thread.start()
                ready.wait()
            self._users += 1
            return self._loop

    def release(self) -> None:
        with self._lock:
            self._users -= 1
            if self._users > 0 or self._thread is None:
                return
            thread, self._thread = self._thread, None
            with contextlib.suppress(RuntimeError):  # The loop is already gone.
                self._loop.call_soon_threadsafe(self._stop.set)
            thread.join(timeout=10)


_worker = _Worker()


class Session:
    """Blocking twin of `AsyncSession`: the same options, methods and `Response`.

        with Session(proxy="http://user:password@host:8080", timeout=30) as session:
            response = session.get("https://example.com")

    Every Session of the process shares one Chromium, driven by one background thread.
    Sessions may be used from many threads at once; `max_pages` still bounds open tabs.
    """

    def __init__(self, **options):
        self._async = AsyncSession(**options)  # Rejects bad options before any thread starts.
        self._lock = threading.Lock()
        self._closed = False
        self._loop = _worker.acquire()

    def _call(self, coroutine):
        if self._closed:
            coroutine.close()
            raise BrowserClosedError("Session is closed; create a new one")
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()  # Ctrl+C in the waiting thread must also end the page load.
            raise

    def request(self, method: str, url: str, **options) -> Response:
        """See `AsyncSession.request` for the options."""
        return self._call(self._async.request(method, url, **options))

    def get(self, url: str, **options) -> Response:
        return self._call(self._async.request("GET", url, **options))

    def post(self, url: str, **options) -> Response:
        return self._call(self._async.request("POST", url, **options))

    def warm(self) -> None:
        """Start Chromium now instead of with the first request."""
        self._call(self._async.warm())

    def get_cookies(self) -> list[dict]:
        return self._call(self._async.get_cookies())

    def close(self) -> None:
        """Drop this session's tabs, cookies and cache. The last close stops Chromium."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            asyncio.run_coroutine_threadsafe(self._async.close(), self._loop).result()
        finally:
            _worker.release()

    def __enter__(self) -> "Session":
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        return self

    def __exit__(self, *_) -> None:
        self.close()


def _one_shot(method: str, url: str, options: dict) -> Response:
    chosen = {name: options.pop(name) for name in tuple(options) if name in _SESSION_OPTIONS}
    with Session(**chosen) as session:
        return session.request(method, url, **options)


def get(url: str, **options) -> Response:
    """One blocking page load: starts Chromium, loads, stops it. Takes session and request
    options alike. For more than a few pages, keep a `Session` open instead."""
    return _one_shot("GET", url, options)


def post(url: str, **options) -> Response:
    """One blocking POST navigation; see `get`."""
    return _one_shot("POST", url, options)
