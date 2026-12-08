"""What can be done to the elements of a page or of one of its frames.

A page and a frame differ only in where their scripts run and where their input goes; both
are `Actions`. Clicks, typing and hovering are real input events sent to the page, at the
place where the element is on screen, so they behave like a person's: the page's own
handlers run, and a covered or off-screen element is scrolled to first.
"""

import asyncio
import itertools
import json
import re
from pathlib import Path
from typing import Any

from . import compat
from .errors import JavaScriptError, LeanpageError

_groups = itertools.count(1)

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
_ALIASES = {"Esc": "Escape", "Ctrl": "Control", "Cmd": "Meta", "Return": "Enter", " ": "Space"}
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


def _script(template: str, **values) -> str:
    """Put JSON values into a script template; user data is never rewritten afterwards."""
    pattern = r"\b(?:" + "|".join(map(re.escape, values)) + r")\b"
    return re.sub(pattern, lambda match: json.dumps(values[match.group()]), template)


class Actions:
    """Element access shared by pages and frames.

    A subclass provides `timeout`, `evaluate()`, `_object()` (an element's remote object in
    its JavaScript world), `_send()` (a protocol command where its document lives),
    `_input()` (an input event for the whole page) and `_offset()` (where its document's
    top-left corner is on the page).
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

    async def _offset(self) -> tuple[float, float]:
        return 0.0, 0.0

    async def _settled(self) -> None:
        """Wait until the page's input routing knows where things are after a scroll."""

    # Reading.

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

    async def title(self) -> str:
        return await self.evaluate("document.title")

    async def text(self, selector: str = "body") -> str | None:
        """The text of the first matching element, or None when there is none."""
        return await self.evaluate(
            _script("document.querySelector(SELECTOR)?.textContent ?? null", SELECTOR=selector)
        )

    async def texts(self, selector: str) -> list[str]:
        """The text of every matching element."""
        return await self.evaluate(
            _script(
                "[...document.querySelectorAll(SELECTOR)].map(e => e.textContent)",
                SELECTOR=selector,
            )
        )

    async def count(self, selector: str) -> int:
        return await self.evaluate(
            _script("document.querySelectorAll(SELECTOR).length", SELECTOR=selector)
        )

    async def attribute(self, selector: str, name: str) -> str | None:
        """An attribute of the first matching element; None without element or attribute."""
        return await self.evaluate(
            _script(
                "document.querySelector(SELECTOR)?.getAttribute(NAME) ?? null",
                SELECTOR=selector,
                NAME=name,
            )
        )

    async def value(self, selector: str) -> str | None:
        """The current value of an input, textarea or select."""
        return await self.evaluate(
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
        expression = _script(
            """(() => {
          const e = document.querySelector(SELECTOR);
          let shown = false;
          if (e) {
            const r = e.getBoundingClientRect(), s = getComputedStyle(e);
            shown = r.width > 0 && r.height > 0 && s.visibility !== 'hidden'
                    && s.display !== 'none';
          }
          if (HIDDEN) return !shown;
          return VISIBLE ? shown : !!e;
        })()""",
            SELECTOR=selector,
            VISIBLE=visible,
            HIDDEN=hidden,
        )
        async with compat.timeout(self.timeout if timeout is None else timeout):
            while not await self.evaluate(expression):
                await asyncio.sleep(0.05)

    # Input.

    async def _point(self, selector: str, group: str) -> tuple[float, float]:
        """Where to click the first matching element, on the page, after scrolling to it."""
        found = await self._object(f"document.querySelector({json.dumps(selector)})", group)
        if found is None:
            raise LeanpageError(f"No element matches {selector!r}")
        await self._send("DOM.scrollIntoViewIfNeeded", {"objectId": found})
        await self._settled()
        quads = (await self._send("DOM.getContentQuads", {"objectId": found}))["quads"]
        for quad in quads:
            xs, ys = quad[0::2], quad[1::2]
            if max(xs) - min(xs) >= 1 and max(ys) - min(ys) >= 1:
                left, top = await self._offset()
                return left + sum(xs) / 4, top + sum(ys) / 4
        raise LeanpageError(f"The element {selector!r} has no area to click")

    async def _release(self, group: str) -> None:
        try:
            await self._send("Runtime.releaseObjectGroup", {"objectGroup": group}, timeout=2)
        except (LeanpageError, TimeoutError):
            pass  # The document went away, and its objects with it.

    async def _mouse(self, kind: str, x: float, y: float, **extra) -> None:
        await self._input("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra})

    async def click(
        self,
        selector: str,
        *,
        button: str = "left",
        count: int = 1,
        timeout: float | None = None,
    ) -> None:
        """Click the first matching element with the mouse, once it is visible.

        `button` is "left", "right" or "middle"; `count=2` is a double click.
        """
        if button not in {"left", "right", "middle"}:
            raise ValueError('button must be "left", "right" or "middle"')
        await self.wait_for(selector, visible=True, timeout=timeout)
        group = f"leanpage-{next(_groups)}"
        try:
            x, y = await self._point(selector, group)
        finally:
            await self._release(group)
        await self._mouse("mouseMoved", x, y)
        for click in range(1, count + 1):
            for kind in ("mousePressed", "mouseReleased"):
                await self._mouse(kind, x, y, button=button, clickCount=click)

    async def hover(self, selector: str, *, timeout: float | None = None) -> None:
        """Move the mouse over the first matching element."""
        await self.wait_for(selector, visible=True, timeout=timeout)
        group = f"leanpage-{next(_groups)}"
        try:
            x, y = await self._point(selector, group)
        finally:
            await self._release(group)
        await self._mouse("mouseMoved", x, y)

    async def focus(self, selector: str, *, timeout: float | None = None) -> None:
        await self.wait_for(selector, timeout=timeout)
        await self.evaluate(_script("document.querySelector(SELECTOR).focus()", SELECTOR=selector))

    async def fill(self, selector: str, value: str, *, timeout: float | None = None) -> None:
        """Set the value of an input or textarea at once, as autofill does.

        The page gets `input` and `change` events. `type()` sends key presses instead.
        """
        await self.wait_for(selector, visible=True, timeout=timeout)
        await self.evaluate(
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

    async def _key_event(self, kind: str, key: tuple, modifiers: int, text: bool) -> None:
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
        await self._input("Input.dispatchKeyEvent", params)

    async def press(self, selector: str | None, key: str, *, timeout: float | None = None) -> None:
        """Press a key or a combination on an element, or on whatever has the focus.

        Keys are named as in the browser: "Enter", "Tab", "Escape", "ArrowDown", "a",
        "Control+a", "Shift+Tab".
        """
        if selector is not None:
            await self.focus(selector, timeout=timeout)
        names = key.split("+") if key != "+" else ["+"]
        held = [_ALIASES.get(name, name) for name in names[:-1]]
        unknown = [name for name in held if name not in _MODIFIERS]
        last = _key(names[-1])
        if unknown or last is None:
            raise ValueError(f"Unknown key {key!r}")
        modifiers = 0
        for name in held:
            modifiers |= _MODIFIERS[name]
            await self._key_event("rawKeyDown", _NAMED_KEYS[name], modifiers, False)
        await self._key_event("keyDown" if last[3] else "rawKeyDown", last, modifiers, True)
        await self._key_event("keyUp", last, modifiers, False)
        for name in reversed(held):
            modifiers &= ~_MODIFIERS[name]
            await self._key_event("keyUp", _NAMED_KEYS[name], modifiers, False)

    async def type(
        self,
        selector: str | None,
        text: str,
        *,
        delay: float = 0,
        timeout: float | None = None,
    ) -> None:
        """Type text key by key into an element, or into whatever has the focus.

        Each character is a key press; `delay` seconds pass between them. Characters no US
        keyboard has (Cyrillic, emoji) arrive as typed text without key events.
        """
        if selector is not None:
            await self.focus(selector, timeout=timeout)
        for index, char in enumerate(text):
            if index and delay:
                await asyncio.sleep(delay)
            key = _key("Enter" if char == "\n" else char)
            if key is None:
                await self._input("Input.insertText", {"text": char})
                continue
            shift = 8 if char in _SHIFTED or char.isupper() else 0
            await self._key_event("keyDown", key, shift, True)
            await self._key_event("keyUp", key, shift, False)

    async def select(
        self,
        selector: str,
        value: str | list[str] | None = None,
        *,
        label: str | list[str] | None = None,
        index: int | list[int] | None = None,
        timeout: float | None = None,
    ) -> list[str]:
        """Choose options of a <select> by value, by visible label or by position.

        Lists choose several options of a multiple select. Returns the chosen values.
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
        return await self.evaluate(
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

    async def _set_checked(self, selector: str, wanted: bool, timeout: float | None) -> None:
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
        checked, visible = await self.evaluate(state)
        if checked == wanted:
            return
        if visible:
            await self.click(selector, timeout=timeout)
        else:  # Styled checkboxes hide the input itself; its label takes the click.
            await self.evaluate(
                _script("document.querySelector(SELECTOR).click()", SELECTOR=selector)
            )
        if (await self.evaluate(state))[0] != wanted:
            raise LeanpageError(f"{selector!r} did not change: the page prevented it")

    async def check(self, selector: str, *, timeout: float | None = None) -> None:
        """Make sure a checkbox or radio button is checked, clicking it if needed."""
        await self._set_checked(selector, True, timeout)

    async def uncheck(self, selector: str, *, timeout: float | None = None) -> None:
        await self._set_checked(selector, False, timeout)

    async def upload(self, selector: str, *paths: str | Path, timeout: float | None = None) -> None:
        """Choose files for an <input type=file>, as the file dialog would."""
        files = [Path(path).resolve() for path in paths]
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"No such file: {', '.join(missing)}")
        await self.wait_for(selector, timeout=timeout)
        group = f"leanpage-{next(_groups)}"
        try:
            found = await self._object(f"document.querySelector({json.dumps(selector)})", group)
            if found is None:
                raise LeanpageError(f"No element matches {selector!r}")
            await self._send(
                "DOM.setFileInputFiles", {"files": [str(path) for path in files], "objectId": found}
            )
        finally:
            await self._release(group)

    async def scroll(self, selector: str | None = None, *, dx: float = 0, dy: float = 0) -> None:
        """Scroll an element into view, or scroll the document by `dx`/`dy` pixels."""
        if selector is not None:
            group = f"leanpage-{next(_groups)}"
            try:
                await self._point(selector, group)
            finally:
                await self._release(group)
            return
        await self.evaluate(f"window.scrollBy({float(dx)}, {float(dy)})")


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
