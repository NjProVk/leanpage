"""Blocking pages and frames, for `Browser` and for `Session.open()`."""

import asyncio
import functools
import inspect


def refuse_on_loop(loop, coroutine) -> None:
    """A blocking call made on leanpage's own thread, from a callback of an async page,
    would wait for that thread forever: refuse it instead."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return
    if running is loop:
        coroutine.close()
        raise RuntimeError(
            "A blocking leanpage call cannot be made on leanpage's own thread, as from a "
            "callback of an async page: it would wait for itself. Await the async method."
        )


def off_loop(callback):
    """A blocking page's callback (route handler, dialogs, file_filter) runs on a thread
    of its own: it may then call the page, and a slow one holds up no other page."""
    if not callable(callback) or inspect.iscoroutinefunction(callback):
        return callback

    @functools.wraps(callback)
    async def run(*args):
        answer = await asyncio.to_thread(callback, *args)
        if inspect.isawaitable(answer):
            answer = await answer
        return answer

    return run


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


class _ResponseExpectation:
    """`with page.expect_response(pattern) as response:` ... `response.value`."""

    def __init__(self, page: "Page", manager):
        self._page = page
        self._manager = manager

    def __enter__(self):
        self._page._owner._call(self._manager.__aenter__())
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._page._owner._call(self._manager.__aexit__(exc_type, exc, traceback))

    @property
    def value(self) -> dict:
        async def result():
            return await self._manager.value

        return self._page._owner._call(result())


class _PopupExpectation(_ResponseExpectation):
    @property
    def value(self) -> "Page":
        async def result():
            return await self._manager.value

        return Page(self._page._owner, self._page._owner._call(result()))


class _Blocking:
    """Blocking twins of the reading and input methods of a page or a frame."""

    def __init__(self, owner, target):
        self._owner = owner
        self._target = target

    def _run(self, coroutine):
        return self._owner._call(coroutine)

    def evaluate(self, expression, **kwargs):
        return self._run(self._target.evaluate(expression, **kwargs))

    def call(self, function, *args, **kwargs):
        return self._run(self._target.call(function, *args, **kwargs))

    def content(self):
        return self._run(self._target.content())

    def title(self):
        return self._run(self._target.title())

    def text(self, selector="body"):
        return self._run(self._target.text(selector))

    def texts(self, selector):
        return self._run(self._target.texts(selector))

    def count(self, selector):
        return self._run(self._target.count(selector))

    def attribute(self, selector, name):
        return self._run(self._target.attribute(selector, name))

    def value(self, selector):
        return self._run(self._target.value(selector))

    def wait_for(self, selector, **kwargs):
        return self._run(self._target.wait_for(selector, **kwargs))

    def outline(self, **kwargs):
        return self._run(self._target.outline(**kwargs))

    def visible_html(self):
        return self._run(self._target.visible_html())

    def click(self, selector, **kwargs):
        return self._run(self._target.click(selector, **kwargs))

    def hover(self, selector, **kwargs):
        return self._run(self._target.hover(selector, **kwargs))

    def focus(self, selector, **kwargs):
        return self._run(self._target.focus(selector, **kwargs))

    def fill(self, selector, value, **kwargs):
        return self._run(self._target.fill(selector, value, **kwargs))

    def type(self, selector, text, **kwargs):
        return self._run(self._target.type(selector, text, **kwargs))

    def press(self, selector, key, **kwargs):
        return self._run(self._target.press(selector, key, **kwargs))

    def select(self, selector, value=None, **kwargs):
        return self._run(self._target.select(selector, value, **kwargs))

    def check(self, selector, **kwargs):
        return self._run(self._target.check(selector, **kwargs))

    def uncheck(self, selector, **kwargs):
        return self._run(self._target.uncheck(selector, **kwargs))

    def upload(self, selector, *paths, **kwargs):
        return self._run(self._target.upload(selector, *paths, **kwargs))

    def scroll(self, selector=None, **kwargs):
        return self._run(self._target.scroll(selector, **kwargs))

    def key_down(self, key):
        return self._run(self._target.key_down(key))

    def key_up(self, key):
        return self._run(self._target.key_up(key))

    def mouse_down(self, selector=None, **kwargs):
        return self._run(self._target.mouse_down(selector, **kwargs))

    def mouse_up(self, selector=None, **kwargs):
        return self._run(self._target.mouse_up(selector, **kwargs))

    def frame(self, selector=None, **kwargs):
        return Frame(self._owner, self._run(self._target.frame(selector, **kwargs)))


class Frame(_Blocking):
    """The blocking twin of `AsyncFrame`: the document inside an <iframe>."""

    @property
    def id(self):
        return self._target.id

    @property
    def name(self):
        return self._target.name

    @property
    def url(self):
        return self._target.url

    def __repr__(self):
        return f"<Frame {self.name or self.id} {self.url}>"


class Page(_Blocking):
    def __init__(self, owner, page):
        super().__init__(owner, page)
        self._page = page
        page.dialogs = off_loop(page.dialogs)
        page._file_filter = off_loop(page._file_filter)

    @property
    def url(self):
        return self._page.url

    @property
    def humanize(self):
        return self._page.humanize

    @humanize.setter
    def humanize(self, value):
        self._page.humanize = bool(value)

    def mouse_move(self, x, y, **kwargs):
        return self._run(self._page.mouse_move(x, y, **kwargs))

    def route(self, pattern, handler):
        """As AsyncPage.route. `handler` runs on a thread of its own and may use the page."""
        return self._run(self._page.route(pattern, off_loop(handler)))

    def unroute(self, pattern, handler=None):
        return self._run(self._page.unroute(pattern, handler))

    def expect_response(self, pattern, **kwargs):
        return _ResponseExpectation(self, self._page.expect_response(pattern, **kwargs))

    def expect_popup(self, **kwargs):
        """As AsyncPage.expect_popup; `value` is a blocking page."""
        return _PopupExpectation(self, self._page.expect_popup(**kwargs))

    def expect_download(self, path=None, **kwargs):
        return _ResponseExpectation(self, self._page.expect_download(path, **kwargs))

    def reload(self, **kwargs):
        self._run(self._page.reload(**kwargs))
        return self

    def go_back(self, **kwargs):
        return self if self._run(self._page.go_back(**kwargs)) is not None else None

    def go_forward(self, **kwargs):
        return self if self._run(self._page.go_forward(**kwargs)) is not None else None

    def wait_for_response(self, pattern, **kwargs):
        return self._run(self._page.wait_for_response(pattern, **kwargs))

    def har_start(self, **kwargs):
        return self._run(self._page.har_start(**kwargs))

    def har_save(self, path):
        return self._run(self._page.har_save(path))

    @property
    def dialogs(self):
        return (
            inspect.unwrap(self._page.dialogs)
            if callable(self._page.dialogs)
            else (self._page.dialogs)
        )

    @dialogs.setter
    def dialogs(self, policy):
        self._page.dialogs = off_loop(policy)

    @property
    def last_dialog(self):
        return self._page.last_dialog

    @property
    def challenge_status(self):
        return self._page.challenge_status

    def wait_for_challenge(self, **kwargs):
        return self._run(self._page.wait_for_challenge(**kwargs))

    def goto(self, url, **kwargs):
        self._run(self._page.goto(url, **kwargs))
        return self

    def add_init_script(self, script, **kwargs):
        return self._run(self._page.add_init_script(script, **kwargs))

    def remove_init_script(self, identifier):
        return self._run(self._page.remove_init_script(identifier))

    def wait_for_network_idle(self, **kwargs):
        return self._run(self._page.wait_for_network_idle(**kwargs))

    def expect_navigation(self, **kwargs):
        return _PageExpectation(self, self._page.expect_navigation(**kwargs))

    def frames(self):
        return [Frame(self._owner, frame) for frame in self._run(self._page.frames())]

    def screenshot(self, path=None, **kwargs):
        return self._run(self._page.screenshot(path, **kwargs))

    def pdf(self, path=None, **kwargs):
        return self._run(self._page.pdf(path, **kwargs))

    def snapshot(self):
        return self._run(self._page.snapshot())

    def close(self):
        if not self._page._closed:
            self._run(self._page.close())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
