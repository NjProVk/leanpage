import asyncio
import contextlib
import itertools
import time
from collections.abc import Iterable
from http.cookiejar import Cookie
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from . import compat
from .document import Document
from .downloads import Download
from .errors import BrowserClosedError
from .fingerprint import Fingerprint
from .fonts import FontPreferences
from .page import AsyncPage, scoped_script
from .proxy import Proxy
from .relay import Relay, Resolver


def _curl_dns(resolver: Resolver) -> dict:
    """curl's options for the caller's DNS servers: DNS over HTTPS if one is given."""
    secure = [server[1] for server in resolver.servers if server[0] == "https"]
    if secure:
        return {CurlOpt.DOH_URL: secure[0].encode()}
    plain = [
        f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        for _kind, host, port in resolver.servers
    ]
    return {CurlOpt.DNS_SERVERS: ",".join(plain).encode()}


class AsyncBrowser:
    """HTTP sessions are cheap; Chromium is started only by new_page()/open()."""

    def __init__(
        self,
        *,
        privacy: bool | Literal["extended"] = False,
        fingerprint: Fingerprint | None = None,
        seed: int | str | None = None,
        proxy: str | None = None,
        headless: bool = True,
        auto_turnstile: bool = False,
        turnstile_timeout: float = 30.0,
        executable=None,
        timeout: float = 30.0,
        concurrency: int = 20,
        impersonate: str = "chrome",
        block_resources: tuple[str, ...] = ("Image", "Media", "Font"),
        temp_dir: str | Path | None = None,
        cleanup: bool = True,
        init_scripts: Iterable[str] = (),
        font_preferences: FontPreferences | None = None,
        extensions: Iterable[str | Path] = (),
        file_filter=None,
        dialogs="accept",
        dns=None,
        humanize: bool = False,
    ):
        if timeout <= 0 or concurrency < 1:
            raise ValueError("timeout and concurrency must be positive")
        if not isinstance(auto_turnstile, bool) or turnstile_timeout <= 0:
            raise ValueError(
                "auto_turnstile must be True/False; turnstile_timeout must be positive"
            )
        allowed = {"Image", "Media", "Font", "Stylesheet", "Script", "Other"}
        if not set(block_resources) <= allowed:
            raise ValueError(f"block_resources must contain only {sorted(allowed)}")
        if privacy not in {False, True, "extended"}:
            raise ValueError("privacy must be False, True or 'extended'")
        protection = "extended" if privacy == "extended" else "standard"
        self.fingerprint = fingerprint or (
            Fingerprint.generate(seed, protection=protection) if privacy else None
        )
        self.proxy = Proxy.parse(proxy) if proxy else None
        # Pages give input with a person's paths and timing; each page can change it.
        self.humanize = bool(humanize)
        self._seed = seed  # With a seed, each page moves the mouse the same way every run.
        self._seeds = itertools.count()
        # DNS servers instead of the system's: "1.1.1.1", a list, or "https://.../dns-query".
        self.resolver = Resolver(dns) if dns else None
        self._relay: Relay | None = None  # Only in a pool: the pool's processes are shared.
        self.timeout = timeout
        self.concurrency = concurrency
        self.impersonate = impersonate
        self.headless = headless
        self.auto_turnstile = auto_turnstile
        self.turnstile_timeout = turnstile_timeout
        self.executable = executable
        self.block_resources = tuple(block_resources)
        self.temp_dir = temp_dir
        self.cleanup = cleanup
        self.font_preferences = font_preferences
        self.extensions = tuple(extensions)
        if file_filter is not None and not callable(file_filter):
            raise TypeError("file_filter must be a function that takes a file:// address")
        if dialogs is not None and not callable(dialogs) and dialogs not in {"accept", "dismiss"}:
            raise ValueError('dialogs must be "accept", "dismiss", None or a function')
        # Asked about every file:// request of every page and popup this browser attaches:
        # True lets it through, False refuses it (AccessDenied). It may be async.
        self.file_filter = file_filter
        self.dialogs = dialogs  # For every page this browser opens or attaches.
        if isinstance(init_scripts, str):
            raise TypeError("init_scripts must be an iterable of JavaScript source strings")
        self.init_scripts = list(init_scripts)
        if any(not isinstance(script, str) for script in self.init_scripts):
            raise TypeError("Each init script must be a string")
        self._profile_path: Path | None = None
        self._pool = None
        self._pool_host = None
        self._context_id: str | None = None
        self._http: AsyncSession | None = None
        self._engine = None
        self._cdp = None
        self._pages: set[AsyncPage] = set()
        self._lock = asyncio.Lock()
        self._closed = False
        self._close_task: asyncio.Task | None = None
        self._loop = None

    def _check(self) -> None:
        if self._closed:
            raise BrowserClosedError("Browser is closed; create a new instance")
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("Use an AsyncBrowser from one event loop only")

    @property
    def browser_started(self) -> bool:
        return self._cdp is not None and not self._cdp._closed

    @property
    def profile_path(self) -> Path | None:
        return self._profile_path

    @property
    def context_id(self) -> str | None:
        return self._context_id

    @property
    def worker_errors(self) -> tuple[str, ...]:
        if self._engine and self._engine.workers:
            return tuple(self._engine.workers.errors)
        return ()

    def _page_closed(self, page: AsyncPage) -> None:
        if self._engine and self._engine.workers:
            self._engine.workers.remove_page(page.session_id)
        if page in self._pages:
            self._pages.discard(page)
            if self._pool:
                self._pool._page_slots.release()

    async def add_init_script(self, script: str, *, url_pattern: str | None = None) -> None:
        self._check()
        source = scoped_script(script, url_pattern)
        self.init_scripts.append(source)
        for page in tuple(self._pages):
            await page.add_init_script(source)

    async def _ensure_engine(self) -> None:
        if self._engine is not None:
            return
        if self._pool:
            await self._pool._attach(self)
            return
        from .chromium import QUIET_ARGS, Chromium

        self._engine = Chromium(
            executable=self.executable,
            headless=self.headless,
            proxy=self.proxy,
            resolver=self.resolver,
            privacy=self.fingerprint is not None,
            mask_automation=bool(self.fingerprint and self.fingerprint.mask_automation),
            timeout=self.timeout,
            temp_dir=self.temp_dir,
            cleanup=self.cleanup,
            window_size=(self.fingerprint.width, self.fingerprint.height)
            if self.fingerprint
            else None,
            font_preferences=self.font_preferences,
            extensions=self.extensions,
            args=QUIET_ARGS,
        )
        try:
            self._cdp = await self._engine.start()
        except BaseException:
            self._profile_path = self._engine.profile_path
            self._engine = None
            raise
        self._profile_path = self._engine.profile_path

    def _session(self) -> AsyncSession:
        self._check()
        if self._http is None:
            headers = (
                {"Accept-Language": self.fingerprint.accept_language} if self.fingerprint else {}
            )
            # libcurl itself reads proxy env vars. Override that explicitly and do
            # not let NO_PROXY bypass a proxy that the caller deliberately selected.
            options = {CurlOpt.NOPROXY: ""} if self.proxy else {CurlOpt.PROXY: ""}
            address = self.proxy.curl if self.proxy else None
            if self.resolver is not None:
                options |= _curl_dns(self.resolver)
                if self.proxy and self.proxy.scheme.startswith("socks"):
                    # The caller's DNS decides: curl looks names up and hands the proxy
                    # addresses, as the browser's relay does.
                    scheme = "socks4" if self.proxy.scheme.startswith("socks4") else "socks5"
                    address = scheme + address[address.index("://") :]
            self._http = AsyncSession(
                max_clients=self.concurrency,
                timeout=self.timeout,
                impersonate=self.impersonate,
                headers=headers,
                proxy=address,
                trust_env=False,
                curl_options=options,
            )
        return self._http

    async def request(self, method: str, url: str, **kwargs) -> Document:
        if urlsplit(url).scheme not in {"http", "https"}:
            raise ValueError("HTTP mode requires an http(s) URL")
        if "proxy" in kwargs or "proxies" in kwargs:
            raise ValueError("Set proxy on Browser/AsyncBrowser, not on individual requests")
        if kwargs.get("stream"):
            raise ValueError("Document buffers the response; streaming is not supported")
        started = time.perf_counter()
        response = await self._session().request(method, url, **kwargs)
        return Document(
            url=response.url,
            status_code=response.status_code,
            headers={k.lower(): v for k, v in response.headers.items()},
            content=response.content,
            text=response.text,
            elapsed=time.perf_counter() - started,
        )

    async def get(self, url: str, **kwargs) -> Document:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs) -> Document:
        return await self.request("POST", url, **kwargs)

    async def download(
        self, url: str, path: str | Path, *, method: str = "GET", **kwargs
    ) -> Download:
        """Write an HTTP response to a file without buffering its body in a Document."""
        from .downloads import download

        return await download(self, url, path, method=method, **kwargs)

    async def save_storage_state(self, path: str | Path) -> dict:
        """Explicitly save cookies and storage from already open browser origins."""
        from .state import save_storage_state

        return await save_storage_state(self, path)

    async def load_storage_state(self, path: str | Path, *, missing: str = "error") -> dict:
        """Merge saved state into the current context without creating or navigating pages.

        Every saved origin needs an open page for its storage; `missing="skip"` sets the
        cookies anyway and storage where a page is open, and lists the rest in the answer's
        `skipped_origins`."""
        from .state import load_storage_state

        return await load_storage_state(self, path, missing)

    async def fetch_many(
        self,
        urls: Iterable[str],
        *,
        concurrency: int | None = None,
        return_exceptions: bool = False,
        **kwargs,
    ) -> list:
        self._check()
        count = self.concurrency if concurrency is None else concurrency
        if count < 1:
            raise ValueError("concurrency must be positive")
        items = list(urls)
        results: list = [None] * len(items)
        iterator = iter(enumerate(items))

        async def worker():
            for index, url in iterator:
                try:
                    results[index] = await self.get(url, **kwargs)
                except Exception as exc:
                    if not return_exceptions:
                        raise
                    results[index] = exc

        # A bounded worker pool, not one Task for every URL in a large input list.
        async with compat.TaskGroup() as group:
            for _ in range(min(count, len(items))):
                group.create_task(worker())
        return results

    async def new_page(self) -> AsyncPage:
        self._check()
        slot = False
        transferred = False
        if self._pool:
            await self._pool._page_slots.acquire()
            slot = True
        try:
            page = await self._new_page()
            transferred = True
            return page
        finally:
            if slot and not transferred:
                self._pool._page_slots.release()

    async def _new_page(self) -> AsyncPage:
        async with self._lock:
            self._check()
            await self._ensure_engine()
            params = {"url": "about:blank"}
            if self._context_id:
                params["browserContextId"] = self._context_id
            target = await self._cdp.send("Target.createTarget", params)
            target_id = target["targetId"]
            try:
                return await self._attach_page(target_id)
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._cdp.send("Target.closeTarget", {"targetId": target_id})
                raise

    async def attach_page(self, target_id: str) -> AsyncPage:
        """Take ownership of an existing page (for example a popup) in this browser."""
        self._check()
        if self._pool:
            raise ValueError("Attaching external pages requires a standalone browser")
        async with self._lock:
            self._check()
            await self._ensure_engine()
            for page in self._pages:
                if page.target_id == target_id:
                    return page
            info = await self._cdp.send("Target.getTargetInfo", {"targetId": target_id})
            if info["targetInfo"]["type"] != "page":
                raise ValueError("Target is not a page")
            return await self._attach_page(target_id)

    async def _attach_page(self, target_id: str) -> AsyncPage:
        identity = await self._engine.native_user_agent() if self.fingerprint else None
        attached = await self._cdp.send(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}
        )
        page = AsyncPage(
            self._cdp,
            target_id,
            attached["sessionId"],
            timeout=self.timeout,
            on_close=self._page_closed,
            block_resources=self.block_resources,
            proxy=self.proxy,
            auto_turnstile=self.auto_turnstile,
            turnstile_timeout=self.turnstile_timeout,
            file_filter=self.file_filter,
            dialogs=self.dialogs,
            humanize=self.humanize,
            seed=None if self._seed is None else f"{self._seed}:{next(self._seeds)}",
        )
        try:
            await page._initialize(self.fingerprint, self.init_scripts, identity)
            if self.fingerprint:
                await self._engine.workers.register(
                    page.session_id, target_id, self.fingerprint, identity
                )
            page._adopt = self._attach_page  # The windows it opens are pages of this browser.
            self._pages.add(page)
            return page
        except BaseException:
            for remove in page._removers:
                remove()
            self._page_closed(page)
            with contextlib.suppress(Exception):
                await self._cdp.send("Target.detachFromTarget", {"sessionId": page.session_id})
            raise

    async def open(self, url: str, **kwargs) -> AsyncPage:
        page = await self.new_page()
        try:
            return await page.goto(url, **kwargs)
        except BaseException:
            with contextlib.suppress(Exception):
                await page.close()
            raise

    async def render(self, url: str, *, wait_for: str | None = None, **kwargs) -> Document:
        async with await self.open(url, **kwargs) as page:
            if wait_for:
                await page.wait_for(wait_for)
            return await page.snapshot()

    async def sync_cookies(self, direction: Literal["to_http", "to_browser"] = "to_http") -> int:
        """Explicit cookie transfer. Local/session storage and partitioned cookies aren't copied."""
        self._check()
        if direction not in {"to_http", "to_browser"}:
            raise ValueError("direction must be to_http or to_browser")
        if not self._cdp:
            raise RuntimeError("Open a browser page before transferring cookies")
        jar = self._session().cookies.jar
        context = {"browserContextId": self._context_id} if self._context_id else {}
        count = 0
        if direction == "to_http":
            result = await self._cdp.send("Storage.getCookies", context)
            for c in result["cookies"]:
                if c.get("partitionKey") or c.get("partitionKeyOpaque"):
                    continue
                domain = c["domain"]
                expires = c.get("expires", -1)
                rest = {"SameSite": c["sameSite"]} if c.get("sameSite") else {}
                if c.get("httpOnly"):
                    rest["HttpOnly"] = None
                jar.set_cookie(
                    Cookie(
                        version=0,
                        name=c["name"],
                        value=c["value"],
                        port=None,
                        port_specified=False,
                        domain=domain,
                        domain_specified=domain.startswith("."),
                        domain_initial_dot=domain.startswith("."),
                        path=c["path"],
                        path_specified=True,
                        secure=c["secure"],
                        expires=int(expires) if expires > 0 else None,
                        discard=expires <= 0,
                        comment=None,
                        comment_url=None,
                        rest=rest,
                    )
                )
                count += 1
        else:
            for c in jar:
                if c.is_expired() or not c.domain:
                    continue
                cookie = {
                    "name": c.name,
                    "value": c.value,
                    "path": c.path,
                    "secure": c.secure,
                    "httpOnly": c.has_nonstandard_attr("HttpOnly"),
                }
                if c.domain_specified:
                    cookie["domain"] = c.domain
                else:
                    host = f"[{c.domain}]" if ":" in c.domain else c.domain
                    cookie["url"] = f"{'https' if c.secure else 'http'}://{host}{c.path}"
                if c.expires:
                    cookie["expires"] = c.expires
                if c.get_nonstandard_attr("SameSite") in {"Strict", "Lax", "None"}:
                    cookie["sameSite"] = c.get_nonstandard_attr("SameSite")
                await self._cdp.send("Storage.setCookies", {"cookies": [cookie], **context})
                count += 1
        return count

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close(), name="leanpage-session-cleanup")
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    async def _close(self) -> None:
        async with self._lock:
            try:
                await asyncio.gather(
                    *(page.close() for page in tuple(self._pages)), return_exceptions=True
                )
            finally:
                try:
                    await self._close_engine()
                finally:
                    self._engine = None
                    self._cdp = None
                    if self._http:
                        await self._http.close()
                        self._http = None
                    if self.resolver is not None:
                        self.resolver.close()

    async def _close_engine(self):
        if self._pool:
            if self._engine and self._engine.workers:
                self._engine.workers.remove_context(self._context_id)
            await self._pool._release(self)
        elif self._engine:
            await self._engine.close()

    async def __aenter__(self) -> "AsyncBrowser":
        self._check()
        return self

    async def __aexit__(self, *_):
        await self.close()
