"""What can be done to the elements of a page or of one of its frames.

A page and a frame differ only in where their scripts run and where their input goes; both
are `Actions`. Clicks, typing and hovering are real input events sent to the page, at the
place where the element is on screen, so they behave like a person's: the page's own
handlers run, and a covered or off-screen element is scrolled to first. With `humanize`
they also take a person's time and paths (see human.py).
"""

import asyncio
import itertools
import json
import re
import sys
from pathlib import Path
from typing import Any

from . import compat, human
from .engine import spawn
from .errors import JavaScriptError, LeanpageError, ProtocolError
from .human import InputState
from .locators import OUTLINE, is_ref, query
from .visible import SCRIPT as VISIBLE

_groups = itertools.count(1)


class _Batch:
    """Input commands kept to be sent together (see `Actions._inputs`)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def add(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        return {}


# Named keys for press() and type(): key, code, Windows virtual key code, text it types.
_NAMED_KEYS = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
    "Insert": ("Insert", "Insert", 45, ""),
    "Shift": ("Shift", "ShiftLeft", 16, ""),
    "Control": ("Control", "ControlLeft", 17, ""),
    "Alt": ("Alt", "AltLeft", 18, ""),
    "Meta": ("Meta", "MetaLeft", 91, ""),
    **{f"F{n}": (f"F{n}", f"F{n}", 111 + n, "") for n in range(1, 13)},
}
_ALIASES = {
    "Esc": "Escape",
    "Ctrl": "Control",
    "Cmd": "Meta",
    "Return": "Enter",
    " ": "Space",
    # Cmd on a Mac, Ctrl elsewhere: the key of the platform's shortcuts ("ControlOrMeta+a").
    "ControlOrMeta": "Meta" if sys.platform == "darwin" else "Control",
}
# Chrome on macOS runs a shortcut's editing command only when it is named with the key
# (its own key bindings are not consulted for keys from the protocol); elsewhere the
# shortcut itself does it. By the modifiers held (Alt, Meta, Shift) and the key.
_MAC_COMMANDS = {
    (4, "a"): "selectAll",
    (4, "c"): "copy",
    (4, "x"): "cut",
    (4, "v"): "paste",
    (4, "z"): "undo",
    (12, "z"): "redo",
    (4, "Backspace"): "deleteToBeginningOfLine",
    (4, "Delete"): "deleteToEndOfLine",
    (4, "ArrowLeft"): "moveToBeginningOfLine",
    (4, "ArrowRight"): "moveToEndOfLine",
    (4, "ArrowUp"): "moveToBeginningOfDocument",
    (4, "ArrowDown"): "moveToEndOfDocument",
    (12, "ArrowLeft"): "moveToBeginningOfLineAndModifySelection",
    (12, "ArrowRight"): "moveToEndOfLineAndModifySelection",
    (12, "ArrowUp"): "moveToBeginningOfDocumentAndModifySelection",
    (12, "ArrowDown"): "moveToEndOfDocumentAndModifySelection",
    (1, "Backspace"): "deleteWordBackward",
    (1, "Delete"): "deleteWordForward",
    (1, "ArrowLeft"): "moveWordLeft",
    (1, "ArrowRight"): "moveWordRight",
    (9, "ArrowLeft"): "moveWordLeftAndModifySelection",
    (9, "ArrowRight"): "moveWordRightAndModifySelection",
    (8, "ArrowLeft"): "moveLeftAndModifySelection",
    (8, "ArrowRight"): "moveRightAndModifySelection",
    (8, "ArrowUp"): "moveUpAndModifySelection",
    (8, "ArrowDown"): "moveDownAndModifySelection",
    (8, "Home"): "moveToBeginningOfLineAndModifySelection",
    (8, "End"): "moveToEndOfLineAndModifySelection",
}
_MAC = sys.platform == "darwin"  # Chrome on this machine, as a local browser is.
_MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_PUNCTUATION = {
    "-": ("Minus", 189),
    "=": ("Equal", 187),
    "[": ("BracketLeft", 219),
    "]": ("BracketRight", 221),
    "\\": ("Backslash", 220),
    ";": ("Semicolon", 186),
    "'": ("Quote", 222),
    ",": ("Comma", 188),
    ".": ("Period", 190),
    "/": ("Slash", 191),
    "`": ("Backquote", 192),
}
_SHIFTED = dict(zip('_+{}|:"<>?~!@#$%^&*()', "-=[]\\;',./`1234567890", strict=True))


def _key(name: str) -> tuple[str, str, int, str] | None:
    """(key, code, keyCode, text) for a key name or one printable ASCII character."""
    name = _ALIASES.get(name, name)
    if name in _NAMED_KEYS:
        return _NAMED_KEYS[name]
    if len(name) != 1 or not " " < name <= "~":
        return None
    base = _SHIFTED.get(name, name)
    if base.isalpha():
        return name, f"Key{base.upper()}", ord(base.upper()), name
    if base.isdigit():
        return name, f"Digit{base}", ord(base), name
    code, key_code = _PUNCTUATION[base]
    return name, code, key_code, name


def _needs_shift(char: str) -> bool:
    """Whether a US keyboard types this character with Shift down."""
    return bool(char) and _key(char) is not None and (char in _SHIFTED or char.isupper())


def _inside(point: tuple[float, float], quad: list[float]) -> bool:
    """Whether a point lies on a box given by its four corners."""
    x, y = point
    corners = list(zip(quad[0::2], quad[1::2], strict=True))
    sides = set()
    for (ax, ay), (bx, by) in zip(corners, corners[1:] + corners[:1], strict=True):
        cross = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
        if cross:
            sides.add(cross > 0)
    return len(sides) <= 1


# Whether `e` takes typing: a click puts the caret there, and nothing else happens.
_EDITABLE = """e.isContentEditable || e instanceof HTMLTextAreaElement
                  || (e instanceof HTMLInputElement && !['checkbox', 'radio', 'button',
                      'submit', 'reset', 'file', 'image', 'color', 'range', 'hidden']
                      .includes(e.type))"""
# The label a hidden, styled checkbox is clicked through, or null.
_LABEL = """(() => {
  const e = document.querySelector(SELECTOR);
  const label = e.labels?.[0] ?? e.closest('label');
  const r = label?.getBoundingClientRect();
  return label && r.width > 0 && r.height > 0 ? label : null;
})()"""


class _Script(str):
    """A script about one selector; `private` when it has to run in leanpage's own
    JavaScript world, as scripts about the refs of `outline()` do."""

    private = False


def _script(template: str, **values) -> str:
    """Put JSON values into a script template; user data is never rewritten afterwards.

    `document.querySelector(SELECTOR)` and `document.querySelectorAll(SELECTOR)` become what
    `locators.query` makes of the selector: the very same call for CSS, a finder of their own
    for text=, role=, xpath= and refs.
    """
    selector = values.get("SELECTOR")
    names = "|".join(map(re.escape, values))
    pattern = rf"document\.querySelector(All)?\(SELECTOR\)|\b(?:{names})\b"

    def put(match: re.Match) -> str:
        found = match.group()
        if found[0] == "d":
            return query(selector, every=match.group(1) is not None)
        return json.dumps(values[found])

    script = _Script(re.sub(pattern, put, template))
    script.private = isinstance(selector, str) and is_ref(selector)
    return script


class Actions:
    """Element access shared by pages and frames.

    A subclass provides `timeout`, `evaluate()`, `_object()` (an element's remote object in
    its JavaScript world), `_send()` (a protocol command where its document lives),
    `_input()` (a command for the whole page: input goes there), `_offset()` (where its
    document's top-left corner is on the page) and `_top` (the page, which keeps
    `humanize` and the `input_state` its frames share).
    """

    timeout: float

    async def evaluate(self, expression: str, **options) -> Any:
        raise NotImplementedError

    async def _object(self, expression: str, group: str) -> str | None:
        raise NotImplementedError

    async def _send(self, method: str, params: dict | None = None, **options) -> dict:
        raise NotImplementedError

    async def _input(self, method: str, params: dict) -> dict:
        raise NotImplementedError

    async def _inputs(self, calls: list[tuple[str, dict]]) -> None:
        """Input commands in order; a page sends them without waiting for each to be taken."""
        for method, params in calls:
            await self._input(method, params)

    async def _offset(self) -> tuple[float, float]:
        return 0.0, 0.0

    async def _settled(self) -> None:
        """Wait until the page's input routing knows where things are after a scroll."""

    async def _isolated(self, params: dict, timeout: float | None = None) -> dict:
        """Runtime.evaluate in leanpage's own JavaScript world of this document: it sees the
        DOM, but the page's scripts cannot see it. `outline()` keeps its refs there."""
        run = getattr(self, "_run", None)
        if run is not None:  # A frame: everything of its own runs in that world already.
            return await run(params, timeout)
        top = self._top
        for attempt in (1, 2):
            generation = top._generations.get(top._frame_id, 0)
            world = getattr(self, "_own_world", None)
            if world is None or world[0] != generation:
                made = await self._send(
                    "Page.createIsolatedWorld", {"frameId": top._frame_id, "worldName": "leanpage"}
                )
                self._own_world = world = (generation, made["executionContextId"])
            try:
                return await self._send(
                    "Runtime.evaluate", params | {"contextId": world[1]}, timeout=timeout
                )
            except ProtocolError as exc:
                if attempt == 2 or "context" not in str(exc).lower():
                    raise
                self._own_world = None  # Its document was replaced meanwhile.
        raise AssertionError("unreachable")

    async def _js(self, script: str) -> Any:
        """The value of a script about a selector, in the world its selector needs."""
        if not getattr(script, "private", False):
            return await self.evaluate(script)
        params = {"expression": script, "awaitPromise": True, "returnByValue": True}
        return value_of(raise_for(await self._isolated(params)))

    # Reading.

    async def outline(self, *, limit: int | None = 200, viewport: bool = False) -> str:
        """A short text list of what a person can use on the page, one element a line, with
        a ref to act on it and the headings between them for orientation:

            # Sign in
            @e1 textbox "Email" value="me@example.com" required
            @e2 textbox "Password"
            @e3 checkbox "Remember me" checked
            @e4 button "Sign in"

        Visible links, buttons, fields, selects (with their options), checkboxes, tabs, menu
        items and elements with click handlers are listed, open shadow roots included; the
        value of a password field never is. A ref works as a selector in every method:
        `page.click("@e4")`. Refs stay valid until the next `outline()` of this document or
        until it is replaced by navigation. `limit` caps the elements listed (None: all);
        `viewport=True` lists only what is inside the window.
        """
        expression = f"{OUTLINE}({json.dumps(limit)}, {json.dumps(bool(viewport))})"
        params = {"expression": expression, "awaitPromise": True, "returnByValue": True}
        return value_of(raise_for(await self._isolated(params)))

    async def call(
        self, function: str, *args, timeout: float | None = None, user_gesture: bool = False
    ) -> Any:
        """Call a JavaScript function with JSON arguments and await its result."""
        arguments = ",".join(json.dumps(arg, allow_nan=False) for arg in args)
        return await self.evaluate(
            f"({function})({arguments})", timeout=timeout, user_gesture=user_gesture
        )

    async def content(self) -> str:
        """The current HTML of the document."""
        return await self.evaluate("document.documentElement?.outerHTML ?? ''")

    async def visible_html(self) -> str:
        """The document's HTML without what a visitor does not see: what its styles hide
        (display, visibility, opacity, a zero font size, moved off the page or clipped to
        nothing), `hidden`, `aria-hidden` and `inert`, and scripts, styles and frames. For
        text a language model reads, which hidden text could give orders to.

        A stylesheet the page is still loading is waited for first, 3 seconds at most. It
        runs in leanpage's own JavaScript world, where the page's scripts cannot change what
        it uses. Markdown of it: `leanpage.extract.markdown(html, page.url)`."""
        params = {"expression": VISIBLE, "returnByValue": True, "awaitPromise": True}
        return value_of(raise_for(await self._isolated(params))) or ""

    async def title(self) -> str:
        return await self.evaluate("document.title")

    async def text(self, selector: str = "body") -> str | None:
        """The text of the first matching element, or None when there is none."""
        return await self._js(
            _script("document.querySelector(SELECTOR)?.textContent ?? null", SELECTOR=selector)
        )

    async def texts(self, selector: str) -> list[str]:
        """The text of every matching element."""
        return await self._js(
            _script(
                "[...document.querySelectorAll(SELECTOR)].map(e => e.textContent)",
                SELECTOR=selector,
            )
        )

    async def count(self, selector: str) -> int:
        return await self._js(
            _script("document.querySelectorAll(SELECTOR).length", SELECTOR=selector)
        )

    async def attribute(self, selector: str, name: str) -> str | None:
        """An attribute of the first matching element; None without element or attribute."""
        return await self._js(
            _script(
                "document.querySelector(SELECTOR)?.getAttribute(NAME) ?? null",
                SELECTOR=selector,
                NAME=name,
            )
        )

    async def value(self, selector: str) -> str | None:
        """The current value of an input, textarea or select."""
        return await self._js(
            _script("document.querySelector(SELECTOR)?.value ?? null", SELECTOR=selector)
        )

    async def wait_for(
        self,
        selector: str,
        *,
        timeout: float | None = None,
        visible: bool = False,
        hidden: bool = False,
    ) -> None:
        """Wait until an element matches (and is visible), or until none is visible."""
        # The page answers as soon as the document changes, without a round trip each time;
        # a timer covers what changes without a mutation (layout, styles). Each call waits
        # up to a second there, so that a new document is asked again.
        expression = _script(
            """new Promise((resolve, reject) => {
          let observer = null, timer = 0, ticker = 0;
          const met = () => {
            const e = document.querySelector(SELECTOR);
            let shown = false;
            if (e) {
              const r = e.getBoundingClientRect(), s = getComputedStyle(e);
              shown = r.width > 0 && r.height > 0 && s.visibility !== 'hidden'
                      && s.display !== 'none';
            }
            if (HIDDEN) return !shown;
            return VISIBLE ? shown : !!e;
          };
          const finish = (value, error) => {
            if (observer) observer.disconnect();
            clearTimeout(timer);
            clearInterval(ticker);
            if (error) reject(error); else resolve(value);
          };
          const check = () => {
            try {
              if (met()) finish(true);
            } catch (error) {
              finish(false, error);
            }
          };
          observer = new MutationObserver(check);
          observer.observe(document, {childList: true, subtree: true, attributes: true,
                                      characterData: true});
          ticker = setInterval(check, 50);
          timer = setTimeout(() => finish(false), 1000);
          check();
        })""",
            SELECTOR=selector,
            VISIBLE=visible,
            HIDDEN=hidden,
        )
        async with compat.timeout(self.timeout if timeout is None else timeout):
            while True:
                try:
                    if await self._js(expression):
                        return
                except ProtocolError as error:
                    if "context" not in str(error).lower():
                        raise
                    await asyncio.sleep(0.05)  # A navigation replaced the document: ask anew.

    # Input.

    @property
    def _top(self) -> Any:
        """The page this document belongs to: the page itself, or the page of a frame."""
        raise NotImplementedError

    @property
    def _state(self) -> InputState:
        return self._top.input_state

    def _human(self, humanize: bool | None) -> bool:
        return bool(self._top.humanize if humanize is None else humanize)

    async def _view(self) -> tuple[float, float]:
        """The size of the page's window, in CSS pixels."""
        view = (await self._input("Page.getLayoutMetrics", {}))["cssVisualViewport"]
        return view["clientWidth"], view["clientHeight"]

    async def _found(self, selector: str, group: str, expression: str | None = None) -> str:
        """The first matching element, or the one `expression` gives, as a remote object."""
        expression = expression or query(selector)
        if is_ref(selector):
            params = {"expression": expression, "objectGroup": group}
            found = raise_for(await self._isolated(params)).get("objectId")
        else:
            found = await self._object(expression, group)
        if found is None:
            raise LeanpageError(f"No element matches {selector!r}")
        return found

    async def _quad(self, found: str) -> list[float] | None:
        """The element's box on the page, as four corners, or None when it has no area."""
        quads = (await self._send("DOM.getContentQuads", {"objectId": found}))["quads"]
        for quad in quads:
            xs, ys = quad[0::2], quad[1::2]
            if max(xs) - min(xs) >= 1 and max(ys) - min(ys) >= 1:
                left, top = await self._offset()
                return [value + (top if index % 2 else left) for index, value in enumerate(quad)]
        return None

    async def _point(
        self, selector: str, group: str, like_a_person: bool = False, expression=None
    ) -> tuple[int, int, list[float]]:
        """Where the mouse goes on the first matching element, after scrolling to it, and
        the element's box. The middle; with humanize, somewhere around the middle of the
        part that shows, after turning the wheel to it."""
        found = await self._found(selector, group, expression)
        if like_a_person and self._top is self:
            await self._wheel_into_view(found)
        else:
            await self._send("DOM.scrollIntoViewIfNeeded", {"objectId": found})
        await self._settled()
        quad = await self._quad(found)
        if quad is None:
            raise LeanpageError(f"The element {selector!r} has no area to click")
        xs, ys = quad[0::2], quad[1::2]
        if not like_a_person:
            return round(sum(xs) / 4), round(sum(ys) / 4), quad
        width, height = await self._view()
        if min(xs) < 0 or min(ys) < 0 or max(xs) > width or max(ys) > height:
            left, top = max(min(xs), 0), max(min(ys), 0)
            right, bottom = max(min(max(xs), width), left + 1), max(min(max(ys), height), top + 1)
            quad = [left, top, right, top, right, bottom, left, bottom]
        x, y = human.spot(quad, self._state.random)
        return x, y, quad

    async def _area(self) -> tuple[float, float, float, float]:
        """Where this document shows in the page's window: left, top, right, bottom."""
        width, height = await self._view()
        return 0.0, 0.0, width, height

    async def _mouse_over(self, area: tuple[float, float, float, float]) -> None:
        """Make sure the mouse is over an area of the window, as it is when a person turns
        the wheel there: a wheel turns whatever is under the mouse."""
        state = self._state
        left, top, right, bottom = area
        if state.position is not None:
            x, y = state.position
            if left <= x < right and top <= y < bottom:
                return
        x, y = human.spot([left, top, right, top, right, bottom, left, bottom], state.random)
        if state.position is None:
            await human.jump(self._input, state, x, y)  # Where the mouse is first seen.
        else:
            await human.glide(self._input, state, x, y, right - left, await self._view())

    async def _still(self, found: str, start: list[float] | None = None) -> None:
        """Wait until a scroll has come to rest: the element has left `start` and stops
        moving. A smooth scroll can begin a few frames after the wheel turned; one that
        has not begun within half a second is taken for a wheel that does not move it."""
        last = None
        for step in range(30):
            await asyncio.sleep(0.05)
            quad = await self._quad(found)
            if quad == last and (quad != start or step >= 9):
                return
            last = quad

    async def _wheel_into_view(self, found: str) -> None:
        """Turn the wheel until the element is in the window, as a person scrolls to it.
        When the wheel does not bring it (it is off to a side, or in a box that scrolls on
        its own), it is scrolled into view directly, as without humanize."""
        state = self._state
        width, height = await self._view()
        before = None
        for _ in range(4):
            quad = await self._quad(found)
            if quad is None:
                break
            xs, ys = quad[0::2], quad[1::2]
            top, bottom = min(ys), max(ys)
            if min(xs) < 0 or max(xs) > width:
                break
            if (top >= 0 and bottom <= height) or (top < 0 and bottom > height):
                return  # In view, or taller than the window and filling it.
            if (top, bottom) == before:
                break  # The wheel does not move it.
            before = (top, bottom)
            # Only now, with a wheel to turn, does the mouse have to be over the page: put
            # there earlier, it could land on the element and never travel to it.
            await self._mouse_over((0.0, 0.0, width, height))
            goal = height * state.random.uniform(0.3, 0.6)
            await human.turn_wheel(self._input, state, (top + bottom) / 2 - goal)
            await self._still(found, quad)
        await self._send("DOM.scrollIntoViewIfNeeded", {"objectId": found})

    async def _reach(self, selector: str, like_a_person: bool, expression=None, send=None) -> None:
        """Bring the mouse onto the first matching element: straight to its middle, or
        along a hand's path to some point of it. A person's mouse that is on the element
        already stays where it is. `send` takes the straight move instead of the page."""
        state = self._state
        # A person's hand follows an element that moved while it travelled: a scroll that
        # was still running, content that appeared above it. Looked at again on arrival.
        for _ in range(3 if like_a_person else 1):
            x, y, quad = await self._located(selector, like_a_person, expression)
            if not like_a_person:
                await human.jump(send or self._input, state, x, y)
                return
            if state.position is not None and _inside(state.position, quad):
                return
            width = max(quad[0::2]) - min(quad[0::2])
            await human.glide(self._input, state, x, y, width, await self._view())

    async def _located(self, selector: str, like_a_person: bool, expression=None):
        """`_point`, asked again when the page put a new element in the found one's place
        meanwhile, as a list of suggestions does while they arrive."""
        for attempt in range(5):
            group = f"leanpage-{next(_groups)}"
            try:
                return await self._point(selector, group, like_a_person, expression)
            except ProtocolError as error:
                gone = ("detached", "could not compute")
                if attempt == 4 or not any(word in str(error).lower() for word in gone):
                    raise
            finally:
                # Not waited for: nothing that follows uses the group's objects.
                spawn(self._release(group))
            await asyncio.sleep(0.05)
        raise AssertionError("unreachable")

    async def _release(self, group: str) -> None:
        try:
            await self._send("Runtime.releaseObjectGroup", {"objectGroup": group}, timeout=2)
        except (LeanpageError, TimeoutError):
            pass  # The document went away, and its objects with it.

    async def click(
        self,
        selector: str,
        *,
        button: str = "left",
        count: int = 1,
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> None:
        """Click the first matching element with the mouse, once it is visible.

        `button` is "left", "right" or "middle"; `count=2` is a double click. With
        `humanize` (by default the page's setting) the mouse travels to the element and
        the button stays down for a moment, as a person's does.
        """
        if button not in human.BUTTONS:
            raise ValueError('button must be "left", "right" or "middle"')
        await self.wait_for(selector, visible=True, timeout=timeout)
        if self._human(humanize):
            await self._reach(selector, True)
            await self._clicks(button, count, True)
            return
        # The move and the clicks go out together, none waiting for the one before to be
        # taken; the page gets them in this order all the same.
        batch = _Batch()
        await self._reach(selector, False, send=batch.add)
        await self._clicks(button, count, False, send=batch.add)
        await self._inputs(batch.calls)

    async def _clicks(self, button: str, count: int, like_a_person: bool, send=None) -> None:
        """Press and release a button where the mouse is, `count` times."""
        send = send or self._input
        state = self._state
        for click in range(1, count + 1):
            if like_a_person:
                await asyncio.sleep(state.random.uniform(0.05, 0.16))
            await human.press(send, state, button, click)
            if like_a_person:
                await asyncio.sleep(state.random.uniform(0.05, 0.13))
            await human.release(send, state, button, click)

    async def hover(
        self, selector: str, *, timeout: float | None = None, humanize: bool | None = None
    ) -> None:
        """Move the mouse over the first matching element."""
        await self.wait_for(selector, visible=True, timeout=timeout)
        await self._reach(selector, self._human(humanize))

    async def mouse_down(
        self,
        selector: str | None = None,
        *,
        button: str = "left",
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> None:
        """Press a mouse button and keep it down until `mouse_up()`: on the first matching
        element, which the mouse goes to first, or where the mouse is."""
        if button not in human.BUTTONS:
            raise ValueError('button must be "left", "right" or "middle"')
        like_a_person = self._human(humanize)
        if selector is not None:
            await self.wait_for(selector, visible=True, timeout=timeout)
            await self._reach(selector, like_a_person)
        elif self._state.position is None:
            raise LeanpageError("The mouse is not on the page yet: give a selector or move it")
        if like_a_person:
            await asyncio.sleep(self._state.random.uniform(0.05, 0.16))
        await human.press(self._input, self._state, button)

    async def mouse_up(
        self,
        selector: str | None = None,
        *,
        button: str = "left",
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> None:
        """Let a mouse button go: over the first matching element, which the mouse goes to
        with the button still down (a drag), or where the mouse is."""
        if button not in human.BUTTONS:
            raise ValueError('button must be "left", "right" or "middle"')
        like_a_person = self._human(humanize)
        if selector is not None:
            await self.wait_for(selector, visible=True, timeout=timeout)
            await self._reach(selector, like_a_person)
        elif self._state.position is None:
            raise LeanpageError("The mouse is not on the page yet: give a selector or move it")
        if like_a_person:
            await asyncio.sleep(self._state.random.uniform(0.04, 0.12))
        await human.release(self._input, self._state, button)

    async def focus(self, selector: str, *, timeout: float | None = None) -> None:
        await self.wait_for(selector, timeout=timeout)
        await self._js(_script("document.querySelector(SELECTOR).focus()", SELECTOR=selector))

    async def _click_into(self, selector: str, timeout: float | None) -> None:
        """Give an element the focus as a person does: a field with a click, unless it has
        the focus already, and the caret then goes to the end of what it holds. Anything
        else (a button, a link) gets it as from the Tab key, so that nothing is clicked."""
        await self.wait_for(selector, timeout=timeout)
        focused, visible, editable = await self._js(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          const r = e.getBoundingClientRect(), s = getComputedStyle(e);
          return [document.activeElement === e,
                  r.width > 0 && r.height > 0 && s.visibility !== 'hidden',
                  EDITABLE];
        })()""".replace("EDITABLE", _EDITABLE),
                SELECTOR=selector,
            )
        )
        if focused:
            return
        if not (visible and editable):
            await self.focus(selector, timeout=timeout)
            return
        await self.click(selector, timeout=timeout, humanize=True)
        await self._js(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          if ((e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement)
              && typeof e.selectionStart === 'number' && e.value)
            e.setSelectionRange(e.value.length, e.value.length);
        })()""",
                SELECTOR=selector,
            )
        )

    async def fill(self, selector: str, value: str, *, timeout: float | None = None) -> None:
        """Set the value of an input or textarea at once, as autofill does.

        The page gets `input` and `change` events. `type()` sends key presses instead.
        """
        await self.wait_for(selector, visible=True, timeout=timeout)
        await self._js(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          if (!(e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement))
            throw new Error('fill() needs an input or a textarea');
          e.focus();
          const proto = e instanceof HTMLTextAreaElement
            ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          Object.getOwnPropertyDescriptor(proto, 'value').set.call(e, VALUE);
          e.dispatchEvent(new Event('input', {bubbles: true}));
          e.dispatchEvent(new Event('change', {bubbles: true}));
        })()""",
                SELECTOR=selector,
                VALUE=value,
            )
        )

    async def _key_event(
        self, kind: str, key: tuple, modifiers: int, text: bool, repeat: bool = False, send=None
    ) -> None:
        name, code, key_code, typed = key
        params = {
            "type": kind,
            "key": name,
            "code": code,
            "windowsVirtualKeyCode": key_code,
            "modifiers": modifiers,
        }
        if text and typed and not modifiers & 0b0111:  # Alt, Control, Meta: a shortcut.
            params |= {"text": typed, "unmodifiedText": typed}
        if _MAC and kind != "keyUp" and modifiers & 0b1101 and not modifiers & 2:
            command = _MAC_COMMANDS.get(
                (modifiers & 0b1101, name.lower() if len(name) == 1 else name)
            )
            if command:
                params["commands"] = [command]
        if repeat:
            params["autoRepeat"] = True
        await (send or self._input)("Input.dispatchKeyEvent", params)

    async def press(
        self,
        selector: str | None,
        key: str,
        *,
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> None:
        """Press a key or a combination on an element, or on whatever has the focus.

        Keys are named as in the browser: "Enter", "Tab", "Escape", "ArrowDown", "a",
        "Control+a", "Shift+Tab". With `humanize` each key stays down for a moment, and a
        field gets the focus with a click.
        """
        if selector is not None:
            if self._human(humanize):
                await self._click_into(selector, timeout)
            else:
                await self.focus(selector, timeout=timeout)
        names = key.split("+") if key != "+" else ["+"]
        held = [_ALIASES.get(name, name) for name in names[:-1]]
        unknown = [name for name in held if name not in _MODIFIERS]
        last = _key(names[-1])
        if unknown or last is None:
            raise ValueError(f"Unknown key {key!r}")
        like_a_person = self._human(humanize)
        state = self._state
        modifiers = state.modifiers
        pressed = []
        for name in held:
            if modifiers & _MODIFIERS[name]:
                continue  # Held already, with key_down().
            modifiers |= _MODIFIERS[name]
            pressed.append(name)
            await self._key_event("rawKeyDown", _NAMED_KEYS[name], modifiers, False)
            if like_a_person:
                await asyncio.sleep(state.random.uniform(0.04, 0.1))
        await self._key_event("keyDown" if last[3] else "rawKeyDown", last, modifiers, True)
        if like_a_person:
            await asyncio.sleep(human.key_hold(state.random))
        await self._key_event("keyUp", last, modifiers, False)
        for name in reversed(pressed):
            if like_a_person:
                await asyncio.sleep(state.random.uniform(0.02, 0.08))
            modifiers &= ~_MODIFIERS[name]
            await self._key_event("keyUp", _NAMED_KEYS[name], modifiers, False)

    async def key_down(self, key: str) -> None:
        """Press one key and keep it down until `key_up()`: "Shift", "Control", "a", "Enter".

        While a modifier is down, the clicks and keys that follow carry it (Shift and a
        click is a Shift+click). Pressing a key that is down again repeats it, as a key
        that is held does.
        """
        name = _ALIASES.get(key, key)
        found = _key(name)
        if found is None:
            raise ValueError(f"Unknown key {key!r}: key_down() takes one key")
        state = self._state
        repeat = name in state.keys
        state.keys.add(name)
        if name in _MODIFIERS:
            state.modifiers |= _MODIFIERS[name]
            await self._key_event("rawKeyDown", found, state.modifiers, False, repeat)
        else:
            kind = "keyDown" if found[3] else "rawKeyDown"
            await self._key_event(kind, found, state.modifiers, True, repeat)

    async def key_up(self, key: str) -> None:
        """Let go of a key that `key_down()` pressed."""
        name = _ALIASES.get(key, key)
        found = _key(name)
        if found is None:
            raise ValueError(f"Unknown key {key!r}: key_up() takes one key")
        state = self._state
        state.keys.discard(name)
        if name in _MODIFIERS:
            state.modifiers &= ~_MODIFIERS[name]
        await self._key_event("keyUp", found, state.modifiers, False)

    async def type(
        self,
        selector: str | None,
        text: str,
        *,
        delay: float = 0,
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> None:
        """Type text key by key into an element, or into whatever has the focus.

        Each character is a key press, with Shift down for capitals and symbols as on a US
        keyboard; `delay` seconds pass between them. Characters no US keyboard has
        (Cyrillic, emoji) arrive as typed text without key events. With `humanize` the
        element gets the focus by a click, keys stay down for a moment, and the pauses
        vary around `delay` (around 0.12 s when it is 0).
        """
        like_a_person = self._human(humanize)
        if selector is not None:
            if like_a_person:
                await self._click_into(selector, timeout)
            else:
                await self.focus(selector, timeout=timeout)
        state = self._state
        rng = state.random
        shift = _NAMED_KEYS["Shift"]
        shifted = False  # Shift is down for this text (and not held with key_down()).
        # Without pauses the keys go out together, none waiting for the one before to be
        # taken; the page gets them in this order all the same.
        batch = None if like_a_person or delay else _Batch()
        send = batch.add if batch is not None else self._input
        for index, char in enumerate(text):
            if index and like_a_person:
                await asyncio.sleep(human.key_gap(rng, delay or None, text[index - 1]))
            elif index and delay:
                await asyncio.sleep(delay)
            key = _key("Enter" if char == "\n" else char)
            if key is None:
                await send("Input.insertText", {"text": char})
                continue
            if _needs_shift(char) and not shifted and not state.modifiers & 8:
                await self._key_event("rawKeyDown", shift, state.modifiers | 8, False, send=send)
                shifted = True
                if like_a_person:
                    await asyncio.sleep(rng.uniform(0.03, 0.09))
            modifiers = state.modifiers | (8 if _needs_shift(char) else 0)
            await self._key_event("keyDown", key, modifiers, True, send=send)
            if like_a_person:
                await asyncio.sleep(human.key_hold(rng))
            await self._key_event("keyUp", key, modifiers, False, send=send)
            following = text[index + 1] if index + 1 < len(text) else ""
            if shifted and not _needs_shift(following):
                if like_a_person:
                    await asyncio.sleep(rng.uniform(0.02, 0.06))
                await self._key_event("keyUp", shift, state.modifiers, False, send=send)
                shifted = False
        if batch is not None and batch.calls:
            await self._inputs(batch.calls)

    async def select(
        self,
        selector: str,
        value: str | list[str] | None = None,
        *,
        label: str | list[str] | None = None,
        index: int | list[int] | None = None,
        timeout: float | None = None,
        humanize: bool | None = None,
    ) -> list[str]:
        """Choose options of a <select> by value, by visible label or by position.

        Lists choose several options of a multiple select. Returns the chosen values. With
        `humanize` one option of a closed select is reached with the arrow keys, so the page
        gets the input and change events a keyboard makes.
        """
        given = [
            (kind, item)
            for kind, item in (("value", value), ("label", label), ("index", index))
            if item is not None
        ]
        if len(given) != 1:
            raise ValueError("Give exactly one of value, label or index")
        kind, wanted = given[0]
        wanted = wanted if isinstance(wanted, list) else [wanted]
        await self.wait_for(selector, timeout=timeout)
        if self._human(humanize) and len(wanted) == 1:
            chosen = await self._select_by_keys(selector, kind, wanted[0])
            if chosen is not None:
                return chosen
        return await self._js(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          if (!(e instanceof HTMLSelectElement)) throw new Error('select() needs a <select>');
          const options = [...e.options];
          const chosen = WANTED.map(item => {
            const found = options.find((o, i) =>
              KIND === 'value' ? o.value === item :
              KIND === 'label' ? o.label.trim() === String(item).trim() : i === item);
            if (!found) throw new Error(`No option with ${KIND} ${JSON.stringify(item)}`);
            return found;
          });
          if (chosen.length > 1 && !e.multiple)
            throw new Error('Several options for a select that takes one');
          for (const o of options) o.selected = chosen.includes(o);
          e.dispatchEvent(new Event('input', {bubbles: true}));
          e.dispatchEvent(new Event('change', {bubbles: true}));
          return chosen.map(o => o.value);
        })()""",
                SELECTOR=selector,
                WANTED=wanted,
                KIND=kind,
            )
        )

    async def _select_by_keys(self, selector: str, kind: str, wanted) -> list[str] | None:
        """Choose an option of a closed select as from the keyboard: the focus, then arrow
        keys past the disabled options, as Chrome on Windows and Linux moves through them.
        None where that does not apply: a multiple select, a disabled option, or a Mac,
        where an arrow key opens the list instead."""
        steps = await self._js(
            _script(
                """(() => {
          const e = document.querySelector(SELECTOR);
          if (!(e instanceof HTMLSelectElement)) throw new Error('select() needs a <select>');
          if (e.multiple || e.disabled || /Mac|iP/.test(navigator.platform)) return null;
          const options = [...e.options];
          const target = options.findIndex((o, i) =>
            KIND === 'value' ? o.value === ITEM :
            KIND === 'label' ? o.label.trim() === String(ITEM).trim() : i === ITEM);
          if (target < 0) throw new Error(`No option with ${KIND} ${JSON.stringify(ITEM)}`);
          const usable = options.map((o, i) => i).filter(i => !options[i].disabled);
          const here = usable.indexOf(e.selectedIndex), there = usable.indexOf(target);
          return here < 0 || there < 0 ? null : there - here;
        })()""",
                SELECTOR=selector,
                KIND=kind,
                ITEM=wanted,
            )
        )
        if steps is None:
            return None
        rng = self._state.random
        await self.focus(selector)
        for step in range(abs(steps)):
            if step:
                await asyncio.sleep(human.key_gap(rng))
            await self.press(None, "ArrowDown" if steps > 0 else "ArrowUp", humanize=True)
        value = _script("document.querySelector(SELECTOR).value", SELECTOR=selector)
        reached = await self._js(value)
        expected = await self._js(
            _script(
                """(() => {
          const options = [...document.querySelector(SELECTOR).options];
          const found = options.find((o, i) =>
            KIND === 'value' ? o.value === ITEM :
            KIND === 'label' ? o.label.trim() === String(ITEM).trim() : i === ITEM);
          return found.value;
        })()""",
                SELECTOR=selector,
                KIND=kind,
                ITEM=wanted,
            )
        )
        return [reached] if reached == expected else None

    async def _set_checked(
        self, selector: str, wanted: bool, timeout: float | None, humanize: bool | None = None
    ) -> None:
        await self.wait_for(selector, timeout=timeout)
        state = _script(
            """(() => {
          const e = document.querySelector(SELECTOR);
          if (!(e instanceof HTMLInputElement) || !['checkbox', 'radio'].includes(e.type))
            throw new Error('check() needs a checkbox or a radio button');
          const r = e.getBoundingClientRect(), s = getComputedStyle(e);
          return [e.checked, r.width > 0 && r.height > 0 && s.visibility !== 'hidden'];
        })()""",
            SELECTOR=selector,
        )
        checked, visible = await self._js(state)
        if checked == wanted:
            return
        like_a_person = self._human(humanize)
        if visible:
            await self.click(selector, timeout=timeout, humanize=humanize)
        elif like_a_person and await self._js(_script(f"!!{_LABEL}", SELECTOR=selector)):
            # Styled checkboxes hide the input itself; a person clicks its label.
            await self._reach(selector, True, _script(_LABEL, SELECTOR=selector))
            await self._clicks("left", 1, True)
        else:  # Styled checkboxes hide the input itself; its label takes the click.
            await self._js(_script("document.querySelector(SELECTOR).click()", SELECTOR=selector))
        if (await self._js(state))[0] != wanted:
            raise LeanpageError(f"{selector!r} did not change: the page prevented it")

    async def check(
        self, selector: str, *, timeout: float | None = None, humanize: bool | None = None
    ) -> None:
        """Make sure a checkbox or radio button is checked, clicking it if needed."""
        await self._set_checked(selector, True, timeout, humanize)

    async def uncheck(
        self, selector: str, *, timeout: float | None = None, humanize: bool | None = None
    ) -> None:
        await self._set_checked(selector, False, timeout, humanize)

    async def upload(self, selector: str, *paths: str | Path, timeout: float | None = None) -> None:
        """Choose files for an <input type=file>, as the file dialog would."""
        files = [Path(path).resolve() for path in paths]
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"No such file: {', '.join(missing)}")
        await self.wait_for(selector, timeout=timeout)
        group = f"leanpage-{next(_groups)}"
        try:
            found = await self._found(selector, group)
            await self._send(
                "DOM.setFileInputFiles", {"files": [str(path) for path in files], "objectId": found}
            )
        finally:
            await self._release(group)

    async def scroll(
        self,
        selector: str | None = None,
        *,
        dx: float = 0,
        dy: float = 0,
        humanize: bool | None = None,
    ) -> None:
        """Scroll an element into view, or the document by `dx`/`dy` pixels. With
        `humanize` the wheel turns where the mouse is, in notches of 100 pixels."""
        like_a_person = self._human(humanize)
        if selector is not None:
            group = f"leanpage-{next(_groups)}"
            try:
                await self._point(selector, group, like_a_person)
            finally:
                await self._release(group)
            return
        if not like_a_person:
            await self.evaluate(f"window.scrollBy({float(dx)}, {float(dy)})")
            return
        await self._mouse_over(await self._area())
        if dy:
            await human.turn_wheel(self._input, self._state, dy)
        if dx:
            await human.turn_wheel(self._input, self._state, dx, sideways=True)
        # The page gets a wheel turn with its next frame, and scrolls smoothly after that:
        # a moment for it to come to rest, as a person's next move waits for it too.
        await asyncio.sleep(self._state.random.uniform(0.2, 0.35))


def raise_for(reply: dict) -> dict:
    """The result of a Runtime.evaluate or callFunctionOn reply, or its error."""
    if "exceptionDetails" in reply:
        detail = reply["exceptionDetails"]
        raise JavaScriptError(detail.get("exception", {}).get("description", detail["text"]))
    return reply.get("result", {})


def value_of(result: dict) -> Any:
    if "unserializableValue" in result:
        return result["unserializableValue"]
    return result.get("value")
