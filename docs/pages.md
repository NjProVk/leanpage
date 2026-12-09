# Pages you click, type into and keep open

`session.get()` loads a page and hands back what it found. When a page has to be worked,
with a button to press, a form to fill or something inside an `<iframe>`, open it instead:

```python
from leanpage import Session

with Session(proxy="http://user:password@host:8080") as session:
    with session.open("https://example.com/login") as page:
        page.fill("#email", "me@example.com")
        page.type("#password", "secret", delay=0.05)    # key by key
        page.press("#password", "Enter")
        page.wait_for(".dashboard")
        print(page.title(), page.url)
        print(page.texts(".notification"))
```

`AsyncSession.open()` is the same with `await`:

```python
async with AsyncSession() as session:
    async with await session.open("https://example.com") as page:
        await page.click("button#start")
```

A page from `open()` belongs to its session: its cookies, proxy (with a pool, the next one),
User-Agent, headers and privacy settings are the session's, and cookies the page receives
stay in the session for later `get()` calls. It runs in the same Chromium as every other
session. While it is open it takes one of the browser's `max_pages` slots; close it, or use
it as a context manager. Closing the session closes its pages.

`open()` without an address gives a blank page; `page.goto(url)` loads one later, and the
same page can go to many addresses. Options of `open()`: `wait_until` (`"domcontentloaded"`
by default, or `"load"`, `"networkidle"`, `"commit"`), `timeout`, and `block_resources`,
which defaults to images, media and fonts. Pass `block_resources=()` to load everything,
as for faithful screenshots. Stylesheets are never blocked here: a page without its styles
has its buttons in the wrong places.

## Reading

| Method | Returns |
| --- | --- |
| `title()` | `document.title` |
| `url` | The address of the page now (an attribute) |
| `text(selector="body")` | The text of the first match, or `None` |
| `texts(selector)` | The text of every match |
| `count(selector)` | How many elements match |
| `attribute(selector, name)` | An attribute of the first match, or `None` |
| `value(selector)` | The current value of an input, textarea or select |
| `content()` | The current HTML |
| `evaluate(js)` | The value of a JavaScript expression; a promise is awaited |
| `call(function, *args)` | `function` called with JSON arguments, without building code from strings |
| `snapshot()` | A `Document` of the current DOM, with `css()` (needs `leanpage[parse]`) |
| `screenshot(path=None, full_page=False)` | PNG bytes |

## Input

Clicks, typing and hovering are real input events. The mouse goes to the middle of the
element, after scrolling it into view, so the page's own handlers run and see `isTrusted`
events, as with a person at the keyboard.

| Method | Does |
| --- | --- |
| `click(selector, button="left", count=1)` | Clicks once the element is visible. `count=2` double-clicks. On a page, `wait_navigation=True` also waits for the page the click leads to |
| `hover(selector)` | Moves the mouse over it |
| `type(selector, text, delay=0)` | Focuses the element and presses a key for every character, `delay` seconds apart. Characters a US keyboard lacks (Cyrillic, emoji) arrive as typed text without key events. `selector=None` types into whatever has the focus |
| `press(selector, key)` | Presses a key or a combination: `"Enter"`, `"Tab"`, `"Escape"`, `"ArrowDown"`, `"Backspace"`, `"a"`, `"Control+a"`, `"Shift+Tab"`. `selector=None` presses on whatever has the focus |
| `fill(selector, value)` | Sets an input or textarea at once, as autofill does, with `input` and `change` events |
| `select(selector, value)` | Chooses options of a `<select>`: by `value`, `label=` or `index=`; a list for a multiple select. Returns the chosen values |
| `check(selector)`, `uncheck(selector)` | Makes a checkbox or radio button checked or not, clicking it if needed. A hidden styled input is clicked through its label |
| `upload(selector, *paths)` | Chooses files for an `<input type=file>` |
| `focus(selector)` | Gives it the focus |
| `scroll(selector)` / `scroll(dy=600)` | Scrolls an element into view, or the document by some pixels |
| `wait_for(selector, visible=False, hidden=False)` | Waits until an element exists, is visible, or is gone |

Every method that looks for an element waits for it up to the page's timeout; `timeout=`
changes that for one call. A missing element raises `TimeoutError`; a wrong one, such as
`select()` on a text field, raises `JavaScriptError`.

The middle button in Chromium starts its scroll-by-mouse mode, which takes the following
mouse movements for itself; use it only when that is what you want.

## Dialogs

`alert()`, `confirm()` and `prompt()` would stop a page until someone answers. Pages answer
them by themselves:

```python
page.dialogs = "accept"        # the default: OK, and a prompt's default text
page.dialogs = "dismiss"       # Cancel
page.dialogs = lambda dialog: "my answer" if dialog["type"] == "prompt" else True
print(page.last_dialog)        # {"type": "confirm", "message": "Sure?", "default": "", "url": ...}
```

A function gets the dialog and returns `True` (OK), `False` (Cancel) or the text for a prompt;
it can be `async`.

`page.dialogs = None` leaves dialogs to your own code: leanpage records `last_dialog` and does
not answer, so the page waits, as a browser with a person in front of it would, and the
`Page.javascriptDialogOpening` event reaches whoever listens for it on the page's session. Answer
with `page.send("Page.handleJavaScriptDialog", {"accept": True})`. A click that opens a dialog
returns only once it is answered. `AsyncBrowser(dialogs=...)` sets the same for every page the
browser opens or attaches.

## Frames

The document inside an `<iframe>` is a frame. It has every reading and input method of a page:

```python
frame = page.frame("iframe#payment")        # by a selector for the <iframe> element
frame = page.frame(name="checkout")         # by the frame's name
frame = page.frame(url="*stripe.com*")      # by address: a substring, or * and ? patterns
frame.fill("#card", "4242 4242 4242 4242")
frame.click("button[type=submit]")

inner = frame.frame("iframe")               # a frame inside a frame
for each in page.frames():                  # all of them, outer ones first
    print(each.name, each.url)
```

`frame()` waits until such a frame exists. Frames from other sites work as well: Chromium
may run them in a process of their own, and input still lands where the element is on the
page.

A frame's JavaScript runs in a world of its own. `evaluate()` there sees the frame's
document, but not the variables of the frame's scripts, and those scripts cannot see what you
run. On the page itself, `evaluate()` runs among the page's scripts, as before.

## The interactive API

`Browser.open()` from the interactive API ([browser-api.md](browser-api.md)) returns the same
kind of page, with the same methods. The difference is where the page lives: a `Browser`
starts a Chromium of its own and adds HTTP mode, pools and privacy profiles for many
identities; a session's page shares the one Chromium every session uses.
