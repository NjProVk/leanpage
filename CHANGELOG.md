# Changelog

## 0.6.0

### Added

- `humanize=True`, for a session, an `AsyncBrowser`, one page or one call: input with a
  person's paths and timing. The mouse travels to an element along a slightly bent path,
  slow at both ends, and stops on a spot around its middle; buttons and keys stay down for a
  moment; typing has an uneven rhythm and clicks into the field first; elements are scrolled
  to with the wheel. Off by default, and without it input is as quick as before. See
  docs/pages.md.
- `get(url, humanize=True)` looks around a rendered page with the mouse and the wheel for one
  to three seconds before reading it; nothing is clicked or typed. Also
  `leanpage get --humanize`, and for `fetch` and `crawl`. See docs/sessions.md.
- `key_down()` and `key_up()` hold a key until it is let go: a held modifier goes with the
  clicks and keys that follow, and a held key pressed again repeats. `mouse_down()`,
  `mouse_up()` and `mouse_move()` do the same for mouse buttons, for drags.

### Changed

- `type()` presses Shift for capitals and symbols, as a keyboard does. Before, they arrived
  with the Shift flag set but without the Shift key.
- A mouse button that is down reports a pressure of 0.5, as a mouse does, instead of 0, and
  the mouse goes to whole pixels.

## 0.5.2

### Fixed

- Chrome for Testing, which `leanpage install` downloads, and Chromium apply a testing set of
  experiments that Chrome does not. Chrome for Testing 158 then sent a TLS extension no
  Chrome sends, so sites saw a fingerprint of its own, and `mode="http"` could not match it.
  Every Chromium leanpage starts now runs without that set (`--disable-field-trial-config`)
  and has the TLS fingerprint of the Chrome it is.
- `mode="http"` went through the proxies the environment names (`HTTPS_PROXY` and the
  like), which the browser ignores. It ignores them too now.

## 0.5.1

- The README opens with the comparison with Playwright, Selenium and Crawlee. The code is the
  same as in 0.5.0.

## 0.5.0

### Added

- `mode="http"`: the request the session's Chrome would send, sent without a tab by
  curl_cffi with Chrome's TLS and HTTP/2 handshakes. The headers are learnt from that Chrome
  on a local server, in its order and spelling, for an address typed in, a link, a form and a
  script's `fetch()`; cookies come from and go back to the session's browser context, with
  Chrome's SameSite, referrer, client hint and CORS preflight rules. `fetch_from=` sends a
  request as a page's script would. Needs `pip install "leanpage[http]"`. See
  docs/http-mode.md.
- `stop_when=".selector"`: a page is read as soon as the selector matches and the rest of its
  loading is stopped; without a match it is read as usual.
- `wait_until="settled"`: after the HTML is parsed, until no element or text changed for half
  a second. Also for `page.goto()` and `click(wait_navigation=True)`.
- `Response.transferred`, `session.stats()` and `max_bytes=` with `TrafficLimitExceeded`: the
  bytes each answer brought, per session, per mode and per proxy, and a budget.
  `ProxyStats.received`, a column in `ProxyPool.report()`, and `transferred` in the output of
  `leanpage fetch` and `leanpage serve`.
- `detect_blocks=True`, experimental and off by default: answers of Cloudflare, Akamai,
  DataDome, PerimeterX, Imperva, AWS WAF, Kasada, Vercel, Sucuri, Google's "unusual traffic"
  page, captcha pages and 429 are recognised (`Response.blocked`, `leanpage.blocks.detect`),
  retried like failures (`Retry.blocks`), and a pool's proxy rests for that site only
  (`ProxyStats.blocked`, `blocked_on`).
- `session.crawl()` and `leanpage crawl`: a site's links followed once each, within
  `max_pages`, `max_depth`, a scope and allow/deny patterns. robots.txt is kept only with
  `robots=True`.
- `StaticCache` and `static_cache=`: scripts, stylesheets, fonts and images that their server
  marks as never changing, shared by sessions from memory, per proxy and per site of the page.
- SOCKS proxies with a login (`socks5://user:password@...`), SOCKS4 and SOCKS4a. Chromium
  cannot log in to a SOCKS proxy or speak SOCKS4a: leanpage runs a small SOCKS5 relay on
  127.0.0.1 for them, which logs in and passes the bytes on. Sessions, the interactive
  `Browser` and its pools use it; http mode logs in itself.
- `dns=`: DNS servers of your own, plain (`"1.1.1.1"`, `"8.8.8.8:53"`) or DNS over HTTPS, for
  sessions and `Browser`, through the same relay. A name they do not know fails with
  `net::ERR_NAME_NOT_RESOLVED`.
- `session.start()` and `session.closed`, for a session used without `with`.
- `--stop-when`, `--wait-until settled` and `--mode http` on the command line.
- `benchmarks/compare.py` and a manual "Compare" workflow: leanpage against Playwright,
  Selenium and Crawlee on the same page and the same Chrome. See docs/comparison.md.

### Changed

- `json=` bodies are written as a page's script writes them with `JSON.stringify`:
  `{"k":1}` instead of `{"k": 1}`, and non-ASCII text as UTF-8 instead of `\u` escapes.
- `leanpage[full]` needs curl_cffi 0.17 or newer, whose Chrome profiles match current Chrome.
- The interactive `Browser`'s HTTP mode leaves names to a SOCKS5 proxy, as Chromium does
  (`socks5h`), instead of looking them up itself.

### Fixed

- Chrome 15x asks www.google.com, for every browser context, whether it may use AI Mode
  (`/async/folae`), and that request went through the session's proxy. It is switched off
  in every Chromium leanpage starts (`AimEnabled`, `AimServerRequestOnStartupEnabled`), as
  the search engine preconnection was in 0.4.0.
- A page loaded again by the same session (with `Cache-Control: max-age=0`), and any page
  request with headers of its own, sent its headers in alphabetical order, the order in which
  DevTools hands them over, with `Cookie` near the top. They now go out in Chrome's own order,
  cookies last.

## 0.4.1

### Added

- `AsyncBrowser(file_filter=...)`: a function, plain or async, that decides every `file://`
  request of every page and popup the browser opens or attaches. Refused requests fail with
  `AccessDenied`. It shares one `Fetch.enable` with the login of an authenticated proxy.
- `dialogs=None`, on a page or as `AsyncBrowser(dialogs=...)` for all of them: leanpage leaves
  `alert()`, `confirm()` and `prompt()` unanswered, and the caller answers
  `Page.javascriptDialogOpening` itself.

### Fixed

- The interactive `Browser` kept a connection to Chromium's default search engine
  (google.com) open through its proxy, as sessions did before 0.4.0. Every Chromium leanpage
  starts now switches it off, and `--disable-features` given in `args` is merged with
  leanpage's own instead of replacing it.

## 0.4.0

### Added

- `capture=`: the responses of a page's own requests that match a URL pattern, with their
  JSON parsed, in `response.captured`. `leanpage api URL` lists what a page fetches and how to
  read it directly.
- `mode="auto"`: a raw read, rendered only when the page's HTML is an app shell, asks for
  JavaScript or is a browser check; remembered per site section. `response.mode` says what
  was used.
- `session.stream(urls)` and `session.map(urls)`: many pages at once, from any iterable, with
  failures as results instead of exceptions; also on the blocking `Session`.
  `leanpage fetch urls.txt` writes one JSON line per address.
- Parsing: `extract=` with a small spec of fields (`response.data`), the same result whether it
  runs in the page or on raw HTML; `response.links()`, `meta`, `json_ld()`, `tables()` and
  `markdown()`, also on `Document`. `--extract` on the command line.
- `leanpage serve`: an HTTP API (`/fetch`, `/batch`, `/health`, `/metrics`) with named sessions,
  a token and Prometheus metrics.
- Proxy statistics: requests, failures, 403, 429 and 5xx answers, response time and the last
  error per proxy; `pool.report()`.
- `configure(browsers=N)`: several Chromes in one process, sessions spread over them.
- `configure(recycle_after=..., max_memory_mb=...)`: a Chrome is replaced after a number of
  pages or above a memory limit, at a quiet moment and with every session's cookies kept.
  `stats()` reports `memory_mb`, `recycles` and `pages_since_start`.
- `state="file.json"`: a session's cookies kept between runs; `save_state()`.
- `debug_dir=`: evidence (info.json, HTML, screenshot) of every failed or doubtful load.
- `dev_cache=`: GET responses kept on disk while a parser is written.
- Type hints for every request option (`RequestOptions`).

### Fixed

- Chromium kept a connection to its default search engine (google.com) open through the
  session proxies, with a ping every 27 seconds (`SearchEnginePreconnect2`, on by default in
  recent versions). It is switched off with the older `PreconnectToSearch`.
- Test servers no longer pick a port Chromium refuses to use.

## 0.3.1

### Fixed

- Windows: on a busy machine a closed session's temporary profile could stay on disk until
  the next start swept it, and Chrome processes could outlive the session for seconds.
  Three causes, all fixed:
  - Chrome is started suspended and resumed only once it is in the process job, so the
    helpers it starts first can no longer end up outside the job.
  - Closing waits on every process of the job until it has really ended and let go of its
    files; a process leaves the job's count before that. The processes are raised to high
    priority first, which halves how long a loaded machine takes to end them.
  - A file still held for a moment gets a few seconds more before removal gives up, also
    when the next start sweeps a profile a killed process left behind.

### Changed

- The README shows the install commands once, at the top.
- The PyPI page links to the repository.

## 0.3.0

### Added

- `session.open(url)`: a live page in the session's browser, with the session's cookies,
  proxy, User-Agent and headers. It takes one tab slot until it is closed.
- Pages (from sessions and from `Browser`) can `type`, `press` keys and combinations,
  `select` options, `check` and `uncheck`, `upload` files, `hover`, `focus`, `scroll`, and
  read `title`, `texts`, `count`, `attribute` and `value`. `click` takes `button` and `count`.
- Frames: `page.frame(selector | name= | url=)`, `frame.frame(...)` and `page.frames()`, with
  the same methods. Frames from other sites work too, also when Chromium runs them in a
  process of their own.
- Dialogs are answered: `page.dialogs = "accept" | "dismiss" | function`, and
  `page.last_dialog`. Before, an `alert()` stopped a `Browser` page for good.
- `response.title` and `Document.title`.
- Session privacy: `privacy=`, `fingerprint=`, `seed=`, `timezone=` and `locale=`.
  `timezone="auto"` takes the timezone of each proxy's address.
- `leanpage install`: downloads Chrome for Testing for Linux, Windows or macOS; sessions use
  it before the system's browser. `--with-deps` installs the libraries it needs on Debian
  and Ubuntu. A browser far behind current Chrome is named in a warning and by
  `leanpage doctor`.

### Changed

- Pages no longer show a server's empty device list: Chromium reports a camera, microphone
  and speakers, nameless, as a desktop does before it is allowed to use them.
- Chrome for Testing and other builds that call themselves only "Chromium" report Chrome's
  brand list for their version, in the order Chrome uses.
- The scripts of privacy profiles make the functions they replace answer `toString()` and
  `name` like the originals.
- `Document` imports selectolax only when CSS selectors are used, and blocking pages no
  longer need curl_cffi.

### Fixed

- Chromium before version ~130 reported an 800 by 600 screen, smaller than its 1366 by 768
  window. The screen is now set per tab, whatever the version.

## 0.2.1

### Added

- Python 3.10, the default on Ubuntu 22.04. On 3.10 leanpage also installs `exceptiongroup`;
  newer Pythons need nothing beyond `websockets`.

## 0.2.0

### Changed

- **`fast` is now the default mode**, for sessions, `leanpage.get()` and the command line.
  Pages are read at `DOMContentLoaded`, without stylesheets, images, fonts, media and
  trackers. For the previous behaviour pass `mode="full"` (`--mode full`). Content that a
  script adds after loading needs `wait_for`, or `mode="full"`.

### Added

- `mode="status"`: stops at the status line and headers and never downloads the body. On a
  20 MB response it took 9 ms against 350 ms in raw mode. `leanpage get --mode status` prints
  the status code.
- `allow_redirects=False`, for a session or a request, in every mode: a redirect is returned
  as it is, with its `location` header, and its target is never requested. Also accepted as
  `follow_redirects` (httpx). `--no-redirects` on the command line.
- `response.history`: the redirects that led to the page, each with status, address and
  headers.
- Names other clients use: `response.status`, `reason` (the server's phrase, or the standard
  one) and `reason_phrase`, `is_success`, `is_redirect`, `is_error`, `encoding`, `content_type`,
  `json(**options)`; `retries=` for `retry=`.
- `cookies=` on a session (plain names and values for every site, or records such as another
  session's `get_cookies()`) and on a request; `-b`/`--cookie` on the command line.
- `base_url=` on a session, for addresses without a scheme.

### Fixed

The first four were in 0.1.0 as well.

- Sites served only over http failed with `ERR_BLOCKED_BY_CLIENT`: sessions are incognito
  contexts, where Chromium's "balanced" HTTPS-First mode applies. An `http://` address is now
  fetched over http unless the site itself demands https.
- A later visit to a site with a service worker could be answered by that worker: status 0,
  no headers, the worker's content. Navigations now bypass service workers.
- A rendered request that reused a tab right after a heavy page could stall until its
  timeout (seen with github.com): the tab now counts as empty only once its blank page has
  loaded.
- An error while a request was paused in the browser held that request until its timeout;
  it now fails at once with the original error.
- Chromium's own HSTS upgrade is no longer reported as a redirect from the server: it is
  followed even with `allow_redirects=False` and left out of `history`.

### Faster

- Protocol events nobody listens for are dropped before they are parsed: on github.com about
  400 messages a page.

## 0.1.0

First release.

### Sessions

- `AsyncSession` and `Session`: a page load with the shape of an HTTP client call. One hidden
  Chromium per process, one isolated context per session, one short-lived tab per request.
- `leanpage.get()` and `leanpage.post()` for one-shot use.
- `Response` with `status_code`, `headers`, rendered `text`, `complete`, `attempts`, `proxy`,
  and optional `css()` selectors.
- Per-session authenticated proxies without interception of the page's subresources.
- `ProxyPool`: rotation, failure counting, rests with probation, shared between sessions.
- `Retry` with backoff, jitter and `Retry-After`; `RateLimit` per host.
- `evaluate`, `screenshot` and `pdf` options on a request; `viewport`.
- `configure()` and environment variables for process-wide settings; `stats()` for monitoring.
- Automatic restart of a Chromium that died, with one transparent repeat for a `GET` in flight.

### Speed

- Three modes per session or request: `full` (default), `fast` and `raw`.
  - `raw` stops a real Chromium navigation the moment the response body arrived: the server's
    bytes, with the session's cookies, proxy and TLS, in a few milliseconds.
  - `fast` runs the page's scripts but reads it at `DOMContentLoaded`, without stylesheets,
    images, fonts, media and the trackers in `leanpage.TRACKERS`.
- Tabs are reused: emptied after a request and kept `tab_ttl` seconds (3 by default) for the
  same session's next one. A rendered request on a tiny page went from 44 to 74 ms to about
  23 ms in the same run, a raw one from 35 to 64 ms to about 7 ms.
- `block_urls`: URL patterns that are never requested, in any mode.
- `fresh` (on by default): a page the session has loaded before is asked for again, as on a
  refresh, instead of being served from the browser's cache.
- `session.warm()` starts Chromium before the first request; the browser's own identity is
  read in the background instead of before the first page.
- Dialogs (`alert`, `confirm`, "leave this page?") are answered so that they cannot hold a tab.
- `stats()` reports `idle_tabs`; `configure(tab_ttl=...)` and `LEANPAGE_TAB_TTL`.
- `benchmarks/speed.py` compares the modes with a plain HTTP client.

### Cleanup

- A tab is emptied after its request and closed after `tab_ttl`; it is closed at once on a
  failure, a timeout or a cancellation, including a cancellation that arrives before
  Chromium has answered with the tab's id.
- Chromium and its profile are removed when the last session closes, at interpreter exit, and
  when an event loop ended with sessions still open.
- Linux watchdog: a killed Python (`SIGKILL`, `SIGTERM`, OOM killer) leaves neither processes
  nor a profile directory.
- Lock-based sweep of profiles whose owner died, on every start and with `leanpage sweep`.
- Chromium's crash handler keeps its database inside the profile and is stopped explicitly.
- Orphans inherited as PID 1 are collected, so containers without an init gather no defunct
  processes.

### Server

- `leanpage doctor`, `leanpage get`, `leanpage sweep`.
- `--no-sandbox` only where Chromium cannot start otherwise (root on Linux) or on request.
- Automatic switch away from a small `/dev/shm`.
- Startup failures quote Chromium's own log and suggest the fix.
- Dockerfile, an example systemd unit, a CI workflow.

### Interactive API

- `Browser`, `AsyncBrowser`, `BrowserPool`, `AsyncBrowserPool`, pages, plain-HTTP mode, privacy
  profiles and the Turnstile handler, behind the `full` extra. They share the launch and
  cleanup machinery above.
