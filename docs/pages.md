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

## Selectors

Every method that takes a selector takes a CSS selector, and these as well:

```python
page.click("text=Log in")                       # visible text
page.click('role=button[name="Save draft"]')    # the role and name a screen reader announces
page.text("xpath=//table//tr[2]/td[1]")         # XPath; a selector that starts with // too
page.click("@e4")                               # a ref from outline(), below
```

| Selector | Matches |
| --- | --- |
| `text=Log in` | Visible elements whose text contains "log in", ignoring case and runs of whitespace. Of nested elements, the innermost that holds the text. An input button's text is its value |
| `text="Log in"` | The same, but the whole text, exactly (whitespace still collapsed) |
| `role=button` | Elements with that ARIA role, given by a `role` attribute or by the element (`<button>`, `<a href>` is a `link`, `<input>` a `textbox`, `<select>` a `combobox`, `<h2>` a `heading`, ...). Hidden ones, and those inside `aria-hidden="true"`, are left out |
| `role=button[name="Save"]` | ...whose accessible name is "Save", ignoring case and whitespace: from `aria-labelledby`, `aria-label`, a field's `<label>`, its `title` or `placeholder`, an image's `alt`, or the text inside |
| `role=link[name*="price"]` | ...whose name contains "price" |
| `role=heading[level=2]`, `role=checkbox[checked]`, `[checked=false]` | ...in a state: `level`, `checked`, `disabled`, `expanded`, `selected`, `pressed` |
| `xpath=//ul/li[2]`, `//ul/li[2]` | What the XPath expression selects, hidden elements included, as with CSS |
| `@e4` | The element `outline()` named so |

A CSS selector costs exactly what it did before; the other kinds run a small search of their
own in the page, which walks the elements once. They look in the document itself,
not into shadow roots. A role selector that does not parse raises `ValueError` before anything
is sent; a wrong XPath raises `JavaScriptError`. `frame()` takes CSS only.

## An outline for agents

`outline()` lists what a person can use on the page, a line each, with the headings between
them, in a few hundred characters for an ordinary page. Each element has a ref that works as a
selector:

```python
print(page.outline())
```

```text
# Sign in
@e1 textbox "Email" value="me@example.com" required
@e2 textbox "Password" filled
@e3 checkbox "Remember me" checked
@e4 combobox "Country" value="Germany" options="France | Germany | Italy"
@e5 button "Sign in"
@e6 link "Forgot your password?"
```

```python
page.fill("@e2", "secret")
page.click("@e5")
```

Listed are visible links, buttons, fields, selects with their options, checkboxes and radio
buttons, tabs, menu items, sliders, and elements with an `onclick` or a `tabindex`, open
shadow roots included; elements inside `aria-hidden="true"` are not. A line holds the role,
the accessible name, the value and the state: `checked`, `selected`, `expanded` or
`collapsed`, `pressed`, `disabled`, `required`. A password field says `filled`, never its
value.

Refs stay valid until the next `outline()` of the same document, or until the page goes to
another document; a ref of an older one raises `JavaScriptError` at once. They are kept in a
JavaScript world of leanpage's own, so the page's scripts cannot see them. `limit=200` caps
the elements listed (`None` lists all; the last line says how many were left out), and
`viewport=True` lists only what is inside the window. A frame has an outline of its own:
`page.frame("#checkout").outline()`.

## Reading

| Method | Returns |
| --- | --- |
| `title()` | `document.title` |
| `outline(limit=200, viewport=False)` | The usable elements, with refs; see [An outline for agents](#an-outline-for-agents) |
| `url` | The address of the page now (an attribute) |
| `text(selector="body")` | The text of the first match, or `None` |
| `texts(selector)` | The text of every match |
| `count(selector)` | How many elements match |
| `attribute(selector, name)` | An attribute of the first match, or `None` |
| `value(selector)` | The current value of an input, textarea or select |
| `content()` | The current HTML |
| `visible_html()` | The HTML without what a visitor does not see, after the page's stylesheets have arrived; for text a language model reads. See [sessions.md](sessions.md#what-a-visitor-sees) |
| `evaluate(js)` | The value of a JavaScript expression; a promise is awaited |
| `call(function, *args)` | `function` called with JSON arguments, without building code from strings |
| `snapshot()` | A `Document` of the current DOM, with `css()` (needs `leanpage[parse]`) |
| `screenshot(path=None, full_page=False, selector=None, format="png", quality=None, scale=None)` | The picture's bytes: the viewport, the whole page or one element, as PNG, JPEG or WebP. See [capture.md](capture.md#screenshots) |
| `pdf(path=None, format=..., landscape=..., margin=...)` | The page printed as PDF; see [capture.md](capture.md#pdf) |

## Input

Clicks, typing and hovering are real input events. The mouse goes to the middle of the
element, after scrolling it into view, so the page's own handlers run and see `isTrusted`
events, as with a person at the keyboard. Capitals and symbols are typed with Shift down, as on
a US keyboard, and a mouse button that is down reports the pressure a mouse does. For a
person's paths and timing as well, see [Like a person](#like-a-person-humanize).

| Method | Does |
| --- | --- |
| `click(selector, button="left", count=1)` | Clicks once the element is visible. `count=2` double-clicks. On a page, `wait_navigation=True` also waits for the page the click leads to |
| `hover(selector)` | Moves the mouse over it |
| `type(selector, text, delay=0)` | Focuses the element and presses a key for every character, `delay` seconds apart. Characters a US keyboard lacks (Cyrillic, emoji) arrive as typed text without key events. `selector=None` types into whatever has the focus |
| `press(selector, key)` | Presses a key or a combination: `"Enter"`, `"Tab"`, `"Escape"`, `"ArrowDown"`, `"Backspace"`, `"a"`, `"Control+a"`, `"ControlOrMeta+a"` (Cmd on a Mac, Ctrl elsewhere), `"Shift+Tab"`. `selector=None` presses on whatever has the focus |
| `fill(selector, value)` | Sets an input or textarea at once, as autofill does, with `input` and `change` events |
| `select(selector, value)` | Chooses options of a `<select>`: by `value`, `label=` or `index=`; a list for a multiple select. Returns the chosen values |
| `check(selector)`, `uncheck(selector)` | Makes a checkbox or radio button checked or not, clicking it if needed. A hidden styled input is clicked through its label |
| `upload(selector, *paths)` | Chooses files for an `<input type=file>` |
| `focus(selector)` | Gives it the focus |
| `scroll(selector)` / `scroll(dy=600)` | Scrolls an element into view, or the document by some pixels |
| `key_down(key)`, `key_up(key)` | Presses one key and keeps it down until `key_up()`. See [Holding keys and buttons](#holding-keys-and-buttons) |
| `mouse_down(selector=None, button="left")`, `mouse_up(selector=None)` | Presses a mouse button on an element, or where the mouse is, and keeps it down until `mouse_up()` |
| `mouse_move(x, y)` | Moves the mouse to a point of the window, in CSS pixels from its top-left corner (pages only) |
| `wait_for(selector, visible=False, hidden=False)` | Waits until an element exists, is visible, or is gone |

Every method that looks for an element waits for it up to the page's timeout; `timeout=`
changes that for one call. A missing element raises `TimeoutError`; a wrong one, such as
`select()` on a text field, raises `JavaScriptError`.

The middle button in Chromium starts its scroll-by-mouse mode, which takes the following
mouse movements for itself; use it only when that is what you want.

## Windows, downloads and the history

```python
async with page.expect_popup() as opened:          # window.open(), a target=_blank link
    await page.click("a.open-in-new-tab")
other = await opened.value                          # a page like this one

async with page.expect_download("exports/") as download:
    await page.click("#export-csv")
saved = await download.value                        # .path, .url, .filename, .size

await page.go_back()                                # None when there is nothing before
await page.go_forward()
await page.reload(wait_until="load")
```

A window the page opens becomes a page of the session, with its cookies, proxy and
User-Agent; the first document it loads may go before that is in place. It is closed with
the page that opened it and takes no `max_pages` slot of its own. When a window opens as a
tab of the same window, the page that opened it goes behind it, and Chromium answers input to
a tab behind another only after seconds; leanpage brings a page to the front before it sends
it input or takes its picture, which costs one call when it is behind and nothing otherwise.

Downloads are refused at every other time. `expect_download(path)` lets one through for this
page: `path` is a file, a folder for the name the site gives, or `None` for a temporary
folder; the file is moved there once it is complete. To save a file by its address without a
page, use `session.download(url, path)` (see [sessions.md](sessions.md#saving-a-file)).

`go_back()`, `go_forward()` and `reload()` wait as `goto()` does and take its `wait_until`,
`timeout`, `idle_time` and `max_inflight`. The blocking `Page` has the same methods; its
`expect_popup()` gives a blocking page.

## Holding keys and buttons

`key_down()` and `mouse_down()` press and leave it at that; `key_up()` and `mouse_up()` let go,
whenever you call them:

```python
page.key_down("Shift")
page.click("#row-1")
page.click("#row-5")            # Shift+clicks: the modifier goes with what follows
page.key_up("Shift")

page.key_down("ArrowDown")
page.key_down("ArrowDown")      # a key that is down again repeats, as a held key does
page.key_up("ArrowDown")

page.mouse_down("#slider .handle")
page.mouse_move(640, 300)       # with the button down: a drag
page.mouse_up()                 # or mouse_up("#drop-zone"), dragging there first
```

Keys have the names `press()` takes, one at a time: `"Shift"`, `"Control"`, `"Alt"`, `"Meta"`,
`"a"`, `"Enter"`, `"ArrowDown"`. The mouse methods take `button="left"`, `"right"` or
`"middle"`. Without a selector they act where the mouse is, so the mouse must have been on the
page before. Dragging works for sliders and canvases, which follow the mouse, and for HTML drag
and drop (`draggable` elements), which gets its `dragstart`, `dragover` and `drop`.

## Like a person: `humanize`

```python
with Session(humanize=True) as session:
    with session.open("https://example.com/login") as page:
        page.type("#email", "me@example.com")     # clicked into, then typed with a rhythm
        page.click("button[type=submit]")         # the mouse travels there first
```

`humanize` is set for a session, for one page (`session.open(url, humanize=True)`, or
`page.humanize = True` at any time), for every page of `AsyncBrowser(humanize=True)`, or for one
call: `page.click("#go", humanize=False)`. With it:

- The mouse travels to an element along a slightly bent path, slow at both ends and quick in
  between, a move per frame, and on long ways it sometimes goes a little past and comes back.
  It stops on a spot around the middle of the element, a different one each time, and stays
  where it is when it is on the element already.
- A button stays down for 50 to 130 ms, after a short pause to aim. Keys stay down for 30 to
  200 ms, and the pauses between them vary around 0.12 s, longer after a word; `delay=` sets
  that average.
- `type()` and `press()` give a field the focus with a click, unless it has it already, and
  type at the end of what it holds; buttons and links get the focus as from the Tab key, so
  that nothing is clicked.
- `select()` reaches an option of a closed select with the arrow keys, past disabled ones, so
  the page gets the input and change events a keyboard makes (on Windows and Linux; on a Mac,
  where arrows open the list, the value is set directly). `check()` of a hidden, styled
  checkbox clicks its label with the mouse.
- Elements are scrolled to with the wheel, a few notches of 100 pixels at a time, until they
  are well inside the window; `scroll(dy=...)` turns the wheel too, over the frame it is
  called on. When the wheel cannot bring an element into view (it is in a box that scrolls on
  its own, off to a side, or in a frame), it is scrolled into view directly.
- A move that falls behind, on a busy page, keeps its pause instead of going out in a burst
  with the others. With the session's `seed=` the same paths and pauses come every run.

It takes time: a click about half a second, typing about five characters a second, scrolling
far down a long page a few seconds. Without it nothing changes and input is as quick as before.
`fill()` sets its value directly either way, as autofill does.

`humanize` changes how input looks to the page. Whether a site's bot protection lets a visit
through also depends on the address, the browser and much else.

## The page's own requests

A page's requests can be answered here, refused or changed before they leave, waited for,
and written down as HAR:

```python
page.route("*/api/items*", lambda route: route.fulfill(json={"items": []}))   # a mock
page.route("*analytics*", lambda route: route.abort())                       # refused
page.route("*/api/search*", lambda route: route.continue_(
    headers={**route.request.headers, "X-Debug": "1"}))                     # changed

with page.expect_response("*/api/items*") as items:       # armed before the click
    page.click("#more")
print(items.value["json"])

late = page.wait_for_response("*/api/stats*", timeout=10)  # the next one from now

page.har_start(content=True)                               # bodies too, kept in memory
page.goto("https://example.com")
page.har_save("example.har")
```

`route(pattern, handler)` stops the requests whose address matches before they are sent.
The handler gets a `route` with `route.request` (`url`, `method`, `headers`, `post_data`,
`resource_type`) and decides once: `fulfill(status=, headers=, body=, json=,
content_type=)` answers here and the network never sees the request; `abort(reason=)`
fails it ("failed", "aborted", "accessdenied", "blockedbyclient" and the other network
errors); `continue_(url=, method=, headers=, post_data=)` sends it on with what is given
changed (`headers` replace them all). A handler that decides nothing lets the request go
as it was. Handlers may be async. In the blocking API a handler runs on a thread of its
own and may use the page, as `dialogs` and `file_filter` functions do; calling a blocking
method from an async page's callback raises RuntimeError, as it would wait for itself. The
newest matching route decides, and `unroute(pattern)` removes routes.
A pattern takes `*` and `?`, or is a compiled regular expression or a function of the
address (those two make every request stop, to be tested here).

Requests no route matches are not stopped at all: a page without routes costs nothing
more than before, and `unroute()` of the last route turns interception off again. Routes
cover the page and the frames in its process; frames from other sites that run in
processes of their own are not routed.

`expect_response()` and `wait_for_response()` give the record `capture` gives: `url`,
`method`, `status`, `type`, `headers`, `request_body`, and the body as `json`, `text` or
`base64`. They listen to the network only while they wait. A request that fails gives a
record with `error`. Use `expect_response` around the action that sets the request off:
`wait_for_response` only sees responses that begin after it was called.

`har_start()` records every request of the page from then on and `har_save(path)` writes
HAR 1.2, the format browser developer tools and proxies read. Without `content=True` the
bodies are left out and only sizes, headers and timings are kept, which costs little memory.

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
