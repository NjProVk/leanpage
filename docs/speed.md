# Speed: the modes

A browser is slow when it does work nobody asked for. `mode` says how much of a browser
each request should use.

```python
session.get(url)                    # mode="fast": the page, as soon as its content exists
session.get(url, mode="full")       # the page, completely loaded
session.get(url, mode="raw")        # no page at all: the bytes the server sent
session.get(url, mode="status")     # only the status code and headers; no body at all
session.get(url, mode="http")       # what raw mode asks, sent without a tab (leanpage[http])
```

| | `fast` (default) | `full` | `raw` | `status` | `http` |
| --- | --- | --- | --- | --- | --- |
| Scripts run | yes | yes | no | no | no |
| `response.text` | rendered HTML | rendered HTML | the server's HTML, decoded | empty | the server's HTML, decoded |
| `response.content` | `text` as UTF-8 | `text` as UTF-8 | the exact bytes | empty | the exact bytes |
| Done when | HTML parsed, scripts ran | `load` fired | the body arrived | the headers arrived | the body arrived |
| Not downloaded | images, media, fonts, stylesheets, trackers | images, media, fonts | everything but the document | everything, the body included | everything but the document |
| `wait_for`, `evaluate`, screenshots, PDF | yes | yes | no | no | no |
| Takes a tab | yes | yes | yes | yes | no |
| Cookies, proxy, TLS, headers | the session's, a real Chromium's | same | same | same | the session's cookies and proxy; Chrome's TLS and headers, sent by curl_cffi |

Set the mode for a session, `Session(mode="full")`, or for one request.

## What it costs

Measured with [benchmarks/speed.py](../benchmarks/speed.py) on Linux (WSL2, 16 cores,
Chrome 158), medians of repeated requests on a warm session. Timings on this machine moved by
up to half between runs; compare within a row.

A local page of ordinary weight: a stylesheet, four images, a script, a slow third-party-style
script, and content that a script fetches and inserts. Every resource answers after an
artificial delay, so the numbers show what each mode waits for:

| | Time | Content from scripts |
| --- | --- | --- |
| Plain HTTP client (`curl_cffi`) | 0.3 to 0.5 ms | no |
| `mode="status"` | about 7 ms | no body at all |
| `mode="raw"` | 4 to 9 ms | no |
| `mode="fast"` | 57 to 74 ms | what synchronous scripts built |
| `mode="fast", wait_for="#data"` | 110 to 135 ms | yes, including the fetched data |
| `mode="full"` | 320 to 380 ms | yes |

Real sites, where the network dominates, in one run. Every request asks the server again; a
page that has not changed may come back as `304 Not Modified` and be taken from the browser's
cache, as in any browser. That is why Chromium can beat a client that downloads the whole
page every time:

| | `curl_cffi` | `status` | `raw` | `fast` | `full` |
| --- | --- | --- | --- | --- | --- |
| example.com | 36 ms | 43 ms | 43 ms | 62 ms | 62 ms |
| python.org | 32 ms | 36 ms | 39 ms | 91 ms | 111 ms |
| A Wikipedia article, 420 KB | 66 ms | 55 ms | 60 ms | 168 ms | 181 ms |

So a status or raw request costs a few milliseconds more than an HTTP client. A rendered page
costs what its scripts and resources cost; `fast` removes the part of that which content does
not need. On light pages `fast` and `full` are close. The difference appears with slow
stylesheets, fonts, and third-party scripts, which is most of the commercial web.

Run the benchmark against your own target, with a string that only appears once scripts ran:

```bash
python benchmarks/speed.py https://your.site/page --marker 'class="price"'
```

## Status mode

A status request is a real top-level navigation by Chromium that is cut off the moment the
status line and headers have arrived. The body is never read, nothing is rendered, no other
request is made.

```python
with Session(mode="status", proxy=pool) as session:
    for url in urls:
        response = session.get(url)
        print(url, response.status_code, response.headers.get("content-type"))
```

- The server sees an ordinary browser navigation: the same TLS, headers and cookies as for
  any other mode. It is a `GET`, not a `HEAD`, so the status is the one a visitor gets; many
  servers answer `HEAD` differently, or not at all.
- What it saves is the body. On a 20 MB response over loopback a status request took 9 ms and
  a raw request 350 to 390 ms; the server had sent about 2 MB of the 20 before the cut. Over a
  real network less is in flight. Through a metered proxy, that is traffic you do not pay for.
- A server that sends its headers and then takes forever with the body is no obstacle: the
  answer is there with the headers.
- Redirects are followed and the final status is returned. To see the redirect itself, pass
  `allow_redirects=False`: you get the `301` or `302` and its `location` header, and its
  target is never requested. This works in every mode.
- `text` and `content` are empty. Everything else (`status_code`, `headers`, `url`, retries,
  proxy rotation) works as usual.

From the command line, the status code is printed and the exit code tells success:

```bash
leanpage get https://example.com --mode status                  # prints 200
leanpage get https://your.site/old-page --mode status --no-redirects   # prints 301
```

## Raw mode

A raw request is a real top-level navigation by Chromium, stopped at the moment the response
body has arrived. Nothing is parsed, nothing runs, no subresource is requested.

- The server sees what it sees from a browser: Chromium's TLS and HTTP/2 or HTTP/3 behaviour,
  its headers, `Sec-Fetch-Dest: document`, the session's cookies.
- `Set-Cookie` is honoured, redirects are followed, `post` works.
- `response.content` is the body byte for byte, so it also fetches JSON, images and files.
- `response.text` decodes it by the `Content-Type` charset, a byte order mark, a `<meta>`
  charset, or UTF-8.

The pattern this enables: **render when you must, fetch raw when you can, as one identity.**

```python
with Session(proxy=proxy) as session:
    session.get("https://shop.example/", wait_for="#app")        # scripts set the cookies
    for page in range(1, 50):
        listing = session.get(f"https://shop.example/api/items?page={page}", mode="raw")
        items = listing.json()                                     # same cookies, same proxy
```

Limits of raw and status mode: options that need a page (`wait_for`, `evaluate`, `screenshot`,
`pdf`, `viewport`) raise `ValueError`; a request still occupies one tab while it is in flight,
so `max_pages` bounds concurrency in these modes too. Raw mode holds the whole body in memory,
and with `allow_redirects=False` it returns a redirect with an empty body, because Chromium
keeps none.

## Http mode

`mode="http"` asks what raw mode asks, as this session's Chrome would ask it, but sends the
request with curl_cffi instead of a tab: the same TLS and HTTP/2 handshakes, the headers
Chrome sends in the order it sends them, the session's cookies both ways. On loopback a
request takes about a millisecond instead of four, and since it takes no tab it never waits
behind pages that render. `fetch_from=` sends it as a page's script would. What it matches
and how it learns that from Chrome is in [http-mode.md](http-mode.md).

## Auto mode

`mode="auto"` reads the page without rendering it, and looks at what came. Where curl_cffi
is installed (`leanpage[http]`) that read is in http mode: Chrome's own request without a
tab, a millisecond, and no tab slot taken, so plain pages never queue behind rendered ones.
Without it, or with `auto_first="raw"`, it is a raw read through a tab. robots.txt and
sitemaps are read the same way. It renders the page in fast mode only when the HTML is not
what a browser would show:

- an app shell: an empty `#root`, `#app`, `#__next` or similar, or less than about 200
  characters of text next to a script that runs (JSON-LD and templates do not count);
- a `<noscript>` asking to enable JavaScript;
- a check that only a running script passes (a 403, 429 or 503 with a known challenge page).

JSON and other content that is not HTML is never rendered. The decision is remembered per host
and first path segment: once `/app/...` needed rendering, its next pages go straight to fast
mode, while `/blog/...` on the same site is still read raw. A request that needs a page
anyway (`wait_for`, `evaluate`, `capture`, a screenshot) and any method other than GET go
straight to fast mode; a POST is never sent twice. `response.mode` says what was used.

For pages that read well without rendering, auto mode costs what http (or raw) mode costs;
a page that needs rendering is rendered from the document already read, which the site is
not asked for again, so the first time costs that read more than fast mode.

Two more options save work on rendered pages: `frames=False` loads no frames at all, and
`block_consent=True` leaves out cookie-consent banners. See
[sessions.md](sessions.md#frames-and-banners).

## Fast mode, the default

Fast mode still runs the page's scripts, because scripts are what build the content. It drops
the waiting and the downloads that content does not depend on:

- **Read at `DOMContentLoaded`** instead of `load`: the HTML is parsed and synchronous
  scripts have run. Images, async scripts and trackers that are still loading are not waited for.
- **No stylesheets**, in addition to images, media and fonts.
- **No trackers**: requests to the analytics and advertising hosts in `leanpage.TRACKERS`
  are refused before they leave.

Content that a script inserts after loading is not there yet at `DOMContentLoaded`. Name it:

```python
session.get(url, wait_for=".product")
```

That is usually the fastest correct way to load a script-built page: return the moment the
content exists, and not one request later.

Trade-offs to know. Without stylesheets, a script that measures layout sees different numbers.
A site that loads something it needs through a tag manager loses it. A page whose content
appears only after `load` needs `wait_for`, or `mode="full"`. Every default can be overridden
for a session or a request:

```python
Session(mode="full")                                                # load everything, read at load
Session(block_resources=("Image", "Media", "Font"))                 # fast, but keep stylesheets
Session(block_urls=())                                              # fast, but block no URLs
Session(block_urls=[*leanpage.TRACKERS, "*://ads.example.com/*"])
session.get(url, wait_until="load")
```

`block_urls` takes patterns with `*` and `?` wildcards and works in `full` mode as well.
A request that takes a screenshot or a PDF waits for `load` and downloads images in fast mode
too, because a picture of a page without them helps nobody.

## Stopping early

`stop_when=".result"` reads a page as soon as the selector matches and stops the rest of its
loading: scripts still on their way, images, requests the page makes later. A results page
that streams its list in the first kilobytes is read before its last scripts arrive, with
less traffic. Without a match the page is read at `wait_until` as usual, so `stop_when` can
make a request shorter but never longer.

## Fresh pages, cached resources

Within a session Chromium keeps an HTTP cache, which makes the scripts and stylesheets of a
site free after the first page. For the page itself that would be a trap: a second request for
an address could be answered from memory without the server being asked.

So an address the session has loaded before is requested again, with the header a browser
sends when a page is refreshed (`Cache-Control: max-age=0`). A first visit is sent exactly as
Chromium makes it. `fresh=False`, for a session or a request, leaves the page to the cache
whenever the server allowed caching. A `Cache-Control` header of your own is never replaced.

Across sessions nothing is shared: each starts with an empty cache. A
[static cache](sessions.md#a-static-cache) keeps the files a server marks as never changing,
versioned scripts and stylesheets, and serves them to every session given it.

Service workers never answer in the server's place. A site's service worker would serve later
visits from its own offline copy, without a status code or headers from the server; every
navigation of a session bypasses them and goes to the network.

An `http://` address is fetched over http, as an HTTP client would, unless the site demands
https itself (HSTS, or an HTTPS record in its DNS). Chromium then upgrades the request before
it is sent; that is not a redirect from the server, so it does not appear in `history` and
is followed even with `allow_redirects=False`. `response.url` shows where the page came from.

## What makes a request cheap

- **Tabs are reused.** Starting a tab means starting a renderer process, which used to be most
  of the engine's own cost. A tab is now emptied after its request and kept for the session's
  next one. In one process, a minute apart, on a tiny local page:

  | | New tab for every request | Reused tab |
  | --- | --- | --- |
  | Linux, rendered | 44 to 48 ms | 22 to 25 ms |
  | Linux, raw | 35 to 38 ms | 7 to 8 ms |
  | Windows, rendered | 71 to 74 ms | 23 to 24 ms |
  | Windows, raw | 64 ms | 7.5 to 8 ms |

  The machine was in a power-saving mode for this run. At full clock the reused-tab figures
  on Linux were 12 to 15 ms rendered and 4 to 5 ms raw.
- **A tab is kept only when it will be used.** If other sessions are queued and this one is
  not, its tab is closed at once instead of being emptied first. A request whose session's
  tab is still being emptied waits the few milliseconds for it rather than starting another.
- **Chromium does not swap processes on navigation.** Its back-forward cache would start a new
  renderer for every page in a reused tab and keep the old page in memory. It is off.
- **Only the document request is intercepted.** Status and headers come from that one request.
- **Events nobody asked for are dropped unread.** Chromium reports every request of a page;
  those events are recognised by their first bytes and discarded before they are parsed. On
  github.com that is about 400 messages per page that are never parsed.
- **Settings are sent as differences.** A reused tab is told only what changed since its
  last request.

A waiting tab holds about 55 MB. It waits `tab_ttl` seconds, 3 by default, then is closed;
there are never more tabs than `max_pages`. `leanpage.configure(tab_ttl=0)` or
`LEANPAGE_TAB_TTL=0` gives every request a new tab, which is slower and marginally lighter.

A reused tab starts each request empty: the previous page, its timers and connections are
gone, and its site's `sessionStorage` is cleared. Cookies and `localStorage` belong to the
session and stay, as they always did. Requests of different sessions never share a tab.

## Cold start

The first request of a process starts Chromium: 0.2 to 0.4 seconds, closer to a second right
after a reboot when its files are not in the disk cache yet. To take that out of the first
request, start it while your service starts:

```python
session = Session(proxy=proxy)
session.warm()              # await session.warm() for an AsyncSession
```

Chromium stays up while any session is open. Neither the start nor reading the browser's own
User-Agent counts against a request's `timeout`.

## Throughput

On the benchmark page with eight tabs, eight sessions loaded 100 to 240 raw or status pages
per second and 30 to 55 fast pages per second, depending on the run and the platform. Three
things bound it in practice:

- `max_pages`, the number of tabs loading at once.
- Chromium opens at most six connections per host for one session. Many requests to one host
  go faster through several sessions than through one.
- Your own `rate_limit`, which is there for the site's sake.

## Since 0.10.0

`python benchmarks/speed.py` on one machine (Linux on WSL 2, 16 cores, Chrome 158), the code
before these changes and after them, run in turn, twice each. Where the two runs differ, both
are shown.

| | Before | After |
| --- | --- | --- |
| `mode="status"` | 4.0 ms | 3.0 ms |
| `mode="raw"` | 5.1 ms | 3.3 ms |
| `mode="fast"` | 59 ms | 54 ms |
| `session.open(url)` | 42 ms | 35 ms |
| `page.type()`, 8 characters | 20 ms | 12 ms |
| 96 loads, 8 sessions, `mode="status"` | 202 and 245 pages/s | 394 and 479 pages/s |
| 96 loads, 8 sessions, `mode="raw"` | 242 and 253 pages/s | 365 and 473 pages/s |
| 96 loads, 8 sessions, `mode="fast"` | 54 and 61 pages/s | 46 and 73 pages/s |

What changed:

- A tab given back keeps its page and frees its place at once; the session's next request
  goes straight on from that page instead of through about:blank, and going on to another
  site no longer starts a new renderer process.
- Status and raw requests, which never draw the page, get tabs without a window.
- An uncompressed body of up to 8 MB is read in one message.
- Typing and clicking without humanize send their input events together.

Fast mode with 8 sessions spread too much from run to run to show a difference. A session
per page, as a proxy checker opens, is in [scaling.md](scaling.md): there the settings
`browsers` and `linger` matter far more than any of this.

## Measured on CI

The "Compare" workflow runs these scripts for every release on a GitHub runner
(ubuntu-latest, 4 cores, Chrome 158), against pages on loopback, so that the numbers show
the engine and not the network. The figures below are from the run for leanpage 0.10.0.
Medians of 20 requests on a warm session.

### Per request

`python benchmarks/speed.py`. The local page has a stylesheet, four images, a script, a slow
third-party-style script and data a script fetches and inserts.

| | Median |
| --- | --- |
| Plain HTTP client (`curl_cffi`), for comparison | 0.5 ms |
| `mode="status"` | 5.7 ms |
| `mode="raw"` | 4.1 ms |
| `mode="fast"` (default) | 60 ms |
| `mode="full"` | 361 ms |
| `mode="fast"` with `wait_for` the data a script fetches | 111 ms |

Starting Chromium took 236 ms, once per process. On a fresh runner the very first start
takes longer for every tool alike, about 10 s, while Chrome reads its files from disk and
builds its font cache.

### Throughput

96 loads of the local page through 4 sessions at once:

| `mode="status"` | `mode="raw"` | `mode="fast"` |
| --- | --- | --- |
| 197 pages/s | 240 pages/s | 33 pages/s |

### Live pages

A form with two iframes:

| | Median |
| --- | --- |
| `session.open(url)`: a new tab and the page loaded | 66 ms |
| `page.type("#name", "leanpage")`: 16 key events | 32 ms |
| `page.click("#go")`: wait, scroll, mouse down and up | 13 ms |
| `page.text("#out")` | 0.3 ms |

### Memory

`python benchmarks/memory.py --sessions 40` and `--sessions 100`: every session through its
own account on an authenticated proxy, PSS summed over all Chrome processes.

| | Processes | Memory |
| --- | --- | --- |
| Chrome idle, 1 session | 10 | 299 MB |
| 40 sessions idle | 10 | 362 MB |
| 100 sessions idle | 10 | 445 MB |
| 40 sessions loading 160 pages, 4 tabs at a time | 14 at the peak | 431 MB at the peak |
| 100 sessions loading 400 pages, 4 tabs at a time | 14 at the peak | 514 MB at the peak |
| After the last session closed | 0 | 0, profile removed |

The 10 processes are Chrome's 9 and the watchdog; each open tab adds one. A real page needs
far more memory per tab than the test page, typically 50 to 300 MB, and that is what
`max_pages` limits.
