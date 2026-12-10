import asyncio
import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import compat
from .browser import AsyncBrowser
from .chromium import QUIET_ARGS, Chromium
from .engine import create
from .errors import BrowserClosedError, ProtocolError
from .fonts import FontPreferences
from .relay import Relay
from .relay import needed as relay_needed


@dataclass(eq=False)
class _Host:
    engine: Chromium
    clients: set = field(default_factory=set)


class AsyncBrowserPool:
    """A few Chromium process trees, isolated off-record contexts, bounded open pages."""

    def __init__(
        self,
        *,
        processes: int = 2,
        max_pages: int = 8,
        max_sessions: int = 100,
        headless: bool = True,
        executable=None,
        temp_dir: str | Path | None = None,
        cleanup: bool = True,
        timeout: float = 30.0,
        mask_automation: bool = True,
        font_preferences: FontPreferences | None = None,
    ):
        if min(processes, max_pages, max_sessions) < 1 or timeout <= 0:
            raise ValueError("Pool limits and timeout must be positive")
        self.processes = processes
        self.max_pages = max_pages
        self.max_sessions = max_sessions
        self.headless = headless
        self.executable = executable
        self.temp_dir = temp_dir
        self.cleanup = cleanup
        self.timeout = timeout
        self.mask_automation = mask_automation
        self.font_preferences = font_preferences
        self._hosts: list[_Host] = []
        self._sessions: set[AsyncBrowser] = set()
        self._page_slots = asyncio.Semaphore(max_pages)
        self._lock = asyncio.Lock()
        self._closed = False
        self._close_task: asyncio.Task | None = None
        self._loop = None
        self._profile_paths: list[Path] = []

    def _check(self):
        if self._closed:
            raise BrowserClosedError("Browser pool is closed")
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("Use an AsyncBrowserPool from one event loop only")

    @property
    def profile_paths(self) -> tuple[Path, ...]:
        return tuple(self._profile_paths)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "sessions": len(self._sessions),
            "browser_processes": len(self._hosts),
            "contexts": sum(len(host.clients) for host in self._hosts),
            "pages": sum(len(browser._pages) for browser in self._sessions),
        }

    def session(self, *, privacy: bool | Literal["extended"] = True, **kwargs) -> AsyncBrowser:
        """Create a cheap identity; its isolated Chromium context is allocated lazily."""
        self._check()
        if len(self._sessions) >= self.max_sessions:
            raise ValueError("Pool max_sessions limit reached; close an existing session")
        common = {"headless", "executable", "temp_dir", "cleanup", "font_preferences"}
        if common & kwargs.keys():
            raise ValueError(
                "Set headless/executable/temp_dir/cleanup/font_preferences on the pool"
            )
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("concurrency", 4)
        browser = AsyncBrowser(
            privacy=privacy,
            headless=self.headless,
            executable=self.executable,
            temp_dir=self.temp_dir,
            cleanup=self.cleanup,
            **kwargs,
        )
        if browser.fingerprint and browser.fingerprint.mask_automation != self.mask_automation:
            raise ValueError("mask_automation is a process setting; use a pool with the same value")
        browser._pool = self
        self._sessions.add(browser)
        return browser

    async def _attach(self, browser: AsyncBrowser) -> None:
        self._check()
        async with self._lock:
            self._check()
            if len(self._hosts) < self.processes:
                engine = Chromium(
                    executable=self.executable,
                    headless=self.headless,
                    privacy=True,
                    mask_automation=self.mask_automation,
                    timeout=self.timeout,
                    temp_dir=self.temp_dir,
                    cleanup=self.cleanup,
                    font_preferences=self.font_preferences,
                    args=QUIET_ARGS,
                )
                await engine.start()
                host = _Host(engine)
                self._hosts.append(host)
                self._profile_paths.append(engine.profile_path)
            else:
                host = min(self._hosts, key=lambda candidate: len(candidate.clients))
            params = {"disposeOnDetach": True}
            if browser._relay is not None:  # From an attempt that failed.
                await browser._relay.close()
                browser._relay = None
            try:
                if relay_needed(browser.proxy, browser.resolver):
                    # A SOCKS login, SOCKS4a or the caller's DNS: what Chromium cannot do itself.
                    browser._relay = Relay(browser.proxy, browser.resolver)
                    server = await browser._relay.start()
                    params |= {"proxyServer": server, "proxyBypassList": "<-loopback>"}
                elif browser.proxy:
                    params |= {
                        "proxyServer": browser.proxy.server,
                        "proxyBypassList": "<-loopback>",
                    }
                else:
                    params["proxyServer"] = "direct://"
                # Cancelled before Chromium answers, the context is disposed when it does: it
                # would otherwise live on with nobody knowing its id.
                result = await create(
                    host.engine.cdp,
                    "Target.createBrowserContext",
                    params,
                    lambda made: (
                        "Target.disposeBrowserContext",
                        {"browserContextId": made["browserContextId"]},
                    ),
                )
                context_id = result["browserContextId"]
                try:
                    await host.engine.cdp.send(
                        "Browser.setDownloadBehavior",
                        {
                            "behavior": "deny",
                            "browserContextId": context_id,
                        },
                    )
                except BaseException:
                    with contextlib.suppress(Exception):
                        await host.engine.cdp.send(
                            "Target.disposeBrowserContext",
                            {
                                "browserContextId": context_id,
                            },
                        )
                    raise
            except BaseException:
                if browser._relay is not None:  # Not left listening for a context that failed.
                    await browser._relay.close()
                    browser._relay = None
                raise
            host.clients.add(browser)
            browser._pool_host = host
            browser._engine = host.engine
            browser._cdp = host.engine.cdp
            browser._context_id = context_id
            browser._profile_path = host.engine.profile_path

    async def _release(self, browser: AsyncBrowser) -> None:
        try:
            if browser._context_id and browser._cdp:
                try:
                    await browser._cdp.send(
                        "Target.disposeBrowserContext",
                        {
                            "browserContextId": browser._context_id,
                        },
                        timeout=2,
                    )
                except BrowserClosedError:
                    pass
                except ProtocolError as exc:
                    if exc.code != -32000 or "Failed to find context with id" not in str(exc):
                        raise
        finally:
            if browser._relay is not None:
                await browser._relay.close()
                browser._relay = None
            if browser._pool_host:
                browser._pool_host.clients.discard(browser)
            browser._context_id = None
            browser._pool_host = None
            self._sessions.discard(browser)

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close(), name="leanpage-pool-cleanup")
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    async def _close(self) -> None:
        errors = []
        results = await asyncio.gather(
            *(browser.close() for browser in tuple(self._sessions)), return_exceptions=True
        )
        errors.extend(error for error in results if isinstance(error, Exception))
        for host in self._hosts:
            try:
                await host.engine.close()
            except Exception as exc:
                errors.append(exc)
        self._hosts.clear()
        self._sessions.clear()
        if errors:
            raise compat.ExceptionGroup("Browser pool cleanup failed", errors)

    async def __aenter__(self):
        self._check()
        return self

    async def __aexit__(self, *_):
        await self.close()
