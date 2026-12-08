import asyncio
import threading

from .browser import AsyncBrowser
from .errors import BrowserClosedError


class _PageExpectation:
    """Run an async expectation around synchronous actions on the owner's loop."""

    def __init__(self, page: "Page", manager):
        self._page = page
        self._manager = manager

    def __enter__(self):
        self._page._owner._call(self._manager.__aenter__())
        return self._page

    def __exit__(self, exc_type, exc, traceback):
        return self._page._owner._call(self._manager.__aexit__(exc_type, exc, traceback))


class Page:
    def __init__(self, owner: "Browser", page):
        self._owner = owner
        self._page = page

    @property
    def url(self):
        return self._page.url

    @property
    def challenge_status(self):
        return self._page.challenge_status

    def wait_for_challenge(self, **kwargs):
        return self._owner._call(self._page.wait_for_challenge(**kwargs))

    def goto(self, url, **kwargs):
        self._owner._call(self._page.goto(url, **kwargs))
        return self

    def evaluate(self, expression, **kwargs):
        return self._owner._call(self._page.evaluate(expression, **kwargs))

    def call(self, function, *args, **kwargs):
        return self._owner._call(self._page.call(function, *args, **kwargs))

    def add_init_script(self, script, **kwargs):
        return self._owner._call(self._page.add_init_script(script, **kwargs))

    def remove_init_script(self, identifier):
        return self._owner._call(self._page.remove_init_script(identifier))

    def content(self):
        return self._owner._call(self._page.content())

    def text(self, selector="body"):
        return self._owner._call(self._page.text(selector))

    def wait_for(self, selector, **kwargs):
        return self._owner._call(self._page.wait_for(selector, **kwargs))

    def wait_for_network_idle(self, **kwargs):
        return self._owner._call(self._page.wait_for_network_idle(**kwargs))

    def expect_navigation(self, **kwargs):
        return _PageExpectation(self, self._page.expect_navigation(**kwargs))

    def click(self, selector, **kwargs):
        return self._owner._call(self._page.click(selector, **kwargs))

    def fill(self, selector, value):
        return self._owner._call(self._page.fill(selector, value))

    def screenshot(self, path=None, **kwargs):
        return self._owner._call(self._page.screenshot(path, **kwargs))

    def snapshot(self):
        return self._owner._call(self._page.snapshot())

    def close(self):
        if not self._page._closed:
            self._owner._call(self._page.close())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Browser:
    """Blocking facade. One private event loop thread keeps CDP events flowing."""

    def __init__(self, **kwargs):
        self._async = AsyncBrowser(**kwargs)
        self._closed = False
        self._loop = None
        self._thread = None
        self._start_lock = threading.Lock()

    @property
    def fingerprint(self):
        return self._async.fingerprint

    @property
    def browser_started(self):
        return self._async.browser_started

    @property
    def profile_path(self):
        return self._async.profile_path

    @property
    def context_id(self):
        return self._async.context_id

    @property
    def worker_errors(self):
        return self._async.worker_errors

    def add_init_script(self, script, **kwargs):
        return self._call(self._async.add_init_script(script, **kwargs))

    def _start(self):
        with self._start_lock:
            if self._closed:
                raise BrowserClosedError("Browser is closed; create a new instance")
            if self._loop is not None:
                return
            ready = threading.Event()

            def run():
                # curl's native multi-socket API needs a selector. Do not change
                # the caller's global Windows event-loop policy.
                loop = asyncio.SelectorEventLoop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                    loop.close()

            self._thread = threading.Thread(target=run, name="leanpage", daemon=True)
            self._thread.start()
            ready.wait()

    def _call(self, coroutine):
        try:
            self._start()
        except BaseException:
            coroutine.close()
            raise
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise

    def request(self, method, url, **kwargs):
        return self._call(self._async.request(method, url, **kwargs))

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def download(self, url, path, **kwargs):
        return self._call(self._async.download(url, path, **kwargs))

    def save_storage_state(self, path):
        return self._call(self._async.save_storage_state(path))

    def load_storage_state(self, path):
        return self._call(self._async.load_storage_state(path))

    def fetch_many(self, urls, **kwargs):
        return self._call(self._async.fetch_many(urls, **kwargs))

    def new_page(self):
        return Page(self, self._call(self._async.new_page()))

    def open(self, url, **kwargs):
        return Page(self, self._call(self._async.open(url, **kwargs)))

    def render(self, url, **kwargs):
        return self._call(self._async.render(url, **kwargs))

    def sync_cookies(self, direction="to_http"):
        return self._call(self._async.sync_cookies(direction))

    def close(self):
        if self._closed:
            return
        try:
            if self._loop:
                self._call(self._async.close())
        finally:
            self._closed = True
            if self._loop and self._thread:
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join()

    def __enter__(self):
        self._start()
        return self

    def __exit__(self, *_):
        self.close()


class _PooledBrowser(Browser):
    def __init__(self, owner, browser):
        self._owner_pool = owner
        self._async = browser
        self._closed = False

    def _start(self):
        if self._closed:
            raise BrowserClosedError("Browser session is closed")
        self._owner_pool._runner._start()

    def _call(self, coroutine):
        if self._closed:
            coroutine.close()
            raise BrowserClosedError("Browser session is closed")
        return self._owner_pool._runner._call(coroutine)

    def close(self):
        if not self._closed:
            try:
                self._call(self._async.close())
            finally:
                self._closed = True


class BrowserPool:
    """Synchronous facade over one loop and a shared Chromium context pool."""

    def __init__(self, **kwargs):
        from .pool import AsyncBrowserPool

        self._async = AsyncBrowserPool(**kwargs)
        self._runner = Browser()
        self._closed = False

    async def _make_session(self, kwargs):
        return self._async.session(**kwargs)

    def session(self, **kwargs) -> Browser:
        return _PooledBrowser(self, self._runner._call(self._make_session(kwargs)))

    @property
    def stats(self):
        async def snapshot():
            return self._async.stats

        return self._runner._call(snapshot())

    @property
    def profile_paths(self):
        return self._async.profile_paths

    def close(self):
        if self._closed:
            return
        try:
            if self._runner._loop:
                self._runner._call(self._async.close())
        finally:
            self._closed = True
            self._runner.close()

    def __enter__(self):
        self._runner._start()
        return self

    def __exit__(self, *_):
        self.close()
