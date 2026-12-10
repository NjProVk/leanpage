<p align="center"><a href="https://njprovk.github.io/leanpage/"><img src="https://raw.githubusercontent.com/NjProVk/leanpage/main/docs/assets/banner.png" alt="leanpage: a real Chrome, as simple as an HTTP client" width="100%"></a></p>

[![Documentation](https://img.shields.io/badge/docs-njprovk.github.io%2Fleanpage-blue)](https://njprovk.github.io/leanpage/)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://pypi.org/project/leanpage/)
[![License](https://img.shields.io/badge/license-MIT-green)](https://github.com/NjProVk/leanpage/blob/main/LICENSE)

Load web pages through a real Chrome the way you would call an HTTP client, on a server,
through as many proxies as you have, without leftover processes or temporary folders.

**Documentation: [njprovk.github.io/leanpage](https://njprovk.github.io/leanpage/)**

The same page rendered by each tool with the same Chrome 158, 40 loads, 8 at a time, on a
GitHub runner:

| | Pages per second | One page | Memory |
| --- | --- | --- | --- |
| leanpage | 22.3 | 68 ms | 484 MB |
| Playwright | 12.4 | 182 ms | 639 MB |
| Scrapling, StealthySession | 13.1 | 350 ms | 907 MB |
| Selenium | 9.7 | 101 ms | 1288 MB |
| Crawlee, PlaywrightCrawler | 3.0 | 478 ms | 683 MB |

A page that needs no rendering can skip the tab: `mode="http"` sends the request this Chrome
would send, with its TLS handshake and its headers byte for byte, at 1779 pages per second
in the same test. How it was measured, start-up times included:
[docs/comparison.md](https://njprovk.github.io/leanpage/comparison/).

```bash
pip install leanpage
leanpage install        # only if the machine has no current Chrome
```

```python
from leanpage import Session

with Session(proxy="http://user:password@host:8080") as session:
    response = session.get("https://example.com")
    print(response.status_code, response.title)
    print(response.text)          # the HTML after the page's scripts ran
```

One Chrome serves the whole process. Each session is an isolated identity inside it, with its
own cookies, cache and proxy, at about 2 MB per session. A request returns a response, as in
requests or httpx; when a page has to be worked, `session.open()` gives you a live page to click
and type into. The modes trade completeness for speed, down to a bare status code in 4 ms, and
`mode="http"` sends Chrome's own request, its TLS and headers included, without a tab, in about
a millisecond. `mode="auto"` picks the cheapest one that shows the page as a browser would.

- [Why it exists](#why-it-exists)
- [Install](#install)
- [Usage](#usage): requests, modes, Chrome's request without Chrome, many pages at once,
  crawling, traffic and blocks, reading data, a page's own API, waiting and scripts, live
  pages, privacy, names from other clients, command line
- [Measurements](#measurements): speed per mode, throughput, live pages, memory, and a
  comparison with Playwright, Selenium and Crawlee
- [Nothing left behind](#nothing-left-behind)
- [On a server](#on-a-server): install, HTTP API, several browsers, recycling, debugging
- [Limits](#limits)
- [Documentation](#documentation)

## Why it exists

Driving a headless browser from a long-running service tends to end in the same problems.

| The problem | What leanpage does |
| --- | --- |
| Browser processes pile up after crashes, timeouts and restarts | Every tab is closed, also on cancellation. Chrome and its helpers stop when the last session closes, at interpreter exit, and by a watchdog when Python is killed |
| `/tmp` fills with abandoned browser profiles | The profile goes with the browser. Profiles of a killed process are recognised and swept |
| One browser per proxy uses up the server's memory | One Chrome, one isolated context per session, at most `max_pages` tabs at a time |
| Proxies need a login, and each task its own | Any number of authenticated proxies side by side, HTTP, HTTPS, SOCKS4, SOCKS4a and SOCKS5, without extensions; DNS servers of your own with `dns=` |
| Proxies die, sites answer 429 | `ProxyPool` rotates, rests failing proxies and retries through another one; `Retry` and `RateLimit` do the rest |
| A browser is too slow for bulk work | Pages are read as soon as their content exists. Raw and status mode skip rendering; auto mode renders only the pages that need it; http mode sends the browser's own request without a tab. Tabs are reused |
| Proxy traffic is paid by the gigabyte | Fast mode leaves out images, fonts and trackers, `stop_when` stops a page once its data is there, a static cache shares files that never change; `response.transferred`, `session.stats()` and a `max_bytes` budget count it |
| Crawling a site means writing a crawler | `session.crawl()` and `leanpage crawl`: each address once, within limits, robots.txt on request |
| Sites answer with a challenge instead of the page | `detect_blocks=True` (experimental) names the protection, retries through another proxy and rests that proxy for that site only |
| The data is in the page's own API calls, not its HTML | `capture=` keeps those JSON answers; `leanpage api URL` lists them, and raw mode then reads them directly |
| Parsing code is the same every time | `extract=` picks fields with a small spec; `links()`, `meta`, `json_ld()`, `tables()` and `markdown()` cover the rest |
| A service runs for weeks and Chrome grows | Chrome is replaced after N pages or above a memory limit, without losing cookies; several Chromes share a big machine |
| The server's browser is easy to spot | No `HeadlessChrome`, no `webdriver` flag, a desktop-sized screen. `privacy=True` adds a graphics card, timezone and language that fit together |
| The browser on the server is years old | `leanpage install` downloads the current Chrome; an outdated one is named in a warning |
| "It works on my laptop" | `leanpage doctor` says what is missing on the server, in words |

## Install

The two commands at the top are all most machines need. What each package brings:

| Package | Adds | Dependencies |
| --- | --- | --- |
| `leanpage` | sessions, live pages, parsing helpers, the HTTP API, the command line | `websockets` (and `exceptiongroup` on Python 3.10) |
| `leanpage[parse]` | `response.css()` selectors; `extract=` in raw mode | `selectolax` |
| `leanpage[http]` | `mode="http"`: Chrome's request without a tab | `curl_cffi` 0.17 or newer |
| `leanpage[full]` | all of the above, and the interactive `Browser` API with its plain-HTTP mode | `curl_cffi`, `selectolax` |
| `leanpage[pdf]` | `response.markdown()` of a PDF: its text, page by page | `pypdfium2` |

leanpage needs Python 3.10 or newer and a Chrome, Chromium or Edge. It finds one installed on
the system, or uses the one `leanpage install` downloaded: Google's Chrome for Testing for
Linux x64, Windows or macOS, kept in the user's cache folder. On a fresh Linux server
`leanpage install --with-deps` also takes care of the system libraries Chrome needs; see
[On a server](#on-a-server). `leanpage doctor` starts the browser once and says whether this
machine is ready.

## Usage

### A request

```python
from leanpage import Session

with Session(timeout=30) as session:
    response = session.get("https://example.com/catalog", params={"page": 2})

response.status_code      # 200, also response.status
response.reason           # "OK"
response.url              # the final address, after redirects
response.history          # the redirects that led there
response.headers          # names in lower case
response.title            # "Catalog - Example"
response.text             # rendered HTML
response.elapsed          # seconds, as a float
response.raise_for_status()
```

`session.post(url, data=..., json=...)` sends a form or JSON the way a browser submits one.
`AsyncSession` is the same with `await`; `leanpage.get(url)` is a one-shot for scripts that
starts Chrome, loads the page and stops it again. Without `with`, call `session.start()` when
you like and `session.close()` at the end.

```python
import asyncio
from leanpage import AsyncSession

async def main():
    async with AsyncSession() as session:
        response = await session.get("https://example.com")
        print(response.status_code, response.title)

asyncio.run(main())
```

### Six modes

| Mode | What runs | `text` is | Use it for |
| --- | --- | --- | --- |
| `"fast"`, the default | HTML, scripts; no stylesheets, images, fonts, trackers | the page after its scripts ran, read at `DOMContentLoaded` | most pages |
| `"full"` | everything, as in a visible browser | the page at `load` | pages that need their styles or late scripts, screenshots |
| `"raw"` | only the request, through Chrome's network stack | the bytes the server sent, decoded | APIs, JSON, sitemaps, as the same identity |
| `"status"` | the request until the headers arrive | empty | checking addresses; the body is never downloaded |
| `"auto"` | http first (raw without curl_cffi); fast when a script must build the page | whichever was enough | lists of pages from mixed sites |
| `"http"` | the request raw mode makes, sent by curl_cffi without a tab | the bytes the server sent, decoded | APIs and pages that need no script, at HTTP-client speed |

```python
session.get(url)                              # fast
session.get(url, mode="full")
session.get(api_url, mode="raw").json()
session.get(url, mode="status").status_code
session.get(url, mode="auto").mode            # "raw" or "fast": what was needed
session.get(api_url, mode="http").json()      # pip install "leanpage[http]"
```

Auto mode reads a page first without a tab, in http mode where curl_cffi is installed, and
renders it, from the document already read, when its HTML is an app shell (an empty `#root`,
almost no text next to a script), asks for JavaScript, or is a browser check; it remembers
that per site section. A page read without rendering costs 1 to 6 ms instead of 60.

The mode can be set per session (`Session(mode="raw")`) or per request. What each mode skips,
and how to undo each shortcut, is in [docs/speed.md](https://njprovk.github.io/leanpage/speed/).

### Chrome's request without Chrome

Http mode sends what the session's Chrome would send, with curl_cffi: the same TLS and HTTP/2
handshakes, the headers this Chrome sends in the order it sends them, learnt from it on a
local server, and the session's cookies, both ways. Checked byte for byte against Chrome for
pages typed in, links, forms, a script's `fetch()` and its CORS preflight.

```python
with Session(proxy=proxy) as session:
    session.get("https://shop.example/catalog")                 # rendered: scripts set cookies
    for page in range(1, 50):
        items = session.get(
            f"https://shop.example/api/items?page={page}",
            mode="http",
            fetch_from="https://shop.example/catalog",          # as the catalog's script asks
        ).json()
```

It takes no tab, so it never queues behind rendered pages. How it works and what it does not
do: [docs/http-mode.md](https://njprovk.github.io/leanpage/http-mode/).

### Many pages at once, through many proxies

```python
from leanpage import AsyncSession, ProxyPool

pool = ProxyPool.from_file("proxies.txt")    # one per line: user:pass@host:port, host:port:user:pass, ...

async def main(urls):
    async with AsyncSession(proxy=pool, retry=2, rate_limit=2, mode="auto") as session:
        async for url, response in session.stream(urls, concurrency=16):
            if isinstance(response, Exception):
                print(url, "failed:", response)
            else:
                print(url, response.status_code, response.proxy)   # "user@host:port", never the password
```

`stream()` yields results as loads finish and takes addresses from any iterable as workers free
up, so a list of a million costs nothing up front; a failed load yields its exception and the
batch goes on. `map(urls)` returns the results in the order of the addresses. The blocking
`Session` has both. From the command line, `leanpage fetch urls.txt -o out.jsonl` writes one
JSON line per address.

Each request takes the next proxy. A proxy that fails three times in a row rests for a minute,
and a request that is retried avoids the proxies it has already tried. A pool never falls
back to a direct connection. With a pool every proxy keeps its own cookies; when each proxy
should be a separate identity with its own session, create one session per proxy instead:

```python
sessions = [AsyncSession(proxy=line) for line in open("proxies.txt").read().split()]
```

At most `max_pages` pages load at the same time across all sessions (the CPU count, between 2
and 8; in a container, what its CPU quota and memory limit allow); further requests wait for a
free tab. `leanpage.configure(max_pages=4)` or
`LEANPAGE_MAX_PAGES=4` changes it.

### Crawling a site

```python
async for url, response in session.crawl("https://example.com/", max_pages=500, mode="auto"):
    if not isinstance(response, Exception):
        print(url, response.title)
```

Each address is loaded once, many at a time, within `max_pages`, `max_depth`, the start's host
(or `scope="domain"`) and `allow`/`deny` patterns. `follow=".pagination a"` takes links only
from parts of a page, `rules={"*/product/*": {"extract": spec}}` gives addresses options of
their own, `ignore_params=True` drops tracking parameters, and `sitemaps=True,
since="2026-12-01"` starts from what changed. robots.txt is read
only with `robots=True`, since a crawl of your own site should not depend on the file a
production site serves. `leanpage crawl https://example.com/ -o site.jsonl` does the same from
the command line.

### Traffic and blocks

```python
with Session(proxy=pool, retry=3, max_bytes=2_000_000_000, detect_blocks=True,
             static_cache=True) as session:
    response = session.get(url)
    response.transferred      # bytes this answer brought, headers and compressed bodies
    response.blocked          # None, or "cloudflare", "datadome", "captcha", "rate-limit", ...
    session.stats()           # requests and bytes in all, per mode and per proxy
```

`max_bytes` is a budget: the session refuses to start requests once it is spent.
`detect_blocks` is experimental and off by default: it recognises the pages bot protections
answer with, retries them through another proxy, and rests that proxy for that site only.
`static_cache=True` keeps scripts, styles, fonts and images that their servers mark as never
changing, per proxy and per site, and serves them to later sessions without a request.
`frames=False` loads no frames, and `block_consent=True` no cookie banners.
`consent="reject"` answers Google's and YouTube's consent page before it is shown, so
addresses in the EU, the UK and Switzerland get the results. A rotating gateway becomes
many identities with `ProxyPool.sticky("http://user-session-{id}:pw@gw:7777", 50)`, each
with its own address and cookies, replaced when a site turns it away. See
[docs/sessions.md](https://njprovk.github.io/leanpage/sessions/#traffic) and
[Google's consent page](https://njprovk.github.io/leanpage/sessions/#googles-consent-page).

### Reading data

```python
spec = {
    "title": "h1",
    "price": ".price",
    "images": ["img.gallery@src"],                                   # absolute addresses
    "reviews": [{"_": ".review", "author": ".name", "stars": "@data-stars"}],
}
response = session.get(url, extract=spec)
response.data           # {"title": ..., "price": ..., "images": [...], "reviews": [{...}, ...]}

response.links(internal=True)    # absolute, de-duplicated, in page order
response.meta                    # title, description, canonical, lang, OpenGraph, Twitter
response.json_ld()               # schema.org data: products, prices, breadcrumbs
response.tables()                # every table as rows of cell texts
response.markdown()              # the main content as Markdown, for search indexes and LLMs
response.page_data()             # the JSON the page carries: __NEXT_DATA__, Nuxt, Apollo...
```

In fast and full mode a spec runs in the page, on the live DOM, in one call; in raw mode it runs
in Python on the HTML as sent (with `leanpage[parse]`). The helpers need no extra package. All
of it is in [docs/parsing.md](https://njprovk.github.io/leanpage/parsing/).

### A page's own API

Many sites fill their pages from their own JSON API. Reading that is faster and sturdier than
parsing the HTML:

```python
response = session.get("https://shop.example/catalog", wait_for=".product", capture="*/api/*")
for call in response.captured:
    print(call["method"], call["status"], call["url"], call.get("json"))
```

```bash
leanpage api https://shop.example/catalog --wait-for ".product"
```

```text
METHOD  STATUS KIND      SIZE  URL
GET     200    json      5321  https://shop.example/api/items?page=1
POST    200    json        19  https://shop.example/api/meta

Read one directly, without rendering (a few milliseconds):
  leanpage get 'https://shop.example/api/items?page=1' --mode raw
```

Once you know the address, ask it in raw mode as the same session, with its cookies and proxy:
4 ms instead of rendering the page.

### Waiting, scripts, screenshots

```python
response = session.get(
    "https://example.com/product/42",
    wait_for=".price",                                 # content a script inserts
    # or stop_when=".price": read once it is there, stop the rest of the page
    # or wait_until="settled": until the page stops changing for half a second
    evaluate="document.querySelector('.price').textContent",
    screenshot="full",                                 # True, "full", a selector, or a dict
    pdf=True,
)
response.result           # what the script returned
response.screenshot       # PNG bytes
response.pdf              # PDF bytes
response.complete         # False when the page was still loading at the timeout
```

### Pages you work with

`session.open()` returns a live page in the same Chrome, with the session's cookies, proxy and
headers. Clicks, key presses and mouse moves are real input events, sent where the element
is on screen.

```python
with Session(proxy=pool) as session:
    with session.open("https://example.com/login") as page:
        page.fill("#email", "me@example.com")
        page.type("#password", "secret", delay=0.05)      # key by key
        page.check("#remember")
        page.press("#password", "Enter")
        page.wait_for(".dashboard")

        page.select("#country", label="Germany")
        page.upload("input[type=file]", "invoice.pdf")
        page.click("button.save")

        print(page.title(), page.url)
        print(page.texts(".notification"))

    response = session.get("https://example.com/account")   # still logged in
```

Frames, from the same site or another one, have the same methods. Dialogs are answered so
they never stop a page:

```python
payment = page.frame("iframe#payment")          # or frame(name=...), frame(url="*stripe*")
payment.fill("#card", "4242 4242 4242 4242")
payment.click("button[type=submit]")

page.dialogs = "dismiss"                        # default "accept"; or a function
```

| Reading | Input |
| --- | --- |
| `title()`, `url`, `text(sel)`, `texts(sel)`, `count(sel)`, `attribute(sel, name)`, `value(sel)`, `content()`, `evaluate(js)`, `screenshot(selector=, format=)`, `pdf()`, `expect_response(pattern)`, `wait_for_response(pattern)`, `har_start()`/`har_save(path)`, `expect_popup()`, `expect_download(path)`, `go_back()`, `go_forward()`, `reload()` | `click(sel, button=, count=)`, `type(sel, text, delay=)`, `press(sel, "Control+a")`, `fill`, `select`, `check`, `uncheck`, `upload`, `hover`, `focus`, `scroll`, `key_down`, `key_up`, `mouse_down`, `mouse_up`, `mouse_move`, `wait_for(sel, visible=, hidden=)` |

With `humanize=True`, for the session, one page or one call, input takes a person's paths and
time: the mouse travels to an element along a slightly bent path and stops somewhere around its
middle, buttons and keys stay down for a moment, typing has a rhythm, and pages scroll with the
wheel. `key_down()` and `mouse_down()` hold a key or a button until `key_up()` and `mouse_up()`.
`page.route()` answers, refuses or changes the page's own requests before they leave, as for
mocks, and costs nothing on pages without routes.

All of it is in [docs/pages.md](https://njprovk.github.io/leanpage/pages/).

### Looking less like a server

What a page could read on a Linux server with Chrome 158, checked with
[examples/fingerprint_check.py](https://github.com/NjProVk/leanpage/blob/main/examples/fingerprint_check.py), which you can run on your own:

| A page reads | `Session()` | `Session(privacy=True)` |
| --- | --- | --- |
| `HeadlessChrome` in the User-Agent or its brands | no; Chrome's brand list | no; Chrome's brand list |
| `navigator.webdriver` | `false` | `false` |
| Screen and window | 1920 x 1080 screen, 1366 x 768 window | the profile's screen |
| Camera, microphone, speakers | one each, nameless, as before a site is allowed to use them | the same |
| WebGL graphics card | `SwiftShader`, the software renderer of a machine without a GPU | a common Intel card |
| Timezone | the server's, often UTC | the profile's, `timezone="Europe/Berlin"`, or `"auto"` |
| Language and `Accept-Language` | `en-US` | the profile's, or `locale="de-DE"` |
| CPU cores, memory | the server's | the profile's |

```python
Session(privacy=True)                                   # a generated profile
Session(privacy=True, seed=42)                          # the same profile every time
Session(timezone="auto", proxy=pool)                    # each proxy's own timezone
Session(timezone="Europe/Berlin", locale="de-DE")       # just these two
Session(geo="auto", proxy=pool)                         # each proxy's timezone, language, place
Session(humanize=True)                                  # mouse and wheel move on each page first
```

With `humanize=True` every page `get()` renders is looked around with the mouse and the wheel,
one to three seconds, before it is read; nothing is clicked or typed. Some bot protections
record that movement on the pages they guard.

`timezone="auto"` asks, once per proxy and through that proxy, a public service which
timezone the proxy's address is in. Timezone, language, CPU count and screen are native
Chrome settings; the graphics card and memory come from a script that runs before the page's
own, whose replaced functions answer `toString()` like the originals. This makes a server's
browser consistent. It does not change the IP address or the TLS handshake, and a site that
studies browsers closely can still tell. Details in
[docs/sessions.md](https://njprovk.github.io/leanpage/sessions/#privacy).

### Names from other HTTP clients

Code written for requests, httpx, aiohttp or curl_cffi mostly runs unchanged:

| You wrote | Works as |
| --- | --- |
| `response.status` (aiohttp) | `response.status_code` |
| `response.reason_phrase` (httpx) | `response.reason` |
| `response.ok`, `.history`, `.is_redirect`, `.raise_for_status()` | the same |
| `allow_redirects=False` / `follow_redirects=False` | a redirect is returned as it is |
| `retries=3` | `retry=3` (default: no retries) |
| `cookies={...}`, `base_url=...`, `params=`, `data=`, `json=` | the same |
| `proxies={"https": ...}` (requests) | `proxy=...` |
| `impersonate="chrome"` (curl_cffi) | accepted and ignored: this is a real Chrome |

### For AI agents and other tools

```bash
leanpage mcp                         # an MCP server: fetch, extract, screenshots, live pages
leanpage serve                       # the HTTP API, also as Firecrawl's v2 API
leanpage sitemap https://example.com # a site's addresses from its sitemaps and links
leanpage watch pages.txt             # what changed since the last run
```

`page.outline()` lists what a page offers with refs (`@e3`) that work as selectors, and
`markdown(max_chars=..., chunks=..., query=...)` cuts a page down for a language model.
`get(url, visible=True)` reads only what a visitor sees, so text a page hides with its styles
cannot give a model orders
([docs/sessions.md](https://njprovk.github.io/leanpage/sessions/#what-a-visitor-sees)). There
is a Scrapy download handler, LangChain and LlamaIndex loaders, and OpenTelemetry spans; see
[docs/mcp.md](https://njprovk.github.io/leanpage/mcp/) and [docs/integrations.md](https://njprovk.github.io/leanpage/integrations/).

### Command line

```bash
leanpage get https://example.com                      # rendered HTML to stdout
leanpage get https://example.com --mode status        # just the status code
leanpage get https://example.com --mode raw -o page.html
leanpage get https://example.com --eval "document.title"
leanpage get https://example.com --screenshot page.png --full-page --pdf page.pdf
leanpage get https://example.com --proxy-file proxies.txt --retries 3 -b session=abc
leanpage get https://example.com --extract '{"title": "h1", "links": ["a@href"]}'
leanpage get https://example.com/api --mode http     # Chrome's request, without a tab
leanpage fetch urls.txt -o out.jsonl --concurrency 8  # many addresses, auto mode, JSON Lines
leanpage crawl https://example.com/ -o site.jsonl     # a site, link by link
leanpage api https://shop.example/catalog             # the JSON APIs a page reads
leanpage serve --port 8000                            # the HTTP API
leanpage install                                      # current Chrome for Testing
leanpage doctor                                       # can this machine render pages?
leanpage sweep                                        # remove profiles of killed processes
```

Exit code 0 means a complete page with a status below 400, 1 an error status or an unfinished
page, 2 a failure such as a timeout or an unreachable proxy. More in
[docs/cli.md](https://njprovk.github.io/leanpage/cli/).

## Measurements

Measured with leanpage 0.7.1 on a GitHub runner (ubuntu-latest, 4 cores, Chrome 158) by
the "Compare" workflow, which runs for every release, against pages on loopback, so that the
numbers show the engine and not the network. Medians of 20 requests on a warm session. Run
them yourself with the scripts in
[benchmarks/](https://github.com/NjProVk/leanpage/tree/main/benchmarks).

**Per request**, `python benchmarks/speed.py`. The local page has a stylesheet, four images, two
scripts, a slow third-party script and content a script fetches; example.com is one request
over the internet.

| | Local page |
| --- | --- |
| Plain HTTP client (`curl_cffi`), for comparison | 0.3 ms |
| `mode="status"` | 5.6 ms |
| `mode="raw"` | 6.1 ms |
| `mode="fast"` (default) | 68 ms |
| `mode="full"` | 369 ms |
| `mode="fast"` with `wait_for` content a script fetches | 119 ms |

Over the internet the network takes most of the time, and the modes come closer together; a
status request stops at the headers, so a large response is never downloaded. Measured over
the internet: [docs/speed.md](https://njprovk.github.io/leanpage/speed/).

**Throughput**, 96 loads of the local page through 4 sessions at once:

| `mode="status"` | `mode="raw"` | `mode="fast"` |
| --- | --- | --- |
| 155 pages/s | 163 pages/s | 32 pages/s |

**Live pages**, a form with two iframes:

| | Median |
| --- | --- |
| `session.open(url)`: a new tab and the page loaded | 78 ms |
| `page.type("#name", "leanpage")`: 16 key events | 40 ms |
| `page.click("#go")`: wait, scroll, mouse down and up | 16 ms |
| `page.text("#out")` | 0.4 ms |

Starting Chrome and loading the first page took about 0.5 s. It happens once per process,
with the first request or with `session.warm()`. The very first start on a new machine takes
longer, for every tool alike: Chrome reads its files from disk and builds its font cache,
which took 10 s on a fresh GitHub runner.

**On your own server**, with your network and your pages: the first request starts Chrome,
the second finds it running and only opens a new session.

```python
import time
from leanpage import Session

url = "https://example.com"
with Session() as first:
    started = time.perf_counter()
    first.get(url, mode="fast")  # Without warm-up: Chrome starts, then the page loads.
    cold = time.perf_counter() - started
    with Session() as second:  # Warm: Chrome runs; its own cookies and cache, none shared.
        started = time.perf_counter()
        second.get(url, mode="fast")
        warm = time.perf_counter() - started

print(f"without warm-up {cold:.2f} s, warm {warm:.2f} s")
```

**Memory**, `python benchmarks/memory.py --sessions 40` and `--sessions 100`: every session
through its own account on an authenticated proxy, PSS summed over all Chrome processes.

| | Processes | Memory |
| --- | --- | --- |
| Chrome idle, 1 session | 10 | 299 MB |
| 40 sessions idle | 10 | 363 MB |
| 100 sessions idle | 10 | 446 MB |
| 40 sessions loading 160 pages, 4 tabs at a time | 10 + one per open tab | 430 MB at the peak |
| 100 sessions loading 400 pages, 4 tabs at a time | 10 + one per open tab | 512 MB at the peak |
| After the last session closed | 0 | 0, profile removed |

The 10 processes are Chrome's 9 and the watchdog. A real page needs far more memory per open
tab than the test page, typically 50 to 300 MB; that is what `max_pages` limits.

**Against Playwright, Selenium, Crawlee and Scrapling**, the same local page with the same
Chrome 158, 40 loads per tool on a GitHub runner (ubuntu-latest), in the same run:

| | Start | One by one | Pages/s, 8 at once | Memory |
| --- | --- | --- | --- | --- |
| leanpage, fast mode | 0.42 s | 68 ms | 22.3 | 484 MB |
| leanpage, raw mode | 0.23 s | 8 ms | 113 | 366 MB |
| leanpage, http mode | 0.44 s | 1 ms | 1779 | 301 MB |
| Playwright | 0.66 s | 182 ms | 12.4 | 639 MB |
| Playwright, images blocked | 0.74 s | 220 ms | 14.5 | 668 MB |
| Scrapling, StealthySession | 1.38 s | 350 ms | 13.1 | 907 MB |
| Selenium | 1.67 s | 101 ms | 9.7 | 1288 MB |
| Crawlee, PlaywrightCrawler | 1.66 s | 478 ms | 3.0 | 683 MB |
| Crawlee, BeautifulSoupCrawler | 0.03 s | 1 ms | 1374 | no browser |
| Scrapling, AsyncFetcher | 0.00 s | 1 ms | 1326 | no browser |

How it is measured and what each row does:
[docs/comparison.md](https://njprovk.github.io/leanpage/comparison/).

## Nothing left behind

| Situation | Processes | Temporary profile |
| --- | --- | --- |
| `with` block ends, also by an exception or cancellation | stopped | removed |
| A request is cancelled or times out | its tab is closed | n/a |
| Sessions never closed, interpreter exits | stopped at exit | removed at exit |
| Sessions never closed, their event loop ended | stopped by the next request | removed then |
| Python is killed on Linux or macOS (`SIGKILL`, `SIGTERM`, OOM killer) | stopped by the watchdog | removed by the watchdog |
| Python is killed on Windows | stopped by the OS (job object) | removed by a later start |
| Chrome itself is killed | replaced on the next request | removed |

Every row is covered by a test, most of them in
[tests/test_cleanup.py](https://github.com/NjProVk/leanpage/blob/main/tests/test_cleanup.py), and the suite passes on
Linux, Windows and macOS, on Python 3.10 to 3.14. When Python runs as PID 1, as in a container
without an init process, leanpage also reaps the orphaned processes it inherits. How it all
works: [docs/cleanup.md](https://njprovk.github.io/leanpage/cleanup/).

## On a server

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install leanpage
leanpage install --with-deps
leanpage doctor
```

Run `leanpage install` as the user your service runs as: Chrome goes to that user's
`~/.cache/leanpage/browsers`. If system libraries are missing, `--with-deps` prints the one
`sudo apt-get satisfy ...` command that installs them (Debian, Ubuntu), from the list Google
ships with Chrome. A Chrome from the system's packages works just as well. As root, Chrome
runs without its sandbox, and leanpage says so in the log.

`leanpage doctor` prints a JSON report and exits with 0 when the machine is ready (shortened
here):

```json
{
  "leanpage": "0.10.0",
  "browser": "/home/app/.cache/leanpage/browsers/chrome-158.0.8127.107-linux64/chrome-linux64/chrome",
  "sandbox": "on",
  "shared_memory": "ok",
  "watchdog": true,
  "launch": "ok",
  "browser_version": "158.0.8127.107",
  "ready": true,
  "problems": []
}
```

In Docker:

```bash
docker build -t leanpage .
docker run --rm leanpage doctor
docker run --rm leanpage get https://example.com
```

The image runs as an unprivileged user and needs neither `--init` nor `--shm-size`. A systemd
unit, memory settings, monitoring and troubleshooting are in
[docs/server.md](https://njprovk.github.io/leanpage/server/).

### An HTTP API for other languages

```bash
LEANPAGE_TOKEN=change-me leanpage serve --port 8000 --proxy-file proxies.txt --mode auto
```

```bash
curl -s localhost:8000/fetch -H "Authorization: Bearer change-me"      -d '{"url": "https://example.com", "extract": {"title": "h1"}, "session": "shop"}'
```

`POST /fetch` takes every request option and answers JSON; calls with the same `session` name
share cookies. `POST /batch` streams one JSON line per address as loads finish. `GET /metrics`
is Prometheus text: pages, tabs, queue, memory, and per proxy its requests, failures, 403s,
429s and response time. It listens on 127.0.0.1 unless told otherwise. See
[docs/serve.md](https://njprovk.github.io/leanpage/serve/).

### Long-running services and big machines

```python
import leanpage

leanpage.configure(
    max_pages=8,            # tabs loading at once, per browser; "auto" follows the memory
    browsers=2,             # Chromes in this process; sessions spread over them
    recycle_after=5000,     # replace a Chrome after this many pages...
    max_memory_mb=1500,     # ...or when it uses more memory than this
)
```

A replacement waits until no load is running and no page from `open()` is open, keeps every
session's cookies, and takes about 0.3 s. The same settings exist as environment variables
(`LEANPAGE_BROWSERS`, `LEANPAGE_RECYCLE_AFTER`, `LEANPAGE_MAX_MEMORY_MB`). See
[docs/scaling.md](https://njprovk.github.io/leanpage/scaling/).

### When something goes wrong, and while you develop

```python
Session(debug_dir="leanpage-debug")     # failed or doubtful loads leave info.json, HTML, a screenshot
Session(state="login.json")             # cookies kept between runs of your program
Session(dev_cache=".leanpage-cache")    # each page asked for once while you write a parser
```

## Limits

- In fast and full mode `response.text` is the document after scripts ran, not the bytes the
  server sent; `mode="raw"` returns those bytes, and then nothing on the page ran.
- Fast mode reads a page before its stylesheets and before `load`. Content that appears late
  needs `wait_for` or `mode="full"`.
- Custom `headers` go with the page request and its redirects, not with the scripts and XHR the
  page loads. Pages from `open()` send them with every request.
- Privacy settings make a server's browser consistent, not invisible. The IP address, the TLS
  handshake and how pages are used are outside their reach.
- A SOCKS proxy with a password, SOCKS4a and `dns=` go through a small relay on 127.0.0.1,
  because Chrome cannot do them itself; the relay passes bytes and adds a little CPU.
- Auto mode judges a page by its HTML; a site that hides its content in an unusual way can be
  read raw when it should have been rendered. Ask for `mode="fast"` there.
- The HTTP API speaks plain HTTP: put a reverse proxy with TLS in front when it leaves the
  machine.
- On Linux ARM64 `leanpage install` takes Chrome for Testing 153 or newer, which has no
  WebGL.
- For an API that needs no browser, `mode="http"` answers at HTTP-client speed as the
  session's identity. Nothing on the page runs then, and HTTP/3 is not used; the details are
  in [docs/http-mode.md](https://njprovk.github.io/leanpage/http-mode/#limits).
- `detect_blocks` judges a page by marks protections leave; it can miss a block or take an
  odd page for one.

Please load pages the way you would want your own site to be loaded: respect `robots.txt`,
terms of service and rate limits. `RateLimit` exists for that.

## Documentation

All of it, searchable, at [njprovk.github.io/leanpage](https://njprovk.github.io/leanpage/):

| Topic | Read |
| --- | --- |
| All session options, `Response`, waiting, scrolling, shadow DOM, phones, timeouts, errors, privacy, many pages, sitemaps and crawling, traffic, blocks, the static cache, captured API calls | [docs/sessions.md](https://njprovk.github.io/leanpage/sessions/) |
| `mode="http"`: what it matches in Chrome, how it learns it, its limits | [docs/http-mode.md](https://njprovk.github.io/leanpage/http-mode/) |
| leanpage against Playwright, Selenium and Crawlee | [docs/comparison.md](https://njprovk.github.io/leanpage/comparison/) |
| Extraction specs, links, metadata, JSON-LD, tables, Markdown | [docs/parsing.md](https://njprovk.github.io/leanpage/parsing/) |
| The HTTP API, its Firecrawl-compatible endpoints and Prometheus metrics | [docs/serve.md](https://njprovk.github.io/leanpage/serve/) |
| Several browsers, replacing a browser, choosing the numbers | [docs/scaling.md](https://njprovk.github.io/leanpage/scaling/) |
| Live pages: input, `humanize`, held keys and buttons, selectors, outlines, forms, frames, dialogs | [docs/pages.md](https://njprovk.github.io/leanpage/pages/) |
| The MCP server for AI agents | [docs/mcp.md](https://njprovk.github.io/leanpage/mcp/) |
| Scrapy, LangChain, LlamaIndex, OpenTelemetry | [docs/integrations.md](https://njprovk.github.io/leanpage/integrations/) |
| Celery, arq, RQ, FastAPI | [docs/recipes.md](https://njprovk.github.io/leanpage/recipes/) |
| Coming from Playwright, Scrapling or Crawl4AI | [docs/migrating.md](https://njprovk.github.io/leanpage/migrating/) |
| Modes, measured speed, what makes a request cheap | [docs/speed.md](https://njprovk.github.io/leanpage/speed/) |
| Proxy formats, `ProxyPool`, rotation rules, statistics per proxy | [docs/proxies.md](https://njprovk.github.io/leanpage/proxies/) |
| `Retry`, `RateLimit`, crash recovery, queueing | [docs/reliability.md](https://njprovk.github.io/leanpage/reliability/) |
| Screenshots, PDF, JavaScript, CSS selectors | [docs/capture.md](https://njprovk.github.io/leanpage/capture/) |
| What is cleaned up, when, and how | [docs/cleanup.md](https://njprovk.github.io/leanpage/cleanup/) |
| Linux, Docker, systemd, memory, monitoring, troubleshooting | [docs/server.md](https://njprovk.github.io/leanpage/server/) |
| The command line, `leanpage install` | [docs/cli.md](https://njprovk.github.io/leanpage/cli/) |
| The interactive `Browser` API: plain-HTTP mode, pools, profiles | [docs/browser-api.md](https://njprovk.github.io/leanpage/browser-api/) |

Runnable examples are in [examples/](https://github.com/NjProVk/leanpage/tree/main/examples).

## Development

```bash
pip install -e ".[dev]"
pytest                       # needs Chrome; uses only loopback servers
ruff check . && ruff format --check .
```

See [CONTRIBUTING.md](https://github.com/NjProVk/leanpage/blob/main/CONTRIBUTING.md). Changes are listed in
[CHANGELOG.md](https://github.com/NjProVk/leanpage/blob/main/CHANGELOG.md).

## License

MIT. See [LICENSE](https://github.com/NjProVk/leanpage/blob/main/LICENSE).
