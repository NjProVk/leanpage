# Sessions

A session is one browser identity: its own cookies, cache and proxy. A request takes a tab,
waits for the page, returns what it got, and leaves the tab emptied for the session's next
request.

```python
from leanpage import Session, AsyncSession
```

`Session` blocks. `AsyncSession` is the same interface with `await`. Everything on this page
applies to both; examples use whichever is shorter.

## The model in one minute

- **One hidden Chromium** serves every session of the process. It starts with the first request
  and stops, with its temporary profile, when the last session closes.
- **A session is cheap**, about 2 MB while idle. Forty sessions are forty browser contexts in the
  same Chromium, not forty browsers.
- **A tab serves one request at a time.** Afterwards it is emptied and waits `tab_ttl` seconds,
  3 by default, for the same session's next request, which then needs no new renderer process.
  A renderer exists only while a page loads or a tab waits.
- **At most `max_pages` tabs exist at once** across all sessions. More requests wait their turn.
- **Four modes** decide how much of a browser a request uses: `fast` (default), `full`, `raw`
  and `status`. See [speed.md](speed.md).

To keep Chromium running between batches of work, keep any session open. A session that never
makes a request costs nothing:

```python
keeper = Session()          # for the lifetime of the service
keeper.warm()               # optional: start Chromium now, not with the first request
...
keeper.close()
```

`Session` and `AsyncSession` in the same process use two separate Chromiums. Pick one style.

## Session options

```python
Session(
    proxy=None,
    headers=None,
    timeout=30.0,
    verify=True,
    mode="fast",
    wait_until=None,
    block_resources=None,
    block_urls=None,
    fresh=True,
    cookies=None,
    allow_redirects=True,
    retry=0,
    rate_limit=None,
    viewport=None,
    base_url=None,
    privacy=False,
    fingerprint=None,
    seed=None,
    timezone=None,
    locale=None,
)
```

| Option | Meaning |
| --- | --- |
| `proxy` | One proxy, a list of proxies, or a `ProxyPool`. See [proxies.md](proxies.md). `None` is a direct connection; system proxy settings are ignored. `proxies={"https": ...}` is accepted for code written for `requests` or `curl_cffi`. |
| `headers` | Sent with the page request and its redirects. Not sent with scripts, images or XHR the page loads. |
| `timeout` | Seconds for one attempt. Time spent waiting for a free tab is not counted. |
| `verify` | `False` accepts invalid TLS certificates. |
| `mode` | `"fast"` (default), `"full"`, `"raw"` or `"status"`: how much of a browser each request uses. See [speed.md](speed.md). |
| `wait_until` | When the page counts as loaded. Default: `"domcontentloaded"` in fast mode, `"load"` in full mode. See [Waiting](#waiting). |
| `block_resources` | Resource types that are never downloaded: any of `Image`, `Media`, `Font`, `Stylesheet`, `Script`, `Other`. Default in fast mode: images, media, fonts and stylesheets; in full mode: images, media and fonts. `()` loads everything. |
| `block_urls` | URL patterns with `*` and `?` wildcards that are never requested, such as `"*://ads.example.com/*"`. Default: none; in fast mode `leanpage.TRACKERS`. |
| `fresh` | `True`: an address the session has loaded before is asked for again instead of being answered from the browser's cache. See [speed.md](speed.md#fresh-pages-cached-resources). |
| `cookies` | Cookies the session starts with. `{"name": "value"}` is set for every site the session visits, before its first request there. A list of cookie records with a `domain` (or `url`), such as another session's `get_cookies()`, is set as it is. |
| `allow_redirects` | `False`: redirects are returned as they are instead of being followed. Default `True`. Also accepted as `follow_redirects`. |
| `retry` | A number of extra attempts or a `Retry`. Default: none. Also accepted as `retries`. See [reliability.md](reliability.md). |
| `rate_limit` | Page loads per second and host, or a shared `RateLimit`. See [reliability.md](reliability.md). |
| `viewport` | `(width, height)` of the page in CSS pixels. Default: what a 1366 by 768 window on a 1920 by 1080 screen leaves for the page, a little less than the window. |
| `base_url` | Prefix for addresses without a scheme. With `base_url="https://api.example.com/v1"`, `get("items")` and `get("/items")` load `https://api.example.com/v1/items`. |
| `privacy` | `True`: pages report one consistent generated profile instead of the server's own traits: a graphics card for WebGL instead of the software renderer servers have, a memory size, a CPU count, a timezone and a language, with `Accept-Language` to match. `"extended"` adds Canvas, Audio and WebGL readback noise. See [Privacy](#privacy). |
| `fingerprint` | Your own `leanpage.Fingerprint` instead of a generated profile. |
| `seed` | Makes the generated profile reproducible. |
| `timezone` | The timezone pages report, such as `"Europe/Berlin"`. `"auto"`: the timezone of the address the proxy sends from. See [Privacy](#privacy). |
| `locale` | The language pages report and ask for, such as `"de-DE"`. |
| `impersonate` | Accepted and ignored, so that `curl_cffi` code runs unchanged. This is a real Chromium. |

## Requests

```python
response = session.get(url, params=None, headers=None, wait_for=None, ...)
response = session.post(url, data=None, json=None, ...)
response = session.request("GET", url, ...)
```

| Option | Meaning |
| --- | --- |
| `params` | Query parameters, appended to the URL. |
| `headers` | Added to the session's headers for this request. |
| `data` | `post` only. A mapping is sent as a form; `str` and `bytes` are sent as they are. |
| `json` | `post` only. Sent as JSON with the matching `Content-Type`. |
| `wait_for` | A CSS selector that must appear after `wait_until` was reached. |
| `cookies` | `{"name": "value"}` set for this address before it is loaded. They stay in the session afterwards, as a browser keeps them. |
| `allow_redirects` | `False`: a redirect is returned as it is (status 3xx, `location` header) and its target is never requested. Also accepted as `follow_redirects`. |
| `mode`, `timeout`, `wait_until`, `verify`, `block_resources`, `block_urls`, `fresh`, `viewport`, `retry` (or `retries`) | Override the session's setting for this request. |
| `evaluate`, `screenshot`, `pdf` | See [capture.md](capture.md). |

A `post` is a real browser navigation with that method and body. The URL must be `http` or `https`.
`wait_for`, `evaluate`, `screenshot`, `pdf` and `viewport` need a rendered page; in raw and
status mode they raise `ValueError` before anything is sent.

Three header names are special. `User-Agent` changes what the page sees in `navigator.userAgent`
too. `Accept-Language` is applied to the whole page, not only to its first request, when the
browser runs headless. `Referer` is passed to the navigation.
Prefer not to set `User-Agent`: the browser sends its own real one, with `HeadlessChrome`
replaced by `Chrome`, and matching Client Hints.

## Waiting

`wait_until` decides when the tab is read:

| Value | The page is read when |
| --- | --- |
| `"commit"` | the document has started to arrive |
| `"domcontentloaded"` | the HTML is parsed and synchronous scripts ran (default in fast mode) |
| `"load"` | the `load` event fired (default in full mode, and for screenshots and PDFs) |
| `"networkidle"` | no network request for half a second |

For content a script inserts later, name it: `wait_for=".price"`. That is faster and more
reliable than `networkidle`, which waits a fixed half second and never ends on pages that poll.

Raw mode waits for nothing but the response body, status mode for nothing but the headers.

## Timeouts

`timeout` covers one attempt, from taking a tab to the page being ready.

- **No document within the timeout**: `RequestTimeout` is raised. It is also a `TimeoutError`.
- **The document arrived, the page did not finish**: no error. You get what is rendered so far,
  with `response.complete == False`. A slow tracker should not cost you a page that was
  readable after one second.

```python
response = session.get(url, wait_for=".price", timeout=20)
if not response.complete:
    ...   # the selector never appeared; response.status_code and .text say what did
```

## Response

| Attribute | |
| --- | --- |
| `status_code` | HTTP status of the final document. If the page reloads itself, of the last one. Also `status`. |
| `reason` | Its reason phrase: the one the server sent, or the standard one (`"OK"`, `"Not Found"`) where the protocol carries none, as HTTP/2 does. Also `reason_phrase`. |
| `headers` | Response headers of that document, names in lower case. Repeated headers are joined with `, `. |
| `text` | Fast and full mode: the document after its scripts ran, starting with its doctype; JSON and plain text are returned as they were sent, without the `<pre>` wrapper the browser adds. Raw mode: the body the server sent, decoded. Status mode: empty. |
| `content` | Raw mode: the exact bytes the server sent. Status mode: empty. Otherwise `text` as UTF-8 bytes. |
| `url` | The final address, after redirects. |
| `mode` | `"fast"`, `"full"`, `"raw"` or `"status"`: how this response was obtained. |
| `ok` | `True` for a status from 200 to 399. |
| `complete` | `False` if the page was still loading at the timeout. |
| `elapsed` | Seconds this attempt took. |
| `attempts` | How many attempts were made. |
| `proxy` | `user@host:port` of the proxy that served it, or `None`. Never the password. |
| `result`, `screenshot`, `pdf` | See [capture.md](capture.md). |
| `history` | The redirects that led here, oldest first. Each is a `Response` with `status_code`, `url` and `headers` (`location` among them) and no body. Empty when nothing was redirected. |
| `encoding` | The encoding of `content`: UTF-8 for rendered pages; the server's, for raw ones. |
| `content_type` | The media type without parameters, in lower case: `"text/html"`. |
| `title` | The page's `<title>`, as a browser tab shows it, or `None`: for JSON, in status mode, and for pages without one. |
| `is_success`, `is_redirect`, `is_error` | Status 2xx; a 3xx with a `location`; 4xx or 5xx. |
| `json(**options)` | `text` parsed as JSON; options go to `json.loads`. |
| `raise_for_status()` | Raises `HTTPError` for a status of 400 or more; returns the response otherwise. |
| `css(selector)`, `css_first(selector)` | Elements of the returned HTML. Needs `leanpage[parse]`. |

A rendered response without a document, such as a 204 or a file download, has an empty `text`.
Downloads are never saved; raw mode returns their bytes.

## Pages you work with

`session.open(url)` returns a live page in the session's browser, to click, type, fill,
choose, upload and read, also inside frames. See [pages.md](pages.md).

## Privacy

Every session's pages already avoid the obvious marks of a headless server browser: no
`HeadlessChrome` in the User-Agent or its brands, `navigator.webdriver` false, a 1920 by 1080
screen behind a 1366 by 768 window, and a camera, microphone and speakers that a page can
count but not use, as on a desktop before it allows them.

What stays the server's own, unless you say otherwise:

| Trait | Without options | With options |
| --- | --- | --- |
| WebGL graphics card | the software renderer (`SwiftShader`), a strong sign of a server | `privacy=True`: a common Intel card |
| Timezone | the server's, often UTC | `timezone="Europe/Berlin"`, or `"auto"` |
| Language | `en-US` | `locale="de-DE"` |
| CPU count, memory | the server's | `privacy=True`: from the profile |

```python
Session(privacy=True)                                  # a generated profile
Session(privacy=True, seed=42)                         # the same profile every time
Session(timezone="auto", locale="de-DE", proxy=pool)   # each proxy's own timezone
Session(fingerprint=Fingerprint(locale="fr-FR", timezone="Europe/Paris"))
```

`timezone="auto"` asks, once per proxy and through that proxy, a service that tells an
address its timezone: ipinfo.io, then get.geojs.io, then ip-api.com, until one answers.
`LEANPAGE_GEO_URL` puts a service of your own first; it must answer JSON with a `timezone`
field. If none answers, pages keep the browser's timezone and a warning is logged.

Timezone, language, CPU count and screen are native Chromium settings. The graphics card
and the memory size come from a script that runs before the page's own; the functions it
replaces answer `toString()` and `name` like the ones they replace, which defeats the usual
checks but not a determined one. A worker script sees the server's own values. None of this
changes the IP address, the TLS handshake or how the pages are used.

## Cookies

Cookies persist across the requests of one session, rendered and raw alike, and are invisible
to every other session.

```python
session.get("https://example.com/login-page")
cookies = session.get_cookies()     # [{"name": ..., "value": ..., "domain": ..., ...}, ...]
```

`get_cookies()` returns them as Chromium reports them, which is enough to continue with a
plain HTTP client. With a proxy pool every proxy has its own cookie jar; see [proxies.md](proxies.md).

## Coming from another HTTP client

Code written for requests, httpx, aiohttp or curl_cffi mostly runs as it is. The same thing can
be asked under either name; giving both with different values is a `TypeError`.

| You wrote | It works as |
| --- | --- |
| `response.status` (aiohttp) | `response.status_code` |
| `response.reason_phrase` (httpx) | `response.reason` |
| `response.history`, `.is_redirect`, `.ok`, `.raise_for_status()` (requests) | the same |
| `allow_redirects=False` (requests, curl_cffi) | the same, per session or request |
| `follow_redirects=False` (httpx) | `allow_redirects=False` |
| `retries=3` | `retry=3` |
| `cookies={...}`, `base_url=...` (httpx, curl_cffi) | the same |
| `proxies={"https": ...}` (requests) | `proxy=...` |
| `timeout=(5, 30)` (requests) | one budget of 35 seconds |
| `impersonate="chrome"` (curl_cffi) | accepted and ignored: this is a real Chrome |

Not provided: streaming bodies, `auth=`, `elapsed` as a `timedelta` (it is a number of seconds),
and aiohttp's `await response.text()`: `text` is a plain attribute.

## Errors

All exceptions derive from `LeanpageError`.

| Exception | Raised when |
| --- | --- |
| `RequestTimeout` | No document arrived in time. Also a `TimeoutError`. |
| `NavigationError` | The page could not be loaded: DNS, TLS, connection. The message carries Chromium's `net::ERR_...` code. |
| `ProxyError` | The proxy refused the connection or the credentials. A `NavigationError`. |
| `HTTPError` | `raise_for_status()` on a 4xx or 5xx. A `NavigationError`; `.response` holds the response. |
| `JavaScriptError` | The `evaluate` script threw or did not compile. |
| `BrowserClosedError` | The session is closed, or Chromium died and the request could not be repeated. |
| `BrowserNotFoundError` | No Chrome, Chromium or Edge is installed. |

HTTP 4xx and 5xx are ordinary responses, not exceptions. `ValueError` and `TypeError` are
raised for invalid arguments, before anything is sent.

## One-shot calls

```python
import leanpage

html = leanpage.get("https://example.com", wait_for="h1").text
data = leanpage.get("https://example.com/api/items", mode="raw").json()
```

`leanpage.get` and `leanpage.post` take session and request options alike. Each call starts
Chromium, loads the page and stops Chromium, which costs a few tenths of a second. For more
than a few pages, keep a `Session` open.

## Threads and event loops

A `Session` may be shared by threads or each thread may have its own; both are safe. All
blocking sessions are served by one background thread named `leanpage-sessions`, which exists
only while a `Session` is open. Pressing Ctrl+C during a blocking request cancels the page load
and leaves the session usable.

An `AsyncSession` belongs to the event loop that first used it. Cancelling a request, for example
with `asyncio.timeout`, closes its tab.

## Process settings

```python
import leanpage

leanpage.configure(max_pages=4, temp_dir="/var/tmp/leanpage")
```

| Setting | Environment | Meaning |
| --- | --- | --- |
| `max_pages` | `LEANPAGE_MAX_PAGES` | Tabs at once, loading or waiting. Default: the CPU count, between 2 and 8. |
| `tab_ttl` | `LEANPAGE_TAB_TTL` | Seconds an emptied tab waits for its session's next request. Default 3. `0` gives every request a new tab. |
| `executable` | `LEANPAGE_EXECUTABLE` | Path to the browser. Default: found automatically. |
| `temp_dir` | `LEANPAGE_TEMP_DIR` | Parent directory of the temporary profile. Default: the system one. |
| `sandbox` | `LEANPAGE_SANDBOX=0` | `False` starts Chromium with `--no-sandbox`. Default: on, except as root on Linux where Chromium cannot start with it. |
| `headless` | | `False` shows a window. Needs a display. |
| `args` | | Extra Chromium command-line switches. |

Settings apply to the next Chromium start. Call `configure` before the first request.

`leanpage.stats()` returns what the engine is doing right now:

```python
[{"running": True, "pid": 4242, "sessions": 40, "open_tabs": 8, "idle_tabs": 0, "queued": 12,
  "max_pages": 8, "pages_loaded": 1873, "chromium_starts": 1, "profile": "/tmp/leanpage-x1"}]
```

`open_tabs` are loading now, `idle_tabs` are emptied and waiting for their session's next
request. A `chromium_starts` above 1 means Chromium died and was replaced. The list is empty
while no session has made a request.

## Logging

leanpage logs to the `leanpage` logger. Retries are logged at `INFO`, a replaced Chromium and
an unusual startup at `WARNING`. Proxy passwords are never logged.

```python
import logging
logging.getLogger("leanpage").setLevel(logging.INFO)
```
