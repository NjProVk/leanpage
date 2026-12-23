# Changelog

## Unreleased

### Added

- `proxy_timeout`, an option of a session and of a request: the seconds a proxy has to be
  connected to, to take its login and to answer `CONNECT` or a SOCKS request, all together.
  When they are over the request ends with `ProxyError`, which is retried and counts against
  the proxy in a pool like any other; a page behind a proxy that answered in time keeps the
  whole `timeout`. Before, a proxy that took the connection and said nothing held the request
  until its `timeout`, or for 15 seconds. Of `timeout=(connect, read)`, as requests and
  curl_cffi take it, the sum is one budget as before, and the first number is now this limit.
  leanpage's relay keeps it, so a session with `proxy_timeout` sends HTTP and SOCKS proxies
  without a login through the relay as well (on Windows and macOS with
  `configure(proxy_relay=True)`). It does nothing for `https://` proxies, nor for an HTTP
  proxy that has taken the connection for an `http://` page; in http mode it is curl's limit
  for a connection, the site's TLS handshake included. On a checker on loopback with 7.5% of
  its proxies silent (docs/scaling.md), 30 checks in flight, `timeout=10`: with proxies that
  answer after half a second 13.7 to 13.8 checks with a page a second before, 19.4 and 19.5
  with 3 seconds; after 50 ms 22.2 and 23.4 before, 29.6 and 31.5 with 5 seconds, 31.3 and
  35.8 with 3. With 1% silent, 50 ms away, no gain: 36.0 and 36.0 before, 36.6 and 34.6 with 3.
- `geo` takes a function of the proxy (a `leanpage.proxy.Proxy`, None for a direct
  connection) that gives its place, a dict with `timezone`, `country` and `latitude` and
  `longitude`, from a database of your own (GeoLite2 City, DB-IP's City Lite through the
  optional `maxminddb`; a recipe in docs/sessions.md). None, or an answer without a timezone,
  leaves it to the services. A plain function runs in a thread, a coroutine function is
  awaited, for 5 seconds at most, as a service is; answers are kept as the services' are. It holds only for proxies that send from
  their own address, not for gateways and residential proxies. On the checker of
  docs/scaling.md, 150 ms from its proxy, over HTTP/2: with 4 checks in flight the median
  check went from 1.42 to 1.08 s, 2.8 to 3.7 checks a second, 164 to 145 ms of CPU each (a
  tunnel and a TLS handshake fewer); with 30 in flight 13.6 and 13.4 checks a second with
  the services, 14.5 and 14.3 with a function; with 8 tabs, where they were the limit, 8.0
  and 8.3.
- `response.timings` has `place`, the seconds a request waited for its proxy's place
  (`timezone`, `locale` or `geo` set to `"auto"`), and `context`, those it took to get its
  browser context. `tab` no longer counts the wait for the place.
- `html=False` (a request option, and `Session(html=False)` for every request): a page in
  fast or full mode comes back without its HTML. Status, url, headers, `title`, `extract`,
  `evaluate` and `detect_blocks` are read inside the page; `detect_blocks` gives the same
  verdicts, the page looking for the same marks in the start of its own HTML. Reading a
  loaded 0.83 MB page shaped like a search result took 12.3 and 11.5 ms (6.5 to 7 ms of the
  renderer's CPU, 1.1 to 1.3 ms of Python's) with its HTML, 0.5 ms without, 3.5 and 3.7 ms
  with `detect_blocks`. A whole check of that page gained 1.3 and 1.9 ms of Python's CPU in
  two runs; the page itself costs 160 to 170 ms of the renderer's CPU, and the latency did not
  move beyond the noise. With `stop_when` as well, no further gain there (that page has no
  files to stop). `response.text` is empty.
- `configure(imageless=True)` (or `LEANPAGE_IMAGELESS=1`): a session whose first request is
  in fast mode, which blocks images and web fonts anyway, gets a browser where pages never
  request them, instead of stopping each one in Fetch with a pause and a round trip, about
  1 ms of CPU each. On a page with 30 images a check took 21% less CPU. What a page sees
  differs: such an image stays incomplete, with no load or error event. A session that
  needs images later (full mode, a screenshot, a PDF, `visible`, `scroll`, `open()`) moves
  once to an ordinary browser, its cookies carried over: a second browser. Off by default.
- `LEANPAGE_EXPERIMENTAL_SPREAD=1` (or `configure(experimental_spread=True)`):
  `browsers="auto"`, `linger=5` and `imageless` become the defaults, for a proxy checker that
  opens a session per proxy. Experimental, off by default. On the checker of
  docs/scaling.md, 30 checks at once: 10.6 and 13.6 checks a second with the defaults in two
  runs, 26.3 and 32.4 with it.

### Changed

- `RequestTimeout` for a page that never came says what was still waited for (a tab, the
  proxy's tunnel, an answer or the rest of it): "No document from https://example.com/ within
  30 s: no answer had come from the site".
- The relay gives a proxy one limit, 15 seconds unless `proxy_timeout` says otherwise, for the
  connection to it and its answer together; for a tunnel that was not opened ahead it was 15
  for each. With `timezone`, `locale` or `geo` set to `"auto"`, a refusal of the tunnel that
  comes while the proxy's place is looked up ends the request at once; before, the lookup was
  waited for.
- The relay opens the tunnel to a new context's first page earlier: beside the proxy's place
  lookup when a tab is free, and, when the request waits for a tab, about a second before
  its turn, judged by how fast tabs came free lately; before, only once the request had its
  tab. With 8 tabs and 30 checks in flight 150 ms from the proxy, where the place is looked up
  before the tab: over HTTP/2 7.1, 7.3 and 7.1 checks a second before, 7.6, 8.3 and 8.3 after,
  the median check 3.91, 3.84 and 3.92 s before, 3.58, 3.32 and 3.27 s after, the navigation
  548, 550 and 542 ms before, 328, 321 and 319 ms after; over HTTP/1.1 5.9 and 5.9 before,
  5.7 and 6.2 after. With tabs to spare, where the tunnel already opened beside the lookup,
  no difference (HTTP/2: 13.7 and 13.7 before, 14.6 and 12.8 after). No tunnel was left
  unused: 2.00 tunnels a check over HTTP/2 before and after.
- On Linux an HTTP proxy with a login goes through leanpage's relay
  (`configure(proxy_relay=...)`, `LEANPAGE_PROXY_RELAY`; off by default on Windows and
  macOS, where the relay cannot tell whose a connection is). The login goes with every
  request, where Chromium puts it after a 407, so the proxy never has to ask: Chromium itself
  sends it only once asked, a round trip more for every new context, two when the proxy
  closes the connection as it asks. While the context and its tab are made, the relay
  connects to the proxy and asks for the tunnel to the first https page; a proxy that cannot
  be reached, refuses the login or refuses the tunnel then ends the request with
  `ProxyError` before the page loads, and the context goes: the page waits for the tunnel's
  answer, which Chromium would wait for as well. The proxy sees the same
  `CONNECT` as Chromium's second one, with the page's User-Agent instead of Chromium's, which
  names a headless browser; an `http://` page stays a request in absolute form; a proxy that
  wants Digest or NTLM is answered by Chromium through the relay. A checker with its proxy
  150 ms away, 30 checks in flight (two rounds, keeping and closing the connection after the
  407): 9.8, 9.3, 9.1 and 8.5 checks a second before, 10.7, 10.6, 10.4 and 9.9 after; the
  median check 2.99, 3.17, 3.23 and 3.45 s before, 2.72, 2.76, 2.78 and 2.85 s after (another
  run of 90 checks: 8.8 and 10.8 a second, 3.29 and 2.68 s). 50 ms away, where one browser's
  core was the limit: 14.2, 14.6, 14.3 and 13.5 before, 14.9, 15.2, 14.6 and 14.6 after. With
  four checks in flight, 150 ms away, the navigation took 1217 ms before, 1079 ms with the
  login sent at once and 767 ms with the tunnel opened ahead too. A dead proxy without
  `timezone="auto"`: 135.9 and 131.9 ms of CPU and 1.19 and 1.25 s per check before, 6.1 and
  6.2 ms and 72 and 74 ms after; with it 13.7 ms before and 4.9 ms after. A refused login:
  95.3 and 96.9 ms, 1.17 and 1.35 s before; 74.0 and 73.5 ms, 0.97 and 1.04 s after. The relay
  costs Python CPU: 3 to 5 ms more a check (12.2 to 14.5 ms against 7.8 to 9.6), about 3 ms
  once its tunnels were joined at the transports (11.5 and 11.7 ms), most of it for each
  connection: through it a 0.83 MB page cost 2.1 ms more. Those runs used a stand-in site
  whose certificate Chromium did not trust: it gave up every first TLS handshake and made
  a new tunnel for a second one, which also used up the tunnel opened ahead. With the
  certificate trusted, as a real site's is, 30 in flight, 150 ms away, two rounds, keeping
  and closing the connection after the 407: over HTTP/1.1 11.4, 10.3, 10.4 and 9.6 checks a
  second before, 13.9, 13.8, 12.4 and 11.2 after, the median check 2.58, 2.89, 2.84 and
  3.08 s before, 2.11, 2.13, 2.41 and 2.76 s after; over HTTP/2 11.4, 11.0, 11.5 and 9.9
  before, 15.4, 14.1, 13.6 and 12.9 after, 2.56, 2.71, 2.60 and 2.99 s before, 1.89, 2.15,
  2.21 and 2.25 s after. The navigation took 818 to 1019 ms before and 361 to 407 ms after.
- The relay joins a tunnel's two connections at their transports: what one receives is
  written to the other as it arrives, with no task switch for each piece. On the checker
  above, 50 ms away, 13.0 and 13.4 ms of Python's CPU a check before, 11.7 and 11.5 after.
- A proxy's place, for `timezone`, `locale` and `geo` set to `"auto"`, is kept for 5 minutes
  (`LEANPAGE_PLACE_TTL`, in seconds; 0 asks every time) instead of for the life of the
  process, and a lookup that found no place for a minute: a gateway that moves to another
  exit address under one URL gets the new place. Sessions that ask about the same proxy at
  once share one lookup, which goes on when one of them is cancelled; before, each session
  asked on its own.
- Fewer DevTools commands per page. The first page of a context where nothing has loaded yet
  runs without the Network domain: no service worker can answer there, and the page's events
  for every request are not sent; addresses to block stop in Fetch, only when the page asks
  for one. Its `transferred` is then the page's own count (each file's body plus 300 bytes of
  headers, 0 for a file of another site that does not allow timing); a session with
  `max_bytes` or a static cache still counts exactly. No empty list of blocked addresses is
  sent, disposing a context closes its tabs without a command each, and `wait_for` reads the
  page in the same call. On the proxy checker of docs/scaling.md a check took 3 to 6.5% less
  CPU over three runs (about 138 to 132 ms).
- `timezone`, `locale` and `geo` set to `"auto"`: the location service is asked while the
  context and the tab are made, when free tabs outnumber the requests about to want one;
  otherwise first, as before. It is asked without the session's browser context, so the
  session's cookies are neither sent there nor set by it. With a service 300 ms away and 4
  checks at once, the median check went from 813 to 652 ms.
- `browsers="auto"` and `max_pages="auto"` measure the CPU on the cores this process may use
  (its affinity, as `taskset` or a container's cpuset sets it), not the whole machine;
  `browsers="auto"` also counts a cgroup's CPU quota.
- The relay asks the kernel whose a connection is (netlink sock_diag, on Linux) instead of
  reading all of /proc/net/tcp for every connection: about 20 microseconds a connection,
  where the table took 0.7 ms with 80 sockets on the machine, 3 ms with 2,100 and 10 ms with
  6,100. SOCKS logins, `dns=` and spare contexts go through the relay. Where netlink is not
  allowed, or the kernel does not find the socket, /proc/net/tcp answers as before.

### Fixed

- A proxy that wants a login when none was given ended a request in fast and full mode with
  `NavigationError: net::ERR_INVALID_AUTH_CREDENTIALS`, which is not retried and does not
  count against the proxy. It is a `ProxyError`, as in the other modes, and a `ProxyPool` goes
  on to the next proxy.
- `leanpage.get()` and `leanpage.post()` refused the session options `geo`, `geolocation` and
  `mobile` with `TypeError: Unknown request option(s)`.
- A raw or status read's tab, which has no window, kept running with its renderer process
  after its session closed: disposing a context closes only the tabs in a window. Such tabs
  are closed with their session again.
- spare_contexts made their tab with the Network domain on, which a fresh context does not
  need.
- A request still running when its session was closed (`asyncio.gather()` raises the first
  failure and leaves the others running, and `async with` then closes the session under
  them) went on. One that was making its browser context left it in the browser; one that
  waited to try again started a browser, which nobody stopped. Such a request now ends with
  `BrowserClosedError`, and what it had made goes with it.
- The relay logged a warning about a connection from "another user (uid 0)" when Chromium
  closed a connection before using it. And it took itself for a proxy of this machine that was
  down when the system had given it that proxy's port: it called itself until the process had
  no file left.
- With `expect_status` or `detect_blocks`, a page whose script went on to a 429 or another
  status not asked for (a check for robots that reloads itself, say) was waited for until the
  timeout. The answer now comes at once, as when it is the first one.
- `wait_for` matched in a page that replaced the first while that page was still arriving, and
  returned it without the rest. It now waits for the new page as `wait_until` says, as it does
  for the first.
- In a session that loads several pages, a page whose script goes elsewhere as its requests
  are cut off (to `/login`, `/error`) could have that taken for the next request: a `post()`
  went out as a GET, headers were not sent, the other page came back.
- A page that starts a download, or an address with nothing to show (a 204, `tg://`), as it is
  parsed was waited for until the timeout: Chromium parses such a page no further and never
  says that it is done. It has a little over a second now to go on to another page, as one
  does that tries an app's link before its web page; with `wait_for`, whatever comes next is
  looked at as before. Nor did its status and headers stay its own.
- A page whose connection broke off in the middle was waited for until the timeout, though
  Chromium says no more of it; now it is read as far as it came, `complete` False: at once when
  `wait_for` matches in it or none is given, else after two seconds.
- `transferred` and `max_bytes` left out some documents loaded in a tab used before, and on a
  busy machine `capture` some responses of such a page.
- `page.frame(url=...)` of the interactive browser never found a frame that had no address yet
  when it was first asked for, or that had moved to another process since, and waited until its
  timeout.
- After a crash of Chromium, a GET that waited for its proxy's place (`timezone`, `locale` or
  `geo` set to `"auto"`) was not repeated when another request had started the next browser
  already.
- A replacement of the browser (`recycle_after`, `max_memory_mb`) failed `mode="http"`
  requests under way whose answer set a cookie: they hold no tab, and it does not wait for
  them. The cookie goes to the new browser now.
- Long runs: `privacy` kept the profile of every closed session until the browser stopped; a
  session that goes through many proxies kept an HTTP client, and a relay where one is used,
  listening on its port, for each of them, and where its browser is replaced (`recycle_after`,
  `max_memory_mb`) their cookies as well; Chromium's log grew by a line for every failed TLS
  handshake.
- Raw and http mode decode a page as browsers do: one that says ISO-8859-1 is Windows-1252,
  GB2312 is GB18030; names that Python does not know (`x-sjis`, `x-cp1251`, `windows-949`)
  are known; an XML document, a feed say, names its encoding in its first line; a byte order
  mark weighs more than the header. `charset=undefined`, which some servers send, raised
  `UnicodeError`.
- A page whose site asks for a login (401 with `WWW-Authenticate`) failed in fast and full
  mode and on live pages with `NavigationError: net::ERR_INVALID_AUTH_CREDENTIALS`, unless
  the session used an HTTP proxy with a login: Chrome answers such a request itself and,
  with nobody to ask, gives up on the page. It now comes back as raw mode returns it:
  status 401 and the site's page, its cookies kept. Other pages cost nothing more in
  `get()`: the response stops in Fetch as every document's does, and is given back to
  Chrome as its own. A live page asks for such a page twice, as Chrome does once its login
  prompt is turned down, and from then on that page's documents stop at the response. A
  frame or a script's request that asks for a login still waits for one: in full mode a
  page with such a frame comes back incomplete at its timeout.

## 0.11.0

### Added

- `expect_status=200` (or several codes), per request or for a session: an answer with
  another status is read at its response, as raw mode reads it, and neither rendered nor
  waited for. A `wait_for` that only the real page satisfies no longer waits out the
  timeout on Google's 429 page or a proxy's error page.
- `configure(browsers="auto")` (or `LEANPAGE_BROWSERS=auto`): one browser, and more under
  load, up to half the cores and at most 4, while every browser has requests waiting for a
  tab or a busy process and the machine has CPU left.
- `configure(linger=N)`: a browser stays N seconds after its last session closed, so that
  the next session does not wait for a new Chromium. A proxy checker that opens a session per
  proxy no longer starts Chromium again between waves of checks.
- `configure(spare_contexts=N)`: contexts with a tab made ahead of time for sessions with a
  proxy, each used by one session only, its traffic through leanpage's relay. The relay now
  takes HTTP proxies too, and sends their login with the first request.
- On loopback, a checker with a session per proxy and 30 checks at once did 13 checks a
  second with the defaults, 34 with `browsers="auto", linger=5` and 39 with `browsers=4`.
  docs/scaling.md explains where the limit is.

### Changed

- `timezone`, `locale` and `geo` set to `"auto"` ask the location services all at once,
  5 seconds at most, the first answer winning, and without a tab where curl_cffi is
  installed; before, one after another, 10 seconds each, each taking a tab from
  `max_pages`. The answer is kept for the whole process, not one session. A proxy that
  refuses or cannot be reached fails the request at once. With two slow services of three,
  30 sessions through 30 proxies went from 4.2 to 10.4 a second.
- With `detect_blocks=True` a 429 is read at its response instead of being rendered and
  waited for.
- `max_pages="auto"` follows the CPU as well as the memory: with the CPU full for three
  seconds it takes tabs away, down to half the start, and it adds none while the CPU is
  nearly full or the browser process is the busy one, which more tabs cannot help and a
  second browser can. `stats()` reports `cpu_busy` and `browser_cpu`. Linux and Windows.
- A new session's context is set up (downloads, cookies, permissions) while its first tab
  opens, its commands sent together, instead of one after another before it.
- docs/scaling.md says how to set up a proxy checker: a session per proxy is bound by the
  browser process, and more browsers help.
- A tab given back keeps its page and frees its place at once. The session's next request
  goes straight on from that page, without a trip through about:blank; a tab nobody comes
  for within 0.1 s is emptied in the background. Going on to another site no longer starts
  a new renderer process. On a local server, 10 sessions went from 47 to 100 pages a
  second, and one session's requests one after another from 14.6 to 11.9 ms.
- Status and raw requests, which never draw the page, get tabs without a window: a new
  session's status request takes 26 ms instead of 40, and 8 sessions read 420 status
  answers a second instead of 200.
- An uncompressed body of up to 8 MB is read in one message: a raw request takes 3.7 ms
  instead of 5.6.
- `type()` and `click()` without humanize send their input events together: typing 8
  characters takes 14 ms instead of 22, a click 9 instead of 15. A live page's setup
  commands go together too.

- The README is a third as long, with examples of everyday tasks and two recorded demos: a
  terminal reading 20 pages through one Chrome, and Wikipedia searched like a person.
  `scripts/demo/` records them again. The measurements moved to the Speed and Comparison
  pages, with the numbers of the 0.10.0 run.

- `markdown()` leaves out navigation inside a page's own `<main>` or `<article>` too: `<nav>`
  and blocks named as a table of contents, menu, dropdown, toolbar, cookie notice and the
  like. Wikipedia's Markdown began with the table of contents and 120 language links; it
  begins with the article now. A block with code in it stays.

### Fixed

- `scroll="end"` stopped too early on lists that load more from a slow API, or whose first
  items a script adds after the document: it gave up after less than a second at the
  bottom, and a nudge within one frame gave the page no scroll event. It waits up to 2
  seconds now, with real scroll events, and goes on until a second before the timeout
  instead of stopping after 40 screens. quotes.toscrape.com/scroll gave 10 of its 100
  quotes; it gives all of them.
- In fast mode `scroll` now loads the page's stylesheets: without them a list could fit the
  window, so that nothing could be scrolled and nothing more was loaded.
- A click, hover or typing into an element that the page replaced right after it was found,
  as a list of suggestions does while they arrive, failed with "Node is detached from
  document". The selector is now asked again, a few times over a quarter of a second.
- `page.frame(selector)` could return a frame whose document had not come yet with an empty
  `name` and `url`; they are read from the frame tree now.
- `goto()` right after a navigation that failed, such as a file the file filter refused,
  could return once the error page of that navigation had loaded, before its own document.

## 0.10.0

### Added

- `get(url, visible=True)`, and `Session(visible=True)`: only what a visitor sees. In fast
  and full mode the page's stylesheets are loaded and `response.visible_html` holds the
  HTML without what they hide; `markdown()` reads it. In raw and http mode `markdown()`
  leaves out what the HTML hides itself. `text` stays the whole document.
- `page.visible_html()` on pages from `open()` and the interactive API.
- `markdown(visible=True)`, in `leanpage.extract` and on a response: also leaves out
  `aria-hidden` text and inline `visibility: hidden`, `opacity: 0` and `font-size: 0`.
- `load_storage_state(path, missing="skip")`: cookies are set and storage goes to the open
  origins; the others are listed in `skipped_origins` instead of failing the whole load.
- docs/integrations.md lists the helpers tools built on leanpage may rely on.

### Fixed

- `leanpage mcp`: a page an action led to could be read before its stylesheets arrived,
  and text they hide came through. What a visitor sees is now read once they have, or
  after 3 seconds.
- `ChangeWatch.acheck` turned pages into Markdown and diffed them on the event loop,
  holding up the session's other pages; that runs on a thread now.
- A site without a sitemap or robots.txt (404, 410) is logged at DEBUG, not INFO.

## 0.9.0

### Added

- macOS is supported: the whole test suite passes there and runs on every push.
- `consent="reject"`: Google and YouTube are told "Reject all" before they ask, so their
  consent page, which addresses in the EU, the UK and Switzerland get instead of the
  results, never comes.
- `"ControlOrMeta+a"` in `press()`: Cmd on a Mac, Ctrl elsewhere.

### Fixed

- macOS: Chromium's crash handler, which leaves the browser's process group, outlived the
  browser and wrote into the profile after it was removed, and profiles were left behind.
  It is found and ended now, and a profile is removed once every process of the browser
  has ended. The watchdog that cleans up after a killed Python works on macOS too.
- macOS: shortcuts such as Cmd+A, Cmd+C and Alt+Backspace did nothing; Chrome there needs
  the editing command named with the key, and gets it now.
- With `humanize`, a click could miss an element that was still moving: a smooth scroll
  that began a few frames late, content that appeared above it. The mouse waits for the
  scroll to begin and to end, and follows the element when it moved on the way.

## 0.8.0

### Added

Speed:

- `mode="auto"` reads a page first in http mode, without a tab, where curl_cffi is
  installed: a millisecond instead of six, and plain pages no longer queue behind rendered
  ones. A page that needs rendering is rendered from the document already read.
  `auto_first="raw"` keeps the old way. robots.txt and sitemaps are read the same way.
- `frames=False` (or `"same-site"`): a page's frames are not loaded; `block_consent=True`:
  the scripts of cookie-consent platforms are not loaded, so no banner covers the page.
- `max_pages="auto"`: the number of tabs follows the memory left, fewer when it runs short,
  more while requests wait.

Crawling:

- `crawl(follow=".pagination a")`: links only from inside these elements;
  `rules={"*/product/*": {...}}`: request options per address; `ignore_params=True` (or
  names): query parameters that make no other page; `since=` with `sitemaps=True`: only the
  pages changed since then, by `<lastmod>`, also for `site_urls(since=)`; `files=["pdf"]`.
- `stream()` and `map()` take `(url, {options})` items, for options of one address's own.

Proxies and identity:

- `ProxyPool.sticky("http://user-session-{id}:pw@gw:7777", size=50)`: identities from a
  rotating gateway, each with its own exit address and cookies, replaced when a site turns
  one away.
- `detect_blocks=` takes a function of a response, for refusals only your site shows.
- `geo="auto"`, `locale="auto"`, `geolocation="auto"`: timezone, language and place of
  where each proxy sends from.

Pages and files:

- Live pages: `expect_popup()` for the windows a page opens, `expect_download(path)` for
  the files it downloads, `go_back()`, `go_forward()`, `reload()`, and `pdf()`.
- `session.download(url, path)`: a file saved as it arrives, in constant memory.
- Screenshots of one element (`screenshot="#chart"`), as JPEG or WebP with a quality, at a
  scale; PDF options: paper format, landscape, margins, scale, pages, header and footer.
- `init_script=` for a session and for a request: scripts that run before a page's own.
- `state=` keeps the localStorage of the sites the session read, and puts it back.

Reading:

- `response.page_data()`: the JSON a page carries for its own scripts, Next.js
  `__NEXT_DATA__`, Nuxt's `__NUXT_DATA__`, `window.__INITIAL_STATE__` and the like, read
  without rendering; `leanpage api` lists it.
- `markdown()` finds the main content of a page without `<main>` or `<article>` by its text
  and link density, and takes `include=` and `exclude=` selectors.
- PDFs as text: `response.markdown()` of a PDF, with `leanpage[pdf]` (pypdfium2), in the MCP
  server and the Firecrawl endpoint too.
- Markdown from the command line and the HTTP API: `leanpage get --markdown`,
  `leanpage fetch --markdown`, `leanpage crawl --markdown -o DIR`, and `"markdown"`,
  `"links"`, `"meta"`, `"json_ld"` in `POST /fetch`.

Firecrawl endpoint:

- `actions` (wait, click, write, press, scroll, screenshot, scrape, executeJavascript, pdf),
  `includeTags` and `excludeTags`, `mobile`, `location`, the `images` format, `blockAds`,
  screenshot `quality`, `POST /v2/batch/scrape`, and `maxAge` from a bounded cache.
- Crawl and batch results wait in a temporary file and are paged with `next`, instead of
  thousands of documents held in memory for an hour.

### Fixed

- The Firecrawl endpoint and the MCP server turned pages into Markdown on the event loop,
  holding up every other tab's traffic on big pages; the MCP server did it twice for most
  pages. It is done once, in a thread.
- `crawl(scope="domain")` took the last two labels of a host for its site, so every
  `*.github.io` site was one, and `127.0.0.1` was `0.1`. It knows the common suffixes of
  more than one label now (`co.uk`, `gov.uk`, `com.au`, hosting platforms).

## 0.7.1

### Documentation

- The README, which is the PyPI page, links to the documentation site,
  https://njprovk.github.io/leanpage/, and its links into the documentation go there. Its
  badges say what the release is, Python 3.10 to 3.14, instead of what a badge service
  reported hours before; its measurements are of this version.
- The Compare workflow warms Chrome up before it measures, and also runs the speed and
  memory benchmarks, so that every number in the README comes from one run per release.
  The first start of Chrome on a fresh runner took about 10 s, which the tool measured
  first, leanpage, had paid in the 0.6.0 and 0.7.0 runs; warmed up, leanpage starts and
  loads its first page in 0.42 s.

## 0.7.0

### Added

- `page.route(pattern, handler)`: a live page's requests answered here (`route.fulfill(json=
  ...)`), refused (`route.abort()`) or sent on changed (`route.continue_(headers=...)`)
  before they leave; `unroute()` removes them. Requests no route matches are not stopped,
  so a page without routes costs nothing more.
- `page.expect_response(pattern)` and `page.wait_for_response(pattern)`: the next response
  whose address matches, with its body, as `capture` records it. `get(url,
  wait_for_response=...)` reads the page once those responses have come.
- HAR 1.2: `page.har_start(content=...)` and `page.har_save(path)` on live pages, and
  `get(url, har="page.har")` for one load.

### Changed

- A blocking page's route handler, `dialogs` and `file_filter` functions run on a thread of
  their own and may use the page. A blocking call made on leanpage's own thread, from an
  async page's callback, raises RuntimeError instead of waiting for itself forever.
- `wait_for()`, and the clicks, typing and filling that wait through it, answer as soon as
  the document changes, with one round trip a second instead of twenty.
- Events of tabs nobody listens to are dropped before they are parsed: an open live page no
  longer makes every other tab's network events cost a JSON parse.
- mode="http" reads the browser's cookie jar again only after something changed it, not
  for every request; DNS over HTTPS keeps its connections, and one lookup answers every
  connection to a name opened at once; the relay checks a connection's owner off the event
  loop; the static cache keeps files in the base64 Chromium sends.
- `capture` and `wait_for_response` leave event streams and binary bodies of untold size
  unread (`"skipped": true`), and a body that does not come is an `error` of its record.

### Fixed

- With `humanize`, the first action on a page could put the mouse on its element without
  any travel: the mouse was placed in the window before every first action, a wheel turn
  needed or not. It is placed there only for a wheel turn now.
- A live page's paused request whose answer failed, as one a navigation dropped while a
  route handler ran, left an error that every later call raised and every later paused
  request waited on. A dialog handler's error is now raised once.
- A page stuck in a script that never ends is read after its timeout instead of making every
  read wait 15 s or more and fail; a read that still takes too long is a `RequestTimeout`.
- A browser pool closes the relay of a context it failed to make; mode="http" keeps a
  bounded number of sites, client hints and preflights; a session forgets the sites given
  its cookies with the context they were given in.

## 0.6.0

### Added

Input like a person's:

- `humanize=True`, for a session, an `AsyncBrowser`, one page or one call: input with a
  person's paths and timing. The mouse travels to an element along a slightly bent path,
  slow at both ends, and stops on a spot around its middle; buttons and keys stay down for a
  moment; typing has an uneven rhythm and clicks into the field first; selects are worked
  with the arrow keys; elements are scrolled to with the wheel, inside frames too. Off by
  default, and without it input is as quick as before. `seed=` makes the paths repeat. See
  docs/pages.md.
- `get(url, humanize=True)` looks around a rendered page with the mouse and the wheel for one
  to three seconds before reading it; nothing is clicked or typed. Also
  `leanpage get --humanize`, and for `fetch` and `crawl`. See docs/sessions.md.
- `key_down()` and `key_up()` hold a key until it is let go: a held modifier goes with the
  clicks and keys that follow, and a held key pressed again repeats. `mouse_down()`,
  `mouse_up()` and `mouse_move()` do the same for mouse buttons, for drags and HTML drag and
  drop.

Pages:

- `shadow_dom=True` puts open shadow roots into the HTML, in their hosts' place with their
  slots filled, so `css()`, `markdown()` and `extract=` see web components' content.
- `scroll="end"` or a number of screens: the page is scrolled before it is read, for feeds
  that load more at the bottom. `collect=` keeps what a selector matches at every screen in
  `response.collected`, for lists that drop the rows they have scrolled past.
- `mobile=True`: Chrome on an Android phone, with its screen, touch, User-Agent and client
  hints. `geolocation=(latitude, longitude)` tells pages where they are.
- Selectors beyond CSS for live pages and frames: `text=Log in`, `role=button[name="Save"]`,
  `xpath=//a`.
- `page.outline()`: a short list of the elements a page offers, with refs (`@e3`) that work
  as selectors, for agents.
- `response.timings`: seconds queued, getting the tab ready, navigating, waiting, looking
  around and reading, and whether the tab was reused. `leanpage.stats()` counts
  `tabs_created` and `tabs_reused`.

Sites and data:

- `session.site_urls()` and `leanpage sitemap URL`: a site's addresses from its sitemaps
  (robots.txt, indexes, gzip) and links, without rendering.
- `crawl(sitemaps=True)` starts from the sitemaps too; `crawl(checkpoint="crawl.jsonl")`
  continues a crawl that was stopped. `--sitemaps` and `--checkpoint` on the command line.
- `markdown()` gains `max_chars`, `chunks` (for RAG), `query` (BM25 ranking) and
  `references`.
- `extract=` takes a pydantic model; `suggest_spec()` asks a language model, through a
  function you pass, for a spec once and checks it against the page.
- `ChangeWatch` and `leanpage watch FILE`: conditional requests (a 304 costs no body) and
  change reports with a short diff.

For agents, services and other tools:

- `leanpage mcp`: a Model Context Protocol server (revision 2026-07-28 and earlier ones)
  with tools to fetch, extract, list links, take screenshots and work a live page. Private
  addresses are refused and hidden text is left out. See docs/mcp.md.
- `leanpage serve` answers Firecrawl's v2 API: `POST /v2/scrape`, `POST /v2/crawl` with
  `GET`/`DELETE /v2/crawl/<id>`, and `POST /v2/map`. Firecrawl's SDKs work with the
  server's address and token. See docs/serve.md.
- `leanpage.integrations`: a Scrapy download handler (`leanpage[scrapy]`), LangChain and
  LlamaIndex loaders (`leanpage[langchain]`, `leanpage[llamaindex]`), and OpenTelemetry spans
  per request (`leanpage[otel]`). See docs/integrations.md.
- `configure(browser_url=...)` (or `LEANPAGE_BROWSER_URL`): use a browser that runs
  elsewhere, such as Browserless, Steel or a Chrome in another container, instead of
  starting one.
- `leanpage install` supports Linux ARM64; `leanpage install --shell` installs
  chrome-headless-shell, whose fingerprint differs from Chrome's.
- The Docker image builds for linux/amd64 and linux/arm64. A documentation site, recipes for
  Celery, arq, RQ and FastAPI, a migration guide from Playwright, Scrapling and Crawl4AI, a
  Kubernetes example, llms.txt and a skill for coding agents.
- Typed `SessionOptions` and `ManyOptions`: editors complete `Session(...)`, `map()` and
  `stream()` options.

### Changed

- `type()` presses Shift for capitals and symbols, as a keyboard does. Before, they arrived
  with the Shift flag set but without the Shift key.
- A mouse button that is down reports a pressure of 0.5, as a mouse does, instead of 0, and
  the mouse goes to whole pixels.
- `mode="auto"` renders the document its raw read brought instead of downloading it again:
  one download through the proxy, one visit as the site sees it.
- Blocked URL patterns are dropped by Chromium itself, without a pause and a round trip
  each; tracker blocking in fast mode costs nothing per request.
- Byte counting reads Chromium's small per-chunk and per-request events only, not the
  response headers of every request.
- `wait_for` and `stop_when` are answered by the page the moment the element appears,
  instead of being asked every 25 or 50 ms.
- `import leanpage` no longer loads websockets, urllib.request and http.client; they load
  when a browser starts. A second Chromium start in a process reads the User-Agent profile
  from memory, and the temp folder is swept at most once an hour.
- Pages of the Browser API through a proxy with a login pause only their documents. Its
  Chromium starts without the background services the session engine already went
  without (translation, hints, media discovery, autofill, certificate lists).
- The default `max_pages` follows a container's cgroup CPU quota and memory limit.
- `response.headers["Content-Type"]` works in any case, as in requests and httpx.
- `stream()`, `map()` and `crawl()` wait for a slow reader instead of piling up pages.
- The static cache counts the memory its entries take, and a proxy pool picks the next
  proxy without walking all of them. Past 10,000 addresses only addresses seen before are
  asked for fresh, not every request.
- Chromium gets 60 s to start, and when it dies on its own its last log lines are written to
  the log before its profile is removed.
- Python 3.14 is supported.

### Fixed

- `leanpage serve` without a token accepted requests from any web page the user had open
  (a plain-text POST needs no CORS preflight). Requests that carry an Origin header are
  refused now.
- `mode="http"` requests running at the same time counted each other's bytes in
  `transferred`, `stats()` and `max_bytes`.
- A raw response larger than about 48 MB closed the connection to Chromium and failed every
  session's requests. Bodies are read in parts now.
- The SOCKS relay dropped no client that said nothing, kept every name it looked up, and on
  Linux served other users' connections. It times the handshake out, remembers at most
  10,000 names and refuses connections of other users.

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
