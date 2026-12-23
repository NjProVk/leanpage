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
- **Six modes** decide how much of a browser a request uses: `fast` (default), `full`, `raw`,
  `status`, `auto`, and `http`, which sends Chrome's request without a tab. See
  [speed.md](speed.md) and [http-mode.md](http-mode.md).

To keep Chromium running between batches of work, keep any session open. A session that never
makes a request costs nothing:

```python
keeper = Session()          # for the lifetime of the service
keeper.warm()               # optional: start Chromium now, not with the first request
...
keeper.close()
```

`Session` and `AsyncSession` in the same process use two separate Chromiums. Pick one style.

A session works without `with` too, when your program decides when it starts and ends:

```python
session = AsyncSession(proxy=pool)
await session.start()       # Chromium and this session's context now; optional
...
await session.close()       # session.closed is True from here on
```

## Session options

```python
Session(
    proxy=None,
    headers=None,
    timeout=30.0,
    proxy_timeout=None,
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
    state=None,
    debug_dir=None,
    dev_cache=None,
    dev_cache_ttl=None,
    max_bytes=None,
    detect_blocks=False,
    static_cache=None,
    dns=None,
    humanize=False,
    shadow_dom=False,
    visible=False,
    mobile=False,
    geolocation=None,
    geo=None,
    auto_first=None,
    frames=True,
    block_consent=False,
    init_script=None,
    consent=None,
)
```

| Option | Meaning |
| --- | --- |
| `proxy` | One proxy, a list of proxies, or a `ProxyPool`. See [proxies.md](proxies.md). `None` is a direct connection; system proxy settings are ignored. `proxies={"https": ...}` is accepted for code written for `requests` or `curl_cffi`. |
| `headers` | Sent with the page request and its redirects. Not sent with scripts, images or XHR the page loads. |
| `timeout` | Seconds for one attempt. Time spent waiting for a free tab is not counted. A pair `(connect, read)`, as in `requests`, is one budget of both, its first number `proxy_timeout`. |
| `proxy_timeout` | Seconds the proxy may take to be connected to, to log in and to answer before the request ends with `ProxyError`. Default: 15 where leanpage's relay carries the proxy, else only `timeout`. See [proxies.md](proxies.md#a-proxy-that-says-nothing) for which proxies it holds. |
| `verify` | `False` accepts invalid TLS certificates. |
| `mode` | `"fast"` (default), `"full"`, `"raw"`, `"status"`, `"http"` or `"auto"`: how much of a browser each request uses. `"auto"` reads the page without rendering first and renders only when a script must build it. See [speed.md](speed.md). |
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
| `locale` | The language pages report and ask for, such as `"de-DE"`. `"auto"`: the language of the country the proxy sends from. |
| `geo` | `"auto"`: timezone, language and `navigator.geolocation` of where each proxy sends from, asked once per proxy for 5 minutes. Or a function of the proxy that gives its place from a database of your own. Options given explicitly win. See [Privacy](#privacy). |
| `state` | A JSON file for cookies and the localStorage of the sites the session read: read when the session starts, written when it closes (and by `save_state()`). A login survives restarts of your program. See [Keeping a login](#keeping-a-login). |
| `debug_dir` | A folder for evidence of what went wrong. See [Evidence of failures](#evidence-of-failures). Environment: `LEANPAGE_DEBUG_DIR`. |
| `dev_cache`, `dev_cache_ttl` | A folder that keeps GET responses while you write a parser. See [A cache for development](#a-cache-for-development). |
| `max_bytes` | A traffic budget: once the session's responses have brought this many bytes, it starts no more requests and raises `TrafficLimitExceeded`. See [Traffic](#traffic). |
| `detect_blocks` | Experimental, off by default. `True`: answers are checked for a bot protection's or rate limit's page; `response.blocked` names it. A function of a response, returning a name or `None`, adds blocks only your site shows. See [Blocks](#blocks-experimental). |
| `static_cache` | `True`, or a `StaticCache` several sessions share: scripts, styles, fonts and images that never change are served from memory. See [A static cache](#a-static-cache). |
| `dns` | DNS servers to look names up with instead of the system's: `"1.1.1.1"`, a list, or DNS over HTTPS, `"https://.../dns-query"`. See [proxies.md](proxies.md#dns-servers-of-your-own). |
| `humanize` | `True`: pages from `open()` get a person's mouse paths and typing (see [pages.md](pages.md#like-a-person-humanize)), and every page `get()` renders is looked around with the mouse and the wheel before it is read. See [Looking around first](#looking-around-first). |
| `shadow_dom` | `True`: every rendered page is read with its open shadow roots. See [Shadow DOM, scrolling, phones](#shadow-dom-scrolling-phones). |
| `visible` | `True`: every request also reads only what a visitor sees. See [What a visitor sees](#what-a-visitor-sees). |
| `html` | `False`: rendered pages come back without their HTML. See [Checks without the HTML](#checks-without-the-html). |
| `expect_status` | A status code, or several, for every request: an answer with another one is read at once, unrendered. See [Waiting](#waiting). |
| `mobile` | `True`: Chrome on an Android phone: its screen, touch, User-Agent and client hints. Not with `mode="http"`. |
| `geolocation` | `(latitude, longitude)` that `navigator.geolocation` answers with, the permission given. `"auto"`: where the proxy sends from. |
| `auto_first` | How `mode="auto"` reads a page first: `"http"` (without a tab, the default where curl_cffi is installed) or `"raw"` (through a tab). See [speed.md](speed.md#auto-mode). |
| `frames` | `False`: the frames of a page are never loaded; `"same-site"`: only those of the page's own site. Default `True`. Only `get()`; see [Frames and banners](#frames-and-banners). |
| `block_consent` | `True`: the scripts of cookie-consent platforms are never loaded, so no banner covers the page. See [Frames and banners](#frames-and-banners). |
| `consent` | `"reject"`: Google and YouTube are told "Reject all" before they ask, so their consent page never comes instead of the results. See [Google's consent page](#googles-consent-page). |
| `init_script` | JavaScript, or a list of scripts, run in every document before the page's own scripts, in `get()` pages and in pages from `open()`. A request can add its own. |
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
| `stop_when` | A CSS selector: the page is read as soon as it matches, before `wait_until` if it comes first, and the rest of its loading is stopped. See [Waiting](#waiting). |
| `expect_status` | `200`, or several such as `(200, 304)`: an answer with another status is read at its response, as raw mode reads it, and not rendered or waited for. See [Waiting](#waiting). |
| `fetch_from` | `mode="http"` only: the address of the page whose script sends this request with `fetch()`. See [http-mode.md](http-mode.md). |
| `cookies` | `{"name": "value"}` set for this address before it is loaded. They stay in the session afterwards, as a browser keeps them. |
| `allow_redirects` | `False`: a redirect is returned as it is (status 3xx, `location` header) and its target is never requested. Also accepted as `follow_redirects`. |
| `mode`, `timeout`, `proxy_timeout`, `wait_until`, `verify`, `block_resources`, `block_urls`, `fresh`, `viewport`, `retry` (or `retries`) | Override the session's setting for this request. |
| `evaluate`, `screenshot`, `pdf` | See [capture.md](capture.md). |
| `capture` | URL patterns (`*` wildcards) of the page's own requests whose responses to keep in `response.captured`. See [The page's own API calls](#the-pages-own-api-calls). |
| `wait_for_response` | URL patterns: the page is read once each has been answered; those responses are in `response.captured`. |
| `har` | A file to write what the tab sent and got for this request, as HAR 1.2: headers, sizes and timings, without bodies. Not in `mode="http"`. |
| `extract` | A spec of the fields to pick from the page; the result is `response.data`. See [parsing.md](parsing.md). |
| `humanize` | Look around the page with the mouse and the wheel before reading it, or not, whatever the session says. See [Looking around first](#looking-around-first). |
| `shadow_dom` | `True`: open shadow roots go into the HTML in their hosts' place, slots filled. See [Shadow DOM, scrolling, phones](#shadow-dom-scrolling-phones). |
| `visible` | `True`: `markdown()` gives only what a visitor sees, and in fast and full mode `response.visible_html` holds it. See [What a visitor sees](#what-a-visitor-sees). |
| `html` | `False`: in fast and full mode the page comes back without its HTML (`text` is empty). Status, url, headers, title, `extract`, `evaluate` and `detect_blocks` are read inside the page. See [Checks without the HTML](#checks-without-the-html). |
| `scroll` | `"end"`, or a number of screens to scroll down before the page is read. |
| `collect` | A CSS selector: the HTML of what it matches at every screen, once each, in `response.collected`. |

A `post` is a real browser navigation with that method and body, and `json=` is written as a
page's script writes it with `JSON.stringify`. The URL must be `http` or `https`. `wait_for`,
`stop_when`, `evaluate`, `screenshot`, `pdf`, `viewport`, `capture` and `humanize` need a
rendered page; in raw, status and http mode they raise `ValueError` before anything is sent.

Every request option has a type hint: editors that understand `Unpack[RequestOptions]` complete
the names and check the values.

## Many pages at once

```python
async for url, response in session.stream(urls, concurrency=16, mode="auto"):
    if isinstance(response, Exception):
        print(url, "failed:", response)
    else:
        print(url, response.status, response.title)

responses = await session.map(urls)      # in the order of urls; failures as exceptions
```

`urls` can be any iterable, a generator too: addresses are taken as loads finish, so a list of
a million costs no memory up front. `concurrency` defaults to the browser's `max_pages`; more
only queues. A failed load yields its exception instead of a response, so one bad address
does not end the batch; with `return_exceptions=False` the first failure is raised and the
rest is cancelled. All request options apply to every load; an item `(url, {options})` adds
options of its own, such as a POST body or an extract spec. The blocking `Session` has the
same `map()` and a `stream()` you loop over with `for`; leaving the loop early cancels the
loads still running. From the command line: `leanpage fetch urls.txt -o out.jsonl`.

## Saving a file

```python
response = await session.download("https://example.com/export.zip", "export.zip")
```

`download()` writes the body to the file as it arrives, a megabyte at a time: memory stays
small however large the file. It goes as the session, with its cookies and proxy, through
Chrome's network stack. The file appears under its name only once it is complete; an answer
of 400 or above is not saved and its body is the response's text.

## Crawling a site

```python
async for url, response in session.crawl("https://example.com/", max_pages=500, mode="auto"):
    if isinstance(response, Exception):
        continue
    print(url, response.title)
```

Every address is loaded once, many at a time, with the session's cookies, proxy and the
request options given. Links are followed from pages that answered below 400, within
`scope`: `"host"` (the start's host, default), `"domain"` (the same registrable domain:
`example.co.uk` with its subdomains, while `a.github.io` and `b.github.io` are two sites) or
`"all"`. `max_pages` (1000; `None` for no limit) and `max_depth` (links away from the start)
bound it; `allow` and `deny` take glob patterns such as `"*/blog/*"`, compiled regular
expressions or functions of the address. Images, archives, PDFs and other files are not
followed, unless `files=True` or a list of extensions such as `files=["pdf"]` asks for them.

```python
session.crawl(
    "https://shop.example/",
    follow=".pagination a, .product-list a",     # links only from these parts of a page
    rules={
        "*/product/*": {"extract": spec},        # request options per address
        "*/category/*": {"mode": "http"},        # the first pattern that matches wins
    },
    ignore_params=True,                          # utm_*, gclid, fbclid... make no new page
)
```

`follow` takes simple selectors: a tag, `.class`, `#id`, `[attribute]` and
`[attribute="value"]` (also `^=`, `$=`, `*=`), combined (`ul.list a`) and nested with
spaces; links are taken from inside the elements they match. `ignore_params` takes `True`
for the usual tracking parameters, or names and patterns (`["sessionid", "utm_*"]`, `"*"` for
every parameter); they are left out of the addresses loaded and compared.

robots.txt is read only with `robots=True` (or a user agent's name for its own rules): then
its `Disallow` rules and `Crawl-delay` are kept, and the links of a page marked `nofollow` are
not followed. It is off by default because a crawl of your own site should not depend on the
file a production site serves. The blocking `Session` has the same `crawl()`; from the
command line, `leanpage crawl URL -o site.jsonl`.

### Starting from the sitemaps

`sitemaps=True` adds every page the site's sitemaps list to the start, as pages at depth 0:
pages that no link reaches are crawled too. The sitemaps are read once the start page has
loaded, from the host it ended up on, as described under [A site's addresses](#a-sites-addresses);
the addresses they list go through `scope`, `allow`, `deny` and, with `robots=True`,
robots.txt, like links do. Finding them reads robots.txt for its `Sitemap:` lines even
without `robots=True`; only those lines are used then.

`since` (a `datetime`, a `date`, a timestamp or `"2026-12-01"`) keeps only the sitemap pages
whose `<lastmod>` is that recent or newer, and skips whole sitemaps an index dates older;
pages without a date are kept. With `max_depth=0` a crawl then loads only what changed:

```python
async for url, page in session.crawl(start, sitemaps=True, since="2026-12-01", max_depth=0):
    ...
```

### Going on after a stop

```python
async for url, response in session.crawl(start, checkpoint="crawl.jsonl"):
    ...
```

With `checkpoint=`, the crawl keeps its queue and the addresses it has seen in that file, one
JSON line per change, appended as it goes. Killed, interrupted, or stopped by leaving the loop,
the same call with the same file goes on where it stopped: the pages already handed out are
not loaded again, `max_pages` counts them, and what was queued is loaded. A page that was
being loaded, or was handed out and not yet finished with when the crawl stopped (the loop
body had not asked for the next one), comes again: nothing is lost, and at most those few
come twice. A file from a crawl of another start address raises `ValueError`. Once a crawl is
complete, running it again with its file yields nothing; delete the file to crawl again.

## A site's addresses

```python
urls = session.site_urls("https://example.com/")
```

`site_urls()` lists a site's addresses without rendering anything, the way a search engine
first learns them: from the sitemaps that robots.txt names (`Sitemap:` lines), or else from
`/sitemap.xml` and `/sitemap_index.xml`. Sitemap indexes are followed (at most 500 files),
gzip files are decompressed, and RSS, Atom and plain-text sitemaps are read too. Then come the
start page and its links that the sitemaps lack; `links=False` leaves those out. Every file is
read in raw mode as the session, a few at a time.

The addresses come in the order the sitemaps list them, each once, normalised as a crawl
normalises them. `scope`, `allow` and `deny` work as for `crawl()`; files (PDFs, images) are
listed too. `limit` (10,000; `None` for all) bounds the list and `timeout` each request. A
sitemap that cannot be read is skipped and logged at INFO. From the command line:
`leanpage sitemap URL`.

## Watching pages for changes

```python
from leanpage import ChangeWatch, Session

with Session() as session, ChangeWatch("watch.json") as watch:
    for url in urls:
        change = watch.check(session, url)
        if change.status != "unchanged":            # "new", "changed" or "unchanged"
            print(change.status, url)
            print(change.diff)                      # -lines that went, +lines that came
```

`ChangeWatch(path)` remembers pages in a JSON file: per address its ETag, its Last-Modified
date, a SHA-256 of its content, and the content itself (up to 200,000 characters) for the
next diff. `check(session, url, **options)` loads the page, in raw mode unless `mode=` says
otherwise, and compares; `await watch.acheck(async_session, url)` is the same with an
`AsyncSession`. Request options pass through.

In raw and http mode the request carries `If-None-Match` and `If-Modified-Since` from the last
look, so a server that knows its page did not change answers `304 Not Modified` without a
body: `change.response.status_code` is then 304 and the check cost a few hundred bytes. A
server that sends neither header gets an ordinary request, and the content decides. Rendered
modes send no conditions (a 304 would leave the browser without a page) and compare the
content too.

What is compared is the main content as `response.markdown()` gives it, for an HTML page, so
that a new advertisement or a changing token in a script does not count as a change; other
pages are compared as they came. `content="text"` compares the whole body, and a function of
the response compares whatever it returns. A changed HTTP status is a change as well. The
diff lists the lines that went and came, without context, at most `diff_lines=40` of them.
`watch.headers(url)` gives the conditions for a request of your own, and `watch.update(url,
response)` judges its response. The file is written by `save()`, and when a `with` block
ends; it goes to a temporary file first, which then replaces the old one. From the command
line: `leanpage watch urls.txt`.

## Traffic

Every response says how many bytes it brought, and the session adds them up:

```python
response.transferred          # headers and bodies as they came over the network, compressed
session.stats()
# {"requests": 120, "received": 18341210, "max_bytes": None, "left": None,
#  "modes": {"fast": 18102231, "http": 238979},
#  "proxies": {"user@10.0.0.1:8080": {"requests": 120, "received": 18341210}},
#  "static_cache": None}
```

In fast and full mode it is the document with the scripts, styles and data the page loaded,
counted from Chrome's own network events; cross-site frames and workers are not in it. The
first page of a session's context, one where nothing has loaded yet, runs without those
events: it saves a stream of them for every request of the page. Its count is the page's own
(Resource Timing): each file's compressed body plus 300 bytes for its headers, as Chrome
reports it, and 0 for a file of another site that does not allow timing
(`Timing-Allow-Origin`). A session with `max_bytes` always counts exactly. In raw
and status mode it is the headers and the body's declared length; in http mode what curl
received. Every attempt that got an answer counts, retries included.

`Session(max_bytes=500_000_000)` is a budget: once it is spent the session refuses to start
more requests with `TrafficLimitExceeded`; a request under way is not cut short. With a
`ProxyPool`, each proxy's bytes are in `pool.stats()` and `pool.report()`.

What saves traffic: fast mode leaves out images, fonts, media and trackers; `stop_when` stops
a page as soon as the data is there; raw and http mode download only the document; a
[static cache](#a-static-cache) serves files that never change from memory.

## Blocks (experimental)

```python
with Session(proxy=pool, retry=3, detect_blocks=True) as session:
    response = session.get(url)
    response.blocked          # None, or "cloudflare", "datadome", "captcha", "rate-limit", ...
```

With `detect_blocks=True` every answer is checked for the page a bot protection or rate limit
answers with instead of the site: Cloudflare, Akamai, DataDome, PerimeterX, Imperva, AWS WAF,
Kasada, Vercel, Sucuri, Google's "unusual traffic" page, a page that is mostly a captcha, and
429. Such an answer is retried like a failed one (`Retry.blocks`, on by default), and a pool's
proxy rests for that site only, longer each time, while it stays in use for others. A 429 is
read at its response, as `expect_status` reads an answer it did not ask for: it never turns
into the page by itself, so it is neither rendered nor waited for.

Only marks a protection puts on its own answers count, or marks together with a refusing
status: sites behind DataDome or Imperva carry their scripts on every page, and a login form
may have a captcha. Detection can still miss a block or take an odd page for one, which is
why it is off by default. `leanpage.blocks.detect(status, headers, text, url)` is the check
itself, for your own responses. With `html=False` the page looks for the same marks in
itself and the verdict is the same.

### Checks without the HTML

```python
response = session.get(url, wait_for="#search", html=False, extract={"title": "title"})
response.status_code, response.url, response.title, response.blocked, response.data
```

A check that needs the status, the final address, the headers, the title, what `extract` and
`evaluate` read and whether a protection answered does not need the page's HTML. With
`html=False` it is not serialized in the page, sent over DevTools and decoded here: on a
0.83 MB page shaped like a search result, reading it back took 11.5 to 12.3 ms, 6.5 to 7 ms
of the renderer's CPU and 1.1 to 1.3 ms of Python's; without the HTML 0.5 ms, and 3.5 to
3.7 ms when `detect_blocks` has the page look for its marks, which needs its HTML in the page.
The page itself costs far more (160 to 170 ms of the renderer's CPU there), so a whole check
gained little: 1.3 and 1.9 ms of Python's CPU in two runs. `response.text` is empty and the
parsing helpers find nothing; a function given as `detect_blocks` gets the response without
its text. Raw, status and http mode bring the body as always. `Session(html=False)` for every
request.

A function instead of `True` keeps those checks and adds your own, for a refusal only your
site shows, such as a page that answers 200 and says "Access denied":

```python
def refused(response):
    return "own-wall" if "Access denied" in response.text else None

AsyncSession(proxy=pool, detect_blocks=refused)
```

What it returns, a name or `None`, counts as `response.blocked` does; it may be async.

### Gateways that rotate

Residential and mobile proxy providers usually sell one gateway, with a session id and a
country in the user name. `ProxyPool.sticky` makes identities of it, each with its own id, so
its own exit address and its own cookies, and replaces one a site turns away:

```python
pool = ProxyPool.sticky("http://user-session-{id}-country-de:pw@gw.example:7777", size=50)
session = AsyncSession(proxy=pool, detect_blocks=True)
```

An identity answered with 403 or 429 (`renew_on=`), or with a page `detect_blocks` names,
gets a new id: a new address, and the session drops the browser context, and the cookies,
it had for the old one. See [proxies.md](proxies.md#many-proxies-proxypool).

## Frames and banners

```python
session.get(url, frames=False)            # no frame is loaded: video, maps, chat widgets
session.get(url, frames="same-site")      # only the frames of the page's own site
session.get(url, block_consent=True)      # no cookie-consent banner over the page
```

A page `get()` returns is its top document: frames never show in `response.text`, yet each
one costs a renderer process, its scripts and its requests through the proxy. `frames=False`
refuses their documents before they are requested. A site whose check or form lives in a
frame (a challenge, a payment field) needs its frames.

`block_consent=True` refuses the scripts of the common consent platforms (OneTrust,
Cookiebot, Didomi, Usercentrics, Quantcast, TrustArc, Sourcepoint, Iubenda, CookieYes,
Osano and others) the way `block_urls` does, in Chromium itself. Without them there is no
banner over the page, its screenshot and its text. A site that shows nothing until consent
is given then shows nothing.

### Google's consent page

From addresses in the EU, the EEA, the UK and Switzerland, Google and YouTube send a first
visit to `consent.google.com` instead of the results: a page of its own, not a banner, so
`block_consent` does not touch it. `consent="reject"` answers before Google asks: every new
browser context of the session gets the cookie Google keeps the answer "Reject all" in
(`SOCS`), for `google.com`, `youtube.com` and Google's domains in those countries, with one
call to the browser. Requests, pages from `open()` and mode="http" share it; nothing else
changes.

```python
with Session(proxy=german_proxy, consent="reject") as session:
    results = session.get("https://www.google.de/search?q=leanpage")
```

The cookie's format is Google's own and may change. A response that still came from the
consent page has an address that starts with `https://consent.`; answering it on a page
from `open()` keeps the cookie Google sets, and `state=` keeps it between runs.

## A static cache

```python
from leanpage import StaticCache

cache = StaticCache(max_mb=256)                 # or static_cache=True: one per process
sessions = [AsyncSession(proxy=line, static_cache=cache) for line in proxies]
```

Every session starts with an empty browser cache, so each one downloads a site's scripts and
styles again. A static cache keeps scripts, stylesheets, fonts and images in memory and serves
them to later page loads of every session given it, without a request.

Only files whose server says they never change are kept: `Cache-Control: immutable`, or a
max-age of 30 days or more, as versioned bundles are served. Never a private or no-store
answer, one that sets a cookie, or one that varies by anything but its encoding. Entries are
kept per proxy and per site of the page, as Chrome keys its own cache: a file fetched through
one proxy is not served to another, so a site that sends each country its own script cannot
mix them up, and one site cannot learn what another site loaded. `cache.stats()` and
`session.stats()["static_cache"]` show files, hits and the bytes saved.

## The page's own API calls

Most sites fill their pages from their own JSON API. `capture` keeps those answers, so you
read data instead of HTML:

```python
response = session.get("https://shop.example/catalog", wait_for=".product",
                       capture="*/api/*")
for call in response.captured:
    print(call["method"], call["status"], call["url"])
    items = call.get("json")               # parsed when it is JSON; otherwise call["text"]
```

Each entry has `url`, `method`, `status`, `type` (`xhr`, `fetch`, `script`...), `headers` and
the body as `json` (when it parses), `text`, or `base64` for binary data; `request_body` when
the page sent one. Only matching responses are held, each just long enough to read its body;
nothing else is buffered. Bodies over 20 MB are skipped (`"skipped": true`), as are event streams, whose body
never ends, and audio, video and other binary bodies of a size the server does not tell. Wait for the data
to arrive with `wait_for` or `wait_until="networkidle"`: in fast mode a page is read at
`DOMContentLoaded`, before many of its requests have finished. `wait_for` answers the moment
the element appears, so a call the page sends unawaited at that moment (tracking, say) is
recorded only with `wait_until="networkidle"` as well.

Once you know the address, ask it directly in raw mode, as the same identity, in a few
milliseconds instead of rendering the page. `leanpage api URL` lists what a page fetches and
prints that command.

## Keeping a login

```python
with Session(state="shop-login.json") as session:
    if not session.get_cookies():
        ...  # log in once, with session.open() and a form
    response = session.get("https://shop.example/orders")
```

The file holds the session's cookies as JSON. It is read when the session starts and written
when it closes, but only if the session loaded something, so an unused session never empties
it. `session.save_state(path)` writes it at any moment. Keep the file private: it is as good as
a password.

It also keeps the localStorage of the sites the session rendered, where single-page apps keep
their logins: read after each rendered page and when a page from `open()` closes, at most
512 KB per site. A new session puts it back in a site's first page, unless the site has
written to its localStorage by then. A file the Browser API saved (`save_storage_state`)
loads here too, and `load_storage_state` takes this one, so a login moves between the two.

## Evidence of failures

```python
Session(debug_dir="leanpage-debug")
```

Every failed load, page still loading at the timeout, and answer with a status of 400 or more
leaves a folder such as `20261209-104512-shop.example-RequestTimeout-3fa2c1/` with `info.json`
(address, mode, error, status, headers, timing, proxy), `page.html` and `page.png` when there
was a page to take them from. Pages that load normally cost nothing.

## A cache for development

```python
Session(dev_cache=".leanpage-cache", dev_cache_ttl=3600)
```

While you write a parser, every GET response is kept on disk and the same request with the
same options is answered from there, in milliseconds and without asking the site again.
`dev_cache_ttl` (seconds) limits how old a kept answer may be. Nothing is revalidated: this is
a tool for development, not a cache for production.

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
| `"settled"` | the HTML is parsed and then no element or text changed for half a second |

For content a script inserts later, name it: `wait_for=".price"`. That is faster and more
reliable than `networkidle`, which waits a fixed half second and never ends on pages that poll.
`"settled"` is for pages whose content you cannot name: it watches the document, not the
network, so polling and analytics do not keep it waiting; changes of attributes, which
animations make all the time, do not count.

`stop_when` works the other way round: the page is read as soon as the selector matches, even
before `wait_until`, and the rest of its loading is stopped, which saves time and traffic.
Without a match the page is read as usual, so it never waits longer:

```python
results = session.get("https://search.example/?q=chrome", stop_when=".result")
```

Raw mode waits for nothing but the response body, status mode for nothing but the headers.

`expect_status` says which answers are worth rendering. One with another status is read at
its response, as raw mode reads it: its body as the server sent it, nothing rendered, and
neither `wait_until` nor `wait_for` waited for. A selector only the real page has would never
appear on an error page, and the request would wait out its timeout:

```python
# Google's "unusual traffic" page answers 429: it comes back at once.
page = session.get(url, wait_for="#search", expect_status=200)
```

In `mode="auto"` an answer with another status is returned from the first read, without
rendering. `Session(expect_status=200)` sets it for every request.

## Looking around first

```python
response = session.get("https://shop.example/item/1", humanize=True)
```

With `humanize=True`, for the session or for one request, a page that `get()` renders is not
read the moment it is ready. The mouse first comes in and moves to two or three places on the
page along a hand's paths, with pauses, and the wheel turns a notch or a few. Nothing is
clicked and nothing is typed. Some bot protections record the mouse and the wheel on the pages
they guard; a visit without any is one of the signs they weigh. When the visit leads to another
document, as a challenge page that reloads does, that document is read once it is ready.

It costs one to three seconds a page, inside the request's `timeout`: a second is kept for
reading the page, and the visit is cut short to fit. In raw, status and http mode there is no
page: `humanize` from the session does nothing there, and asked for one request it raises
`ValueError`. With `mode="auto"` a request with `humanize=True` is rendered.

## Shadow DOM, scrolling, phones

```python
cards = session.get(url, shadow_dom=True)                 # web components' content in the HTML
feed = session.get(url, scroll="end")                     # until the page stops growing
rows = session.get(url, scroll="end", collect=".row")     # rows a long list drops, kept
phone = Session(mobile=True, geolocation=(52.52, 13.405)) # an Android phone in Berlin
```

`outerHTML` leaves shadow roots out. With `shadow_dom=True` every open shadow root is put
where its host is, with the light children in their slots, as the page shows them; closed
shadow roots stay out.

`scroll="end"` scrolls a screen at a time and waits a moment after each, so that what loads
at the bottom arrives. At the bottom it waits up to 2 seconds for more, moving the page a
little up and back as a hand does, since many lists load the next part on a scroll event and
from an API that takes its time. It stops when nothing more comes, or a second before the
timeout: give a long feed a longer `timeout`. A number scrolls that many screens. With
`humanize` the wheel turns. `collect=` keeps the HTML of what matches at every screen.

In fast mode a request with `scroll` loads the page's stylesheets, which fast mode skips
otherwise: without them a list can be shorter than the window, and then there is nothing to
scroll and nothing more is loaded.

`mobile=True` gives pages the screen, touch and pixel ratio of a phone and the User-Agent and
client hints of Chrome on Android; pages without a viewport tag lay themselves out 980 pixels
wide, as on a phone. In `mode="http"` it raises `ValueError`: that mode sends desktop Chrome's
request. `geolocation=` answers `navigator.geolocation` with that place, the permission given.

## What a visitor sees

A page can hold text its visitors never see: a paragraph a stylesheet hides, a menu kept
off screen, or instructions meant for a language model. With `visible=True` that text is
left out of what you read.

```python
response = session.get(url, visible=True)
response.markdown()        # only what a visitor sees
response.visible_html      # fast and full mode: the HTML of it
response.text              # still the whole document, for meta, json_ld() and the rest
```

In fast and full mode the page's stylesheets are loaded (fast mode skips them otherwise),
and the page is read as it is shown: what is `display: none`, `visibility: hidden`,
transparent, of font size 0, placed off the page, clipped to nothing, `hidden`,
`aria-hidden` or `inert` is left out. A stylesheet still on its way is waited for, 3 seconds
at most. This runs in a JavaScript world of leanpage's own, which the page's scripts cannot
tamper with.

Raw and http mode run no browser, so only what the HTML says itself is known: the `hidden`
and `aria-hidden` attributes and inline styles. `markdown(visible=True)` does the same
for any response, and `markdown(visible=False)` reads the whole document of one that asked
for `visible`. Text the same colour as its background, and text covered by another
element, still pass.

## Timeouts

`timeout` covers one attempt, from taking a tab to the page being ready.

- **No document within the timeout**: `RequestTimeout` is raised. It is also a `TimeoutError`.
- **The document arrived, the page did not finish**: no error. You get what is rendered so far,
  with `response.complete == False`. A slow tracker should not cost you a page that was
  readable after one second.
- **The proxy did not answer within `proxy_timeout`**: `ProxyError` is raised, long before
  `timeout` if you like. See [proxies.md](proxies.md#a-proxy-that-says-nothing).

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
| `mode` | `"fast"`, `"full"`, `"raw"`, `"status"` or `"http"`: how this response was obtained. |
| `transferred` | Bytes it brought over the network. See [Traffic](#traffic). |
| `blocked` | With `detect_blocks`: what answered instead of the site, or `None`. See [Blocks](#blocks-experimental). |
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
| `data` | What an `extract` spec found. |
| `captured` | The page's own responses that matched `capture`. |
| `collected` | With `collect`: the HTML of each match, in order, also of rows the page dropped meanwhile. |
| `timings` | Browser modes: seconds waiting for the proxy's `place` (`timezone`, `locale` or `geo` set to `"auto"`), `queued` for a tab, getting the browser `context` (0 when the session has it already) and the `tab` ready, on the `navigate` step, on the `wait`, `looking` around (humanize, scroll) and on the `read`; `reused_tab` says whether an earlier request's tab served it. |
| `links()`, `meta`, `json_ld()`, `tables()`, `markdown()` | Links, metadata, structured data, tables and readable Markdown of the page. See [parsing.md](parsing.md). |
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
Session(geo="auto", proxy=pool)                         # its timezone, language and place
Session(fingerprint=Fingerprint(locale="fr-FR", timezone="Europe/Paris"))
```

`timezone="auto"` asks, once per proxy and through that proxy, services that tell an
address where it is: ipinfo.io, get.geojs.io and ip-api.com, all at once, 5 seconds at most,
the first answer winning. Where curl_cffi is installed they are asked without a tab, as http
mode asks. `LEANPAGE_GEO_URL` puts a service of your own first, asked alone; it must answer
JSON with a `timezone` field, and may add a `country` (two letters) and `loc`
(`"52.52,13.40"`) or `latitude` and `longitude`.

The answer is kept for the whole process for 5 minutes (`LEANPAGE_PLACE_TTL`, in seconds; 0
asks every time), a minute when no service named a place: a session opened meanwhile for
the same proxy does not ask again, and a gateway that moves to another exit address under
one URL, as rotating ones do every few minutes, gets its new place within that time. Sessions
that ask about the same proxy at once share one question, which goes on when one of them is
cancelled. Still, a program that opens a new session for every proxy, as a proxy checker
does, pays for one question per proxy before its first page. When every service failed
because of the proxy itself (it refused, or could not be reached), the request raises
`ProxyError` at once. If none answers otherwise, pages keep the browser's own values and a
warning is logged.

The same answer gives `locale="auto"`, the language most people of that country use, for
the page and for `Accept-Language` (in http mode too), and `geolocation="auto"`, the place
`navigator.geolocation` reports. `geo="auto"` asks for all three; an option given explicitly
wins. A language that does not fit the country of the address is a common sign of a bot.

#### A place from a database of your own

`geo` also takes a function of the proxy (a `leanpage.proxy.Proxy`, with `host`, `port`,
`scheme` and `username`; None for a direct connection) that gives its place without asking
a service: a dict with `"timezone"`, `"country"` (two
letters) and `"latitude"` and `"longitude"` (or `"loc"`, `"52.52,13.40"`), as
`LEANPAGE_GEO_URL` answers. None, or an answer without a timezone, leaves it to the services as
`geo="auto"` does, and so does one that has not answered within 5 seconds. A plain function
runs in a thread; a coroutine function is awaited. Its
answers are kept as the services' are, for that function: give every session the same one,
not a new lambda each. With a local copy of GeoLite2 City (a free MaxMind
account) or DB-IP's City Lite, and `pip install maxminddb`:

```python
import socket

import maxminddb

from leanpage import Session

addresses = maxminddb.open_database("GeoLite2-City.mmdb")


def place(proxy):
    if proxy is None:
        return None  # The server's own connection: the services know it.
    found = addresses.get(socket.gethostbyname(proxy.host))
    location = (found or {}).get("location") or {}
    return {
        "timezone": location.get("time_zone"),  # DB-IP's lite database has none: services
        "country": (found or {}).get("country", {}).get("iso_code"),
        "latitude": location.get("latitude"),
        "longitude": location.get("longitude"),
    }


with Session(proxy="http://user:password@203.0.113.7:8080", geo=place) as session:
    session.get("https://example.com")
```

This looks up the proxy's own address, so it holds only for proxies that send from it, as
datacenter and static proxies do. A gateway, and residential and mobile proxies in general,
send from other addresses than the one you connect to, often a new one for every connection
or every few minutes: for them the database knows the gateway, not the exit, and the services,
asked through the proxy, are the ones that see the address the site sees.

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
| `timeout=(5, 30)` (requests, curl_cffi) | one budget of 35 seconds, of which a silent proxy gets 5: `timeout=35, proxy_timeout=5` |
| `impersonate="chrome"` (curl_cffi) | accepted and ignored: this is a real Chrome |

Not provided: streaming bodies, `auth=`, `elapsed` as a `timedelta` (it is a number of seconds),
and aiohttp's `await response.text()`: `text` is a plain attribute.

## Errors

All exceptions derive from `LeanpageError`.

| Exception | Raised when |
| --- | --- |
| `RequestTimeout` | No document arrived in time. Also a `TimeoutError`. |
| `NavigationError` | The page could not be loaded: DNS, TLS, connection. The message carries Chromium's `net::ERR_...` code. |
| `ProxyError` | The proxy refused the connection or the credentials, or did not answer in time. A `NavigationError`. |
| `HTTPError` | `raise_for_status()` on a 4xx or 5xx. A `NavigationError`; `.response` holds the response. |
| `JavaScriptError` | The `evaluate` script threw or did not compile. |
| `BrowserClosedError` | The session is closed, or Chromium died and the request could not be repeated. |
| `BrowserNotFoundError` | No Chrome, Chromium or Edge is installed. |
| `TrafficLimitExceeded` | The session has received its `max_bytes`; it starts no more requests. |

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
| `max_pages` | `LEANPAGE_MAX_PAGES` | Tabs at once, loading or waiting. Default: the CPU count, between 2 and 8; in a container, its CPU quota and memory limit count (see [server.md](server.md#memory)). |
| `tab_ttl` | `LEANPAGE_TAB_TTL` | Seconds an emptied tab waits for its session's next request. Default 3. `0` gives every request a new tab. |
| `executable` | `LEANPAGE_EXECUTABLE` | Path to the browser. Default: found automatically. |
| `temp_dir` | `LEANPAGE_TEMP_DIR` | Parent directory of the temporary profile. Default: the system one. |
| `sandbox` | `LEANPAGE_SANDBOX=0` | `False` starts Chromium with `--no-sandbox`. Default: on, except as root on Linux where Chromium cannot start with it. |
| `headless` | | `False` shows a window. Needs a display. |
| `args` | | Extra Chromium command-line switches. |
| `browser_url` | `LEANPAGE_BROWSER_URL` | A browser that runs elsewhere, used instead of starting one: `ws://...` or `http://host:9222`. Sessions open their own contexts there and leave the browser running. A SOCKS login, SOCKS4a and `dns=` need the local relay, which such a browser cannot reach. |

Settings apply to the next Chromium start. Call `configure` before the first request.

`leanpage.stats()` returns what the engine is doing right now:

```python
[{"running": True, "pid": 4242, "sessions": 40, "open_tabs": 8, "idle_tabs": 0, "queued": 12,
  "max_pages": 8, "pages_loaded": 1873, "chromium_starts": 1, "profile": "/tmp/leanpage-x1"}]
```

`open_tabs` are loading now, `idle_tabs` are emptied and waiting for their session's next
request. `tabs_created` and `tabs_reused` count tabs started and requests served by a tab an
earlier request emptied: the second saves starting a renderer each time. A `chromium_starts` above 1 means Chromium died and was replaced. The list is empty
while no session has made a request.

## Logging

leanpage logs to the `leanpage` logger. Retries are logged at `INFO`, a replaced Chromium and
an unusual startup at `WARNING`. Proxy passwords are never logged.

```python
import logging
logging.getLogger("leanpage").setLevel(logging.INFO)
```
