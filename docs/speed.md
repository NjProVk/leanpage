# Speed: three modes

A browser is slow when it does work nobody asked for. `mode` says how much of a browser
each request should use.

```python
session.get(url)                  # mode="full": the page, loaded
session.get(url, mode="fast")     # the page, as soon as its content exists
session.get(url, mode="raw")      # no page at all: the bytes the server sent
```

| | `full` (default) | `fast` | `raw` |
| --- | --- | --- | --- |
| Scripts run | yes | yes | no |
| `response.text` | rendered HTML | rendered HTML | the server's HTML, decoded |
| `response.content` | `text` as UTF-8 | `text` as UTF-8 | the exact bytes |
| Read when | `load` fired | HTML parsed, scripts ran | the response body arrived |
| Not downloaded | images, media, fonts | + stylesheets, trackers | everything but the document |
| `wait_for`, `evaluate`, screenshots, PDF | yes | yes | no |
| Cookies, proxy, TLS, headers | the session's, a real Chromium's | same | same |

Set the mode for a session, `Session(mode="fast")`, or for one request.

## What it costs

Measured with [benchmarks/speed.py](../benchmarks/speed.py) on Linux (WSL2, 16 cores,
Chrome 158), medians of repeated requests on a warm session. The ranges span several runs,
some of them with the machine in a power-saving mode.

A local page of ordinary weight: a stylesheet, four images, a script, a slow third-party-style
script, and content that a script fetches and inserts. Every resource answers after an
artificial delay, so the numbers show what each mode waits for:

| | Time | Content from scripts |
| --- | --- | --- |
| Plain HTTP client (`curl_cffi`) | 0.3 to 0.5 ms | no |
| `mode="raw"` | 4 to 9 ms | no |
| `mode="fast"` | 57 to 74 ms | what synchronous scripts built |
| `mode="fast", wait_for="#data"` | 110 to 135 ms | yes, including the fetched data |
| `mode="full"` | 320 to 380 ms | yes |

Real sites, where the network dominates. Every request asks the server again; a page that has
not changed may come back as `304 Not Modified` and be taken from the browser's cache, as in
any browser. That is why Chromium can beat a client that downloads the whole page every time:

| | `curl_cffi` | `raw` | `fast` | `full` |
| --- | --- | --- | --- | --- |
| example.com | 36 ms | 41 ms | 51 ms | 52 ms |
| python.org | 34 ms | 41 ms | 74 ms | 82 ms |
| A Wikipedia article, 420 KB | 66 ms | 56 ms | 131 ms | 123 ms |

So a raw request costs a few milliseconds more than an HTTP client. A rendered page costs what
its scripts and resources cost; `fast` removes the part of that which content does not need.
On light pages `fast` and `full` are close. The difference appears with slow stylesheets,
fonts, and third-party scripts, which is most of the commercial web.

Run the benchmark against your own target, with a string that only appears once scripts ran:

```bash
python benchmarks/speed.py https://your.site/page --marker 'class="price"'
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

Limits: the whole body is held in memory; options that need a page (`wait_for`, `evaluate`,
`screenshot`, `pdf`, `viewport`) raise `ValueError`; a request still occupies one tab while it
is in flight, so `max_pages` bounds concurrency in raw mode too.

## Fast mode

Fast mode still runs the page's scripts, because scripts are what build the content. It drops
the waiting and the downloads that content does not depend on:

- **Read at `DOMContentLoaded`** instead of `load`: the HTML is parsed and synchronous
  scripts have run. Images, async scripts and trackers that are still loading are not waited for.
- **No stylesheets**, in addition to images, media and fonts.
- **No trackers**: requests to the analytics and advertising hosts in `leanpage.TRACKERS`
  are refused before they leave.

Content that a script inserts after loading is not there yet at `DOMContentLoaded`. Name it:

```python
session.get(url, mode="fast", wait_for=".product")
```

That is usually the fastest correct way to load a script-built page: return the moment the
content exists, and not one request later.

Trade-offs to know. Without stylesheets, a script that measures layout sees different numbers.
A site that loads something it needs through a tag manager loses it. Every default can be
overridden for a session or a request:

```python
Session(mode="fast", block_resources=("Image", "Media", "Font"))    # keep stylesheets
Session(mode="fast", block_urls=())                                 # block no URLs
Session(mode="fast", block_urls=[*leanpage.TRACKERS, "*://ads.example.com/*"])
session.get(url, mode="fast", wait_until="load")
```

`block_urls` takes patterns with `*` and `?` wildcards and works in `full` mode as well.

## Fresh pages, cached resources

Within a session Chromium keeps an HTTP cache, which makes the scripts and stylesheets of a
site free after the first page. For the page itself that would be a trap: a second request for
an address could be answered from memory without the server being asked.

So an address the session has loaded before is requested again, with the header a browser
sends when a page is refreshed (`Cache-Control: max-age=0`). A first visit is sent exactly as
Chromium makes it. `fresh=False`, for a session or a request, leaves the page to the cache
whenever the server allowed caching. A `Cache-Control` header of your own is never replaced.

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
  The stream of network events, which costs CPU on every resource of every page, is never
  subscribed.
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

Chromium stays up while any session is open.

## Throughput

On the benchmark page with eight tabs, eight sessions loaded 100 to 240 raw pages per second
and 30 to 55 fast pages per second, depending on the run and the platform. Three things bound
it in practice:

- `max_pages`, the number of tabs loading at once.
- Chromium opens at most six connections per host for one session. Many requests to one host
  go faster through several sessions than through one.
- Your own `rate_limit`, which is there for the site's sake.
