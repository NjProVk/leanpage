# HTTP API: `leanpage serve`

`leanpage.server` puts a small HTTP API in front of leanpage sessions. Programs in any language
can then load pages through the browser of one Python process, over plain HTTP and JSON.

```bash
curl -s 127.0.0.1:8000/fetch -d '{"url": "https://example.com"}'
```

```json
{"status": 200, "reason": "OK", "url": "https://example.com/", "title": "Example Domain", ...}
```

It uses the standard library only: no web framework, no extra dependency.

## Running it

From Python, `run` blocks until Ctrl+C or SIGTERM. It then closes every session, stops Chromium
and returns:

```python
from leanpage.server import run

run(port=8000, token="change-me", proxy="http://user:password@host:8080", timeout=30)
```

Inside your own event loop, `serve` does the same until its task is cancelled:

```python
import asyncio
from leanpage.server import serve

async def main():
    await serve(port=8000, token="change-me", mode="fast", retry=2)

asyncio.run(main())
```

From the command line, `leanpage serve` runs the same server; `leanpage serve --help` lists its
flags, which correspond to the arguments below:

```bash
LEANPAGE_TOKEN=change-me leanpage serve --port 8000 --proxy-file proxies.txt --mode auto
leanpage serve --host 0.0.0.0 --token "$TOKEN" --max-pages 8 --timezone auto --warm
```

The token is read from `LEANPAGE_TOKEN` when `--token` is not given, so it stays out of the
process list. Request bodies can use every request option, `extract` and `capture` included.

| Argument | Default | Meaning |
| --- | --- | --- |
| `host` | `"127.0.0.1"` | Address to listen on. Only this machine can connect. Any other address without a `token` logs a warning. |
| `port` | `8000` | `0` picks a free port; `ready` learns which. |
| `token` | `None` | When set, every request needs `Authorization: Bearer <token>`. |
| `proxy` | `None` | Proxy for every session that does not name its own: one proxy, a list of proxies, or a `ProxyPool`. A list becomes one pool shared by all sessions. |
| `session_idle` | `600` | Seconds after which a named session that nobody used is closed. |
| `max_sessions` | `100` | Named sessions open at the same time. |
| `warm` | `False` | Start Chromium before accepting requests instead of with the first one. |
| `max_pages` | `None` | Tabs loading at the same time, as `leanpage.configure(max_pages=...)`. `None` keeps the configured value: `LEANPAGE_MAX_PAGES`, or the CPU count between 2 and 8, fewer in a container with a CPU quota or a memory limit. |
| `ready` | `None` | Called as `ready(host, port)` once requests are accepted. An asyncio or `concurrent.futures` Future gets `(host, port)` as its result instead; an Event is set. |
| any other | | Session options for every session: `mode`, `timeout`, `retry`, `headers`, `privacy`, `locale`, `rate_limit`, ... See [sessions.md](sessions.md). Invalid ones raise before the port is opened. A `rate_limit` is one budget for the whole server, not one per session. |

Chromium starts with the first request (or at start with `warm=True`) and keeps running until
the server stops, also between requests.

## Endpoints

| Method and path | Answer |
| --- | --- |
| `POST /fetch` | One page load. JSON in, JSON out. |
| `POST /batch` | Many page loads. JSON Lines out, in the order the pages finish. |
| `DELETE /sessions/<name>` | Closes a named session now. |
| `GET /health` | `{"ok": true, "version": "..."}` |
| `GET /metrics` | Prometheus text format. See [Metrics](#metrics). |
| `POST /v2/scrape`, `POST /v2/batch/scrape`, `POST /v2/crawl`, `POST /v2/map`, ... | Firecrawl's API. See [Firecrawl-compatible endpoints](#firecrawl-compatible-endpoints). |

`GET` endpoints also answer `HEAD`. Connections are kept alive between requests.

### POST /fetch

The body is a JSON object. `url` is required; everything else is optional.

| Field | Meaning |
| --- | --- |
| `url` | The address to load. |
| `method` | `"GET"` (default), `"POST"`, ... |
| `session` | A name. Calls with the same name share one session: its cookies, cache and proxy. See [Sessions](#sessions). |
| `proxy` | A proxy, or a list of proxies, for a new session. Without it the server's `proxy` is used. |
| `text` | `false` leaves the page out of the answer: no `text`, no `content_base64`. Default `true`. |
| `markdown` | `true` adds `markdown`, the page's main content as Markdown. An object of options sets how: `main` (`true`, `false` or `"auto"`), `max_chars`, `chunks`, `query`, `references`, `include`, `exclude`, and for a PDF `pdf_pages` and `pdf_bytes`; see [parsing.md](parsing.md). A PDF gives its text in raw and http mode, with `leanpage[pdf]` on the server. |
| `links`, `meta`, `json_ld` | `true` adds the page's links, its metadata and its JSON-LD, as `response.links()`, `response.meta` and `response.json_ld()` give them. |
| any other | A request option, given to `AsyncSession.request` as it is: `headers`, `params`, `data`, `json`, `cookies`, `timeout`, `proxy_timeout`, `mode`, `wait_until`, `wait_for`, `evaluate`, `screenshot`, `pdf`, `viewport`, `block_resources`, `block_urls`, `fresh`, `allow_redirects`, `retry`, `verify`, `extract`, `capture`. See [sessions.md](sessions.md) and [capture.md](capture.md). An unknown option is an error, not ignored. |

```bash
curl -s 127.0.0.1:8000/fetch \
  -H "Authorization: Bearer change-me" \
  -d '{"url": "https://example.com", "wait_for": "h1", "evaluate": "document.title"}'
```

```python
import requests     # any HTTP client works

answer = requests.post(
    "http://127.0.0.1:8000/fetch",
    json={"url": "https://example.com", "headers": {"Accept-Language": "de-DE"}},
    headers={"Authorization": "Bearer change-me"},
    timeout=120,
).json()
print(answer["status"], answer["title"], len(answer["text"]))
```

The answer:

```json
{
  "status": 200,
  "reason": "OK",
  "url": "https://example.com/",
  "title": "Example Domain",
  "elapsed": 0.412,
  "attempts": 1,
  "proxy": null,
  "complete": true,
  "mode": "fast",
  "headers": {"content-type": "text/html; charset=UTF-8", "...": "..."},
  "history": [],
  "result": "Example Domain",
  "data": null,
  "captured": [],
  "text": "<!DOCTYPE html><html>..."
}
```

| Field | Meaning |
| --- | --- |
| `status`, `reason` | Status code and reason phrase of the final document. |
| `url` | The final address, after redirects. |
| `title` | The document's `<title>`, or `null`. |
| `elapsed` | Seconds the attempt took, without waiting for a free tab. |
| `attempts` | Attempts made; above 1 after retries. |
| `proxy` | `user@host:port` of the proxy that served it, or `null`. Never the password. |
| `complete` | `false` when the document arrived but the page did not finish in time. |
| `mode` | `fast`, `full`, `raw` or `status`. |
| `headers` | Response headers, names in lower case. |
| `history` | The redirects that led here, oldest first: `[{"url": ..., "status": 302}]`. |
| `result` | The value of `evaluate`, or `null`. |
| `data`, `captured` | What `extract` found and what `capture` caught, when those options are given. |
| `text` | The page: in fast and full mode the document after its scripts ran; in raw mode the body as sent; in status mode empty. |
| `content_base64` | Instead of `text`, in raw mode, when the body is not text (an image, a PDF). |
| `screenshot`, `pdf` | Base64 PNG and PDF, when asked for. |
| `markdown`, `links`, `meta`, `json_ld` | When asked for. |

The HTTP status of the answer is 200 whenever the page answered, whatever its own status was:
a 404 page is `{"status": 404, ...}` with HTTP 200.

```bash
curl -s 127.0.0.1:8000/fetch -d '{"url": "https://example.com/post", "text": false,
  "markdown": {"max_chars": 8000, "main": "auto"}, "links": true, "meta": true}'
```

The page is converted in a thread of its own, so that a large page does not hold up the
traffic of the other tabs. A wrong option is answered with 400 before the page is loaded.

### POST /batch

```json
{
  "urls": ["https://example.com/a", "https://example.com/b"],
  "options": {"mode": "raw", "timeout": 20},
  "concurrency": 8,
  "session": "crawler"
}
```

| Field | Meaning |
| --- | --- |
| `urls` | The addresses to load. |
| `options` | Request options for every address, as for `/fetch`, including `method`, `text`, `markdown`, `links`, `meta` and `json_ld`. |
| `concurrency` | Pages loading at once for this batch, 1 to 64. Default 8. `max_pages` still bounds the whole process. |
| `session`, `proxy` | As for `/fetch`. Without `session` the batch gets one new session of its own, closed at the end. |

The answer is JSON Lines (`application/x-ndjson`), one line per address, sent as each page
finishes. A line holds `index`, the position of its address in `urls`, and the same fields as
a `/fetch` answer. A line for an address that failed holds `index`, `url` as given, and
`error`:

```
{"index":1,"status":200,"reason":"OK","url":"https://example.com/b","title":null,...}
{"index":0,"url":"https://example.com/a","error":{"type":"RequestTimeout","message":"No document from https://example.com/a within 20 s: no answer had come from the site"}}
```

Match lines to addresses by `index`: in a line with a page, `url` is the final address after
redirects. Invalid `options` are answered with a single 400 before any page is loaded.

```bash
curl -sN 127.0.0.1:8000/batch -d '{"urls": ["https://example.com", "https://example.org"]}'
```

```python
import json
import requests

with requests.post(
    "http://127.0.0.1:8000/batch",
    json={"urls": urls, "options": {"text": False}, "concurrency": 4},
    stream=True,
) as reply:
    for line in reply.iter_lines():
        item = json.loads(line)
        print(item["index"], item.get("status"), item.get("error"))
```

A client that disconnects stops its batch, and a `/fetch` client that disconnects stops its
page load, so that the tab is free for others.

### DELETE /sessions/name

```bash
curl -s -X DELETE 127.0.0.1:8000/sessions/crawler
```

Answers `{"closed": "crawler"}`, or 404 when there is no such session. Requests still running
in that session end with an error.

### GET /health

`{"ok": true, "version": ...}` with the leanpage version. It does not start or check Chromium.

## Firecrawl-compatible endpoints

The server also answers Firecrawl's v2 scrape, crawl and map calls, with Firecrawl's request
and response bodies. Tools and SDKs written for Firecrawl work with leanpage by pointing their
API URL at the server; the API key is the server's token, or anything when it has none.

```python
from firecrawl import Firecrawl

app = Firecrawl(api_key="change-me", api_url="http://127.0.0.1:8000")
page = app.scrape("https://example.com", formats=["markdown", "links"])
pages = app.batch_scrape(["https://example.com/a", "https://example.com/b"])
job = app.crawl("https://example.com/docs/", limit=50)
links = app.map("https://example.com").links
```

| Method and path | Answer |
| --- | --- |
| `POST /v2/scrape` | `{"success": true, "data": {"markdown": ..., "metadata": {...}}}` |
| `POST /v2/batch/scrape` | `{"success": true, "id": ..., "url": ...}`: the pages load in the background. |
| `GET /v2/batch/scrape/<id>` | As for a crawl, below. |
| `GET /v2/batch/scrape/<id>/errors`, `DELETE /v2/batch/scrape/<id>` | As for a crawl. |
| `POST /v2/crawl` | `{"success": true, "id": ..., "url": ...}`: the crawl runs in the background. |
| `GET /v2/crawl/<id>` | `{"success": true, "status": "scraping", "completed": 3, "total": 4, "next": ..., "data": [...], ...}`; `status` becomes `completed`, `failed` or `cancelled`. |
| `GET /v2/crawl/<id>/errors` | `{"errors": [{"id", "timestamp", "url", "error"}], "robotsBlocked": []}` |
| `DELETE /v2/crawl/<id>` | Stops the crawl: `{"success": true, "status": "cancelled"}` |
| `POST /v2/map` | `{"success": true, "links": [{"url": ...}, ...]}` |

**Scrape** (and a crawl's `scrapeOptions`, and a batch scrape's body):

| Field | |
| --- | --- |
| `url` | Required. |
| `formats` | `markdown` (the default), `html`, `rawHtml`, `links`, `images`, `screenshot` (also `{"type": "screenshot", "fullPage": true}` and `screenshot@fullPage`). `html` and `rawHtml` are both the document as the browser has it, not cleaned; `images` are the addresses of the page's images (`<img>` `src`, `data-src` and `srcset`, `<source srcset>`, the Open Graph and Twitter image), absolute and each once; a screenshot is a `data:image/png;base64,...` address, or JPEG with `{"type": "screenshot", "quality": 70}`. Other formats, such as `json`, `summary` or `changeTracking`, need Firecrawl's own services and are refused with 400. |
| `onlyMainContent` | Default `true`: Markdown of the main content only, as `response.markdown(main=True)`. |
| `includeTags`, `excludeTags` | Selectors of what the Markdown keeps, or leaves out, as `markdown(include=..., exclude=...)`: a tag, `.class`, `#id`, `[attr]`, `[attr=value]` and combinations such as `div.note` ([parsing.md](parsing.md)). They do not change `html`. |
| `waitFor` | Milliseconds to wait once the page is ready, before it is read. |
| `timeout` | Milliseconds for the page load. |
| `headers`, `skipTlsVerification` | As in Firecrawl. |
| `mobile` | `true`: Chrome on an Android phone, as the session option `mobile=True`. |
| `blockAds` | Default `true`, as in Firecrawl: cookie-consent banners are left out (`block_consent=True`), as trackers and ads already are in fast mode. |
| `location` | `{"country": "DE", "languages": ["de-DE"]}`: pages report the country's timezone and the first language (without `languages`, the country's own), as the session options `timezone=` and `locale=`. Some 60 common countries are known; for another, only `languages` counts. Requests still leave from the server, or its proxy: choose a proxy in that country for the address. |
| `actions` | Done on the page before it is read; see below. |
| `maxAge`, `storeInCache` | See [the cache](#the-cache-maxage) below. |
| `leanpage` | leanpage's own request options, such as `{"mode": "raw"}` or `{"wait_for": ".price"}`. |

Other fields (`proxy`, `parsers`, ...) are accepted and ignored. `metadata` holds
`title`, `description`, `language`, `robots`, Open Graph properties (`ogTitle`, `ogImage`,
...), Twitter properties (`twitter:card`), `sourceURL`, `url` (after redirects), `statusCode`
and `contentType`. A page that answered 404 is a document with `statusCode` 404, as in
Firecrawl. Pages load in the server's mode (`--mode`) with its proxy and session options, in a
new session per call. A PDF gives its text as `markdown`, page by page, when the server has
`leanpage[pdf]`; a PDF that a browser mode showed is loaded again in raw mode for its bytes.

**Actions** run on a live page (`session.open()`), in order, after the page has loaded and
`waitFor` has passed; then the page is read as it is. Firecrawl's actions:

| Action | Fields | Does |
| --- | --- | --- |
| `wait` | `milliseconds`, or `selector` | Waits that long, or until the selector matches. |
| `click` | `selector`, `all` | Clicks the first match once it is visible; with `all`, every match. |
| `write` | `text` | Types the text, key by key, into what has the focus (click a field first). |
| `press` | `key` | Presses a key: `Enter`, `Tab`, `ArrowDown`, `Control+a`, ... |
| `scroll` | `direction` (`down`, `up`), `selector` | Scrolls the window, or the element, by its height. |
| `screenshot` | `fullPage` | A PNG, into `actions.screenshots`. |
| `scrape` | | The address and HTML at that moment, into `actions.scrapes`. |
| `executeJavascript` | `script` | Runs the script in the page; its value (a promise is awaited) and its JavaScript type go into `actions.javascriptReturns` as `{"type", "value"}`. |
| `pdf` | `format` (`A0` to `A6`, `Letter`, `Legal`, `Tabloid`, `Ledger`), `landscape`, `scale` | The page as a PDF, into `actions.pdfs`. |

```json
{"url": "https://shop.example/search", "formats": ["markdown"], "actions": [
  {"type": "click", "selector": "#q"}, {"type": "write", "text": "pears"},
  {"type": "press", "key": "Enter"}, {"type": "wait", "selector": ".result"}]}
```

The document then has `actions: {"screenshots": [...], "scrapes": [...], "javascriptReturns":
[...], "pdfs": [...]}`, in the order of the actions. Screenshots and PDFs are `data:` addresses
(`data:image/png;base64,...`, `data:application/pdf;base64,...`) rather than links to
Firecrawl's storage. At most 50 actions; an action that fails (a selector that does not appear
within the scrape's `timeout`, a script that throws, an unknown key) answers 400 with the code
`ACTION_FAILED` and says which. With actions, `leanpage` takes `wait_until`, `wait_for` and
`block_resources` only. Crawls refuse actions. A screenshot action's `quality` and `viewport`
are not used yet.

#### The cache: maxAge

A scrape (or a batch scrape) with `maxAge` (milliseconds) is answered from the server's memory
when the same address was scraped with the same options no longer ago than that; its
`metadata` then has `cacheState: "hit"` and `cachedAt`, and otherwise `cacheState: "miss"`.
Without `maxAge`, or with 0, nothing is looked up or kept, as before. Only answers of 2xx
status are kept, `storeInCache: false` keeps none, and scrapes with actions never use it. The
cache holds at most 1000 pages and about 64 MB, the least recently used going first, none
longer than a week (`maxAge` is cut to a week, as Firecrawl does). It lives as long as the
server.

**Batch scrape:** `urls` (at most 10000), the scrape fields above for every address,
`maxConcurrency` (1 to 64, default 8: pages loading at once for this batch) and
`ignoreInvalidURLs`: without it an address that is not http(s) refuses the whole batch with
400; with it such addresses are left out and listed in the answer's `invalidURLs`. Every
address is scraped as `/v2/scrape` would, in one session for the batch, actions included.
`webhook` is refused. `total` is the number of addresses, `completed` those that loaded;
the others are in `/errors`.

**Crawl:** `url`, `limit` (default 1000, at most 10000), `maxDiscoveryDepth`, `includePaths`
and `excludePaths` (regular expressions on the path, or on the whole address with
`regexOnFullURL`), `crawlEntireDomain` (default `false`: only addresses under the start
address are followed, as Firecrawl does), `allowSubdomains`, `allowExternalLinks`,
`ignoreRobotsTxt` (robots.txt is kept by default, as Firecrawl does), `maxConcurrency` and
`scrapeOptions`. `prompt` and `webhook` are refused; `sitemap`, `delay` and
`ignoreQueryParameters` are ignored.

**Jobs** (crawls and batch scrapes together): at most 10 run at once. A finished page is
written to a temporary file of its job, not kept in memory, in leanpage's temporary directory
(`LEANPAGE_TEMP_DIR`, else the system's); on Linux it has no name and goes with the process.
The file is removed an hour after the job ended, when the job's pages are gone, and when the
server stops. A status answer holds the pages from `skip` on (a query parameter, default 0),
at most `limit` of them (another, default all) and about 10 MB (one page at least), as
Firecrawl pages them; `next` is the address of the rest: `.../v2/crawl/<id>?skip=40`. While a
job runs, `next` is always given, and an answer without new pages repeats it. Once the job has
ended and every page was in an answer, `next` is `null`. Firecrawl's SDKs follow `next` by
themselves.

**Map:** loads the address in raw mode and lists the links of that page and of the site's
`sitemap.xml` (and the sitemaps it lists), on the same host and, with `includeSubdomains`
(the default), its subdomains. `search` puts the addresses that contain it first; `limit`
(default 5000), `sitemap` (`include`, `skip`, `only`), `ignoreQueryParameters` (default
`true`) and `timeout` work as in Firecrawl. Titles are known only for the address itself.

Errors of these endpoints have Firecrawl's shape, `{"success": false, "error": "...", "code":
"..."}`: 400 for what leanpage does not support, a wrong field or a failed action, 404 for an
unknown crawl or batch scrape, 408 when the page did not arrive in time, 429 when 10 jobs are
running, 502 when it could not be loaded. A token, a malformed body and an unknown path are
answered as for the other endpoints.

## Sessions

- A call without `session` gets a new session that is closed afterwards. Two such calls never
  see each other's cookies. It costs a new browser context and a new tab each time.
- Calls with the same `session` name share one session: its cookies, cache, and proxy. They are
  also faster, because a tab is kept for the session's next request (see
  [speed.md](speed.md)). Use a name for a login followed by more pages, or for a crawl of one
  site.
- A named session is created by the first call that names it, with that call's `proxy` (or the
  server's). A later call that gives a different `proxy` gets 409; leave `proxy` out after the
  first call, or close the session first.
- A named session that nobody used for `session_idle` seconds is closed, with its cookies. A
  session in use is never closed for being idle.
- At most `max_sessions` named sessions are open. One more is refused with 503
  `TooManySessions`; close one with `DELETE /sessions/<name>` or wait until one expires.
- Session options such as `privacy`, `locale`, `rate_limit` or `cookies` are given to the
  server when it starts and apply to every session. Per call there are request options only.

## Errors

Every error is JSON:

```json
{"error": {"type": "RequestTimeout", "message": "No document from https://example.com/ within 30 s: no answer had come from the site"}}
```

| HTTP status | `type` | When |
| --- | --- | --- |
| 400 | `BadRequest`, `TypeError`, `ValueError`, `JavaScriptError` | Malformed JSON or HTTP, a missing `url`, an unknown request option, an invalid value, a script given to `evaluate` that threw. |
| 401 | `Unauthorized` | A token is set and the request did not bring it. |
| 404 | `NotFound` | No such endpoint, or no such session to close. |
| 405 | `MethodNotAllowed` | Wrong method; the `Allow` header names the right one. |
| 409 | `Conflict` | A named session exists with another proxy. |
| 413 | `PayloadTooLarge` | The body is larger than 1 MB. |
| 431 | `HeadersTooLarge` | The request line and headers are larger than 32 KiB, or more than 100 headers. |
| 502 | `NavigationError`, `ProxyError` | The page could not be loaded: DNS, TLS, connection, or the proxy failed. |
| 503 | `TooManySessions` | `max_sessions` named sessions are open. |
| 504 | `RequestTimeout` | No document arrived within the timeout. |
| 500 | the exception's name | Anything else, such as Chromium failing to start. It is also logged. |

## Security

- **It listens on 127.0.0.1** unless told otherwise. On any other address, run it with a token;
  without one it logs a warning at start.
- **A token** makes every endpoint, `/health` and `/metrics` included, answer 401 without
  `Authorization: Bearer <token>`. The token is compared in constant time.
- **Anyone who can call it can make the browser visit any address** the machine can reach,
  including services inside your network, through your proxies. Keep it on loopback, or behind
  the token and a firewall.
- **No TLS.** To expose it beyond the machine, put a reverse proxy with TLS (nginx, Caddy) in
  front of it; the token is otherwise readable on the network.
- **Limits**: request bodies up to 1 MB, request heads up to 32 KiB and 100 headers. A client
  gets 15 seconds to send a request head, 30 to send its body and 60 to read an answer;
  idle connections are closed after 15 seconds. Every connection is served on its own, so a
  slow client does not hold up others.
- **Passwords are never echoed.** Answers, errors, metrics and logs show proxies as
  `user@host:port`. Error messages have proxy passwords and any `user:password@` in an
  address replaced by `***`.

## Metrics

`GET /metrics` answers Prometheus' text format 0.0.4. All names start with `leanpage_`.

```yaml
# prometheus.yml
scrape_configs:
  - job_name: leanpage
    static_configs:
      - targets: ["127.0.0.1:8000"]
    authorization:
      credentials: change-me
```

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `leanpage_info` | gauge | `version` | Always 1. |
| `leanpage_browser_running` | gauge | `browser` | 1 while Chromium runs. |
| `leanpage_browser_sessions` | gauge | `browser` | Sessions using the browser, including the server's own. |
| `leanpage_browser_open_tabs` | gauge | `browser` | Tabs loading a page or being emptied. |
| `leanpage_browser_idle_tabs` | gauge | `browser` | Emptied tabs waiting for their session's next request. |
| `leanpage_browser_queued_requests` | gauge | `browser` | Requests waiting for a free tab. |
| `leanpage_browser_max_pages` | gauge | `browser` | Tabs allowed at the same time. |
| `leanpage_browser_pages_loaded_total` | counter | `browser` | Page loads started. |
| `leanpage_browser_starts_total` | counter | `browser` | Chromium starts; above 1 after a crash. |
| `leanpage_server_running` | gauge | | Servers running in the process. |
| `leanpage_server_connections` | gauge | | Open client connections. |
| `leanpage_server_in_flight_requests` | gauge | | Requests being answered. |
| `leanpage_server_named_sessions` | gauge | | Named sessions open. |
| `leanpage_server_requests_total` | counter | `endpoint`, `code` | Requests answered, by endpoint (`fetch`, `batch`, `sessions`, `health`, `metrics`, Firecrawl's `scrape`, `batch_scrape`, `crawl` and `map`, `other`) and HTTP status. 499 counts clients that left before the answer. |
| `leanpage_server_request_duration_seconds` | histogram | `endpoint` | Time from a request's arrival to the end of its answer. |
| `leanpage_server_pages_total` | counter | `outcome` | Page loads for `/fetch` and `/batch`: `ok`, `timeout`, `navigation_error`, `proxy_error`, `script_error`, `bad_request`, `error`. |
| `leanpage_proxy_pool_size` | gauge | `pool` | Proxies in a pool. |
| `leanpage_proxy_pool_available` | gauge | `pool` | Proxies of a pool that are not resting. |
| `leanpage_proxy_requests_total` | counter | `pool`, `proxy` | Outcomes recorded for a proxy. |
| `leanpage_proxy_successes_total` | counter | `pool`, `proxy` | Accepted answers. |
| `leanpage_proxy_failures_total` | counter | `pool`, `proxy` | Errors, time-outs, and 403, 407 and 429 answers. |
| `leanpage_proxy_failures_in_a_row` | gauge | `pool`, `proxy` | Failures since its last success. |
| `leanpage_proxy_resting` | gauge | `pool`, `proxy` | 1 while it rests. |
| `leanpage_proxy_resting_seconds` | gauge | `pool`, `proxy` | Seconds until it is used again. |
| `leanpage_proxy_response_seconds` | gauge | `pool`, `proxy` | Moving average of its response time. |
| `leanpage_proxy_answers_total` | counter | `pool`, `proxy`, `code` | Answers with status `403`, `429` and `5xx`. |

The `server` metrics appear while a server runs. The `proxy` metrics cover every `ProxyPool`
that exists in the process; `pool` is the pool's `name` (default `pool1`, `pool2`, ...),
`proxy` is `user@host:port`. See [proxies.md](proxies.md#statistics-per-proxy).

The same text is available to your own service without the server:

```python
from leanpage.metrics import CONTENT_TYPE, metrics_text

body, content_type = metrics_text(), CONTENT_TYPE      # for your own /metrics route
```
