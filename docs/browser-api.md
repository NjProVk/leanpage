# The interactive browser API

Sessions load a page and hand it back. This API is for everything else: a tab you keep open,
click and fill; a plain HTTP request without any browser; a generated privacy profile.

```bash
pip install "leanpage[full]"   # adds curl_cffi and selectolax
```

```python
from leanpage import Browser, AsyncBrowser, BrowserPool, AsyncBrowserPool
```

`Browser` blocks; `AsyncBrowser` is the same interface with `await`. Both start Chromium only
when a page is first needed, and use the same launch, cleanup and watchdog machinery as sessions.

> This part of the library is covered here by smoke tests
> ([tests/test_browser_api.py](../tests/test_browser_api.py)): HTTP mode, scripting a page,
> filling a form, screenshots, pools. Its options go well beyond what those tests exercise.

## Sessions or this?

| You want | Use |
| --- | --- |
| The rendered HTML of a URL, many times, through many proxies | `Session` / `AsyncSession` |
| To click, type, navigate and read in one tab | `Browser.open()` |
| A fast request without JavaScript | `Browser.get()` |
| A generated locale, timezone and screen profile | `Browser(privacy=True)` |

## Plain HTTP

```python
from leanpage import Browser

with Browser(proxy=None) as browser:
    document = browser.get("https://example.com")
    document.raise_for_status()
    print(document.status_code, document.elapsed)
    print([node.text() for node in document.css("p")])
    print(browser.browser_started)        # False: Chromium was never started
```

`get`, `post` and `request(method, url, ...)` use `curl_cffi` and return a `Document` with
`url`, `status_code`, `headers` (lower-case names), `content`, `text`, `elapsed`, `mode`,
`json()`, `css()`, `css_first()` and `raise_for_status()`. They accept the usual `params`,
`headers`, `data`, `json`, `timeout`, `allow_redirects` and `verify`.

No JavaScript runs in this mode. 403 and 429 are ordinary responses; nothing is retried and
nothing switches to the browser by itself. The whole body is held in memory; for large files
`browser.download(url, path)` writes to disk as it arrives and returns a `Download` with
`path`, `status_code`, `headers`, `bytes_written` and `elapsed`.

`AsyncBrowser.fetch_many(urls, concurrency=20, return_exceptions=True)` runs many requests
with a bounded number in flight and returns results in the order of the URLs.

## Pages

```python
with Browser(headless=True) as browser:
    with browser.open("https://example.com") as page:
        page.wait_for("h1", timeout=10, visible=True)
        title = page.evaluate("document.title")
        total = page.call("(a, b) => a + b", 2, 3)        # arguments are passed as JSON
        page.fill("input[name=q]", "query")
        page.click("button[type=submit]", wait_navigation=True)
        page.screenshot("page.png", full_page=True)
        document = page.snapshot()                         # a Document of the current DOM

    document = browser.render("https://example.com", wait_for=".result")   # open, read, close
```

- `open()` returns a page that stays open; use it as a context manager or call `page.close()`.
- `page.goto(url)` navigates the same tab again, which is the fastest way to visit many pages.
- `goto` and `open` wait for `DOMContentLoaded` by default. `wait_until` also accepts `"load"`,
  `"commit"` and `"networkidle"` (with `idle_time=0.5`, `max_inflight=0`).
- `evaluate(expression)` awaits promises. `call(function, *args)` avoids building code from strings.
- `click` sends real mouse input. It does not wait for a navigation unless asked with
  `wait_navigation=True`, or wrapped in `with page.expect_navigation(): ...`.
- `fill` sets inputs and textareas and dispatches `input` and `change`.
- `add_init_script(source, url_pattern=None)` runs code before the page's own scripts on later
  navigations, on a page or on the whole browser.
- Typing, keys, selects, checkboxes, file uploads, hovering, dialogs and frames (also from
  other sites, in processes of their own): see [pages.md](pages.md). Pages from
  `session.open()` have the same methods.
- `Browser(humanize=True)` gives every page a person's mouse paths, clicks and typing, and
  keys and buttons can be held with `key_down()` and `mouse_down()`: see
  [pages.md](pages.md#like-a-person-humanize).

Images, media and fonts are blocked by default. For faithful screenshots pass
`block_resources=()`.

## Local files and dialogs

Two options for embedding a browser in a tool that others drive, such as an MCP server:

```python
def allowed(url: str) -> bool:                 # may also be async
    return url.startswith("file:///srv/public/")

async with AsyncBrowser(file_filter=allowed, dialogs=None) as browser:
    page = await browser.open("file:///srv/public/report.html", allow_file=True)
```

`file_filter` is asked about every `file://` request of every page and popup the browser opens
or attaches: documents, frames, images, scripts. `True` lets it through; `False` refuses it as
`AccessDenied`, so a navigation raises `NavigationError` (`net::ERR_ACCESS_DENIED`). A filter
that raises an exception refuses as well. The requests are paused through the same
`Fetch.enable` that answers an authenticated proxy's login, so both work together.

`dialogs` is what `page.dialogs` is for each page: `"accept"` (default), `"dismiss"`, a
function, or `None` to leave `alert()`, `confirm()` and `prompt()` to your code; see
[pages.md](pages.md#dialogs).

## Proxies

`Browser(proxy=...)` takes the same formats as a session and applies the proxy to both HTTP mode
and rendering. A SOCKS proxy with a password, or SOCKS4a, goes to Chromium through a small
relay on 127.0.0.1 that logs in for it (see [proxies.md](proxies.md)); HTTP mode logs in
itself. `Browser(dns="1.1.1.1")` looks names up through DNS servers of your own, in both. A
failed proxy never falls back to a direct connection.

## Pools: many identities, few browsers

```python
import asyncio
from leanpage import AsyncBrowserPool

async def main(url, proxies):
    async with AsyncBrowserPool(processes=2, max_pages=8, max_sessions=100) as pool:
        sessions = [pool.session(seed=i, proxy=proxy) for i, proxy in enumerate(proxies)]

        async def job(session):
            async with await session.open(url) as page:
                return await page.call("() => document.title")

        return await asyncio.gather(*(job(session) for session in sessions))
```

`processes` Chromium instances host up to `max_sessions` isolated contexts; `max_pages` bounds
open tabs. A pool session has the `AsyncBrowser` interface. `BrowserPool` is the blocking twin.
If all you need from each identity is rendered HTML, sessions do the same with less code.

## Privacy profiles

```python
from leanpage import Browser, Fingerprint

with Browser(privacy=True, seed=42) as browser:      # a generated, reproducible profile
    ...

profile = Fingerprint(locale="en-GB", timezone="Europe/London",
                      width=1920, height=1080, hardware_concurrency=8, device_memory=8)
with Browser(fingerprint=profile) as browser:
    ...
```

With a profile, a browser reports a consistent locale, `Accept-Language`, timezone, viewport,
screen size, core count and User-Agent without the `HeadlessChrome` marker, across tabs,
frames and workers. `privacy="extended"` also covers Canvas, Audio and WebGL readback.
`leanpage fingerprint --seed demo` prints what a seed generates.

Be clear about what this is. Some settings are native overrides, others are scripts that run
before the page's. The functions those scripts replace answer `toString()` and `name` like
the originals, which defeats the usual checks; a determined script can still tell. The platform and browser version stay those of
the installed Chromium. IP reputation, TLS and behaviour are outside its reach. It makes a
browser consistent; it does not make it invisible.

## Cloudflare Turnstile checkbox

```python
with Browser(privacy=True, auto_turnstile=True, turnstile_timeout=25,
             timeout=35, block_resources=()) as browser:
    with browser.open(url) as page:
        print(page.challenge_status)
```

With `auto_turnstile=True` a page that shows a Turnstile widget is given time to pass on its
own; if a checkbox remains, it is clicked with mouse input, each checkbox at most once.
`page.challenge_status` reports `state` (`disabled`, `idle`, `waiting`, `clicked`, `cleared`,
`timeout`), `clicks` and `reloads`.
When the challenge is still there after `turnstile_timeout`, the page is returned open with
state `timeout` rather than raising. Whether the server accepts the result is for you to check.

Use this on sites you are allowed to automate. It does not solve image or audio CAPTCHAs.

## Cookies and state

```python
browser.sync_cookies("to_http")        # after rendering: continue with plain HTTP
browser.sync_cookies("to_browser")
browser.save_storage_state("state.json")     # cookies + localStorage/sessionStorage of open pages
browser.load_storage_state("state.json")
```

The two transports keep separate cookies until you copy them. A state file contains session
secrets; store it accordingly. `load_storage_state` also takes a file a `Session(state=...)`
wrote, and a Session loads the cookies of one saved here.

## Profile directory

```python
with Browser(temp_dir="/var/tmp/leanpage", cleanup=True) as browser:
    browser.render("https://example.com")
    print(browser.profile_path)
```

`cleanup=True` is the default and removes the profile when the browser closes. `cleanup=False`
keeps it for inspection; such a profile is never swept. Everything in
[cleanup.md](cleanup.md) applies here too.
