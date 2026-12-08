# leanpage

[![PyPI](https://img.shields.io/pypi/v/leanpage)](https://pypi.org/project/leanpage/)
[![Python](https://img.shields.io/pypi/pyversions/leanpage)](https://pypi.org/project/leanpage/)
[![License](https://img.shields.io/pypi/l/leanpage)](https://github.com/NjProVk/leanpage/blob/main/LICENSE)

Load web pages through a real Chrome the way you would call an HTTP client, on a server,
through as many proxies as you have, without leftover processes or temporary folders.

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
and type into. Four modes trade completeness for speed, down to a bare status code in 4 ms.

- [Why it exists](#why-it-exists)
- [Install](#install)
- [Usage](#usage): requests, modes, many proxies, waiting and scripts, live pages, privacy,
  names from other clients, command line
- [Measurements](#measurements): speed per mode, throughput, live pages, memory
- [Nothing left behind](#nothing-left-behind)
- [On a server](#on-a-server)
- [Limits](#limits)
- [Documentation](#documentation)

## Why it exists

Driving a headless browser from a long-running service tends to end in the same problems.

| The problem | What leanpage does |
| --- | --- |
| Browser processes pile up after crashes, timeouts and restarts | Every tab is closed, also on cancellation. Chrome and its helpers stop when the last session closes, at interpreter exit, and by a watchdog when Python is killed |
| `/tmp` fills with abandoned browser profiles | The profile goes with the browser. Profiles of a killed process are recognised and swept |
| One browser per proxy uses up the server's memory | One Chrome, one isolated context per session, at most `max_pages` tabs at a time |
| Proxies need a login, and each task its own | Any number of authenticated proxies side by side, without extensions or helper processes |
| Proxies die, sites answer 429 | `ProxyPool` rotates, rests failing proxies and retries through another one; `Retry` and `RateLimit` do the rest |
| A browser is too slow for bulk work | Pages are read as soon as their content exists. Raw and status mode skip rendering altogether, tabs are reused |
| The server's browser is easy to spot | No `HeadlessChrome`, no `webdriver` flag, a desktop-sized screen. `privacy=True` adds a graphics card, timezone and language that fit together |
| The browser on the server is years old | `leanpage install` downloads the current Chrome; an outdated one is named in a warning |
| "It works on my laptop" | `leanpage doctor` says what is missing on the server, in words |

## Install

```bash
pip install leanpage
leanpage install          # a current Chrome for this machine, if you want one
leanpage doctor           # starts the browser once and reports what it found
```

| Package | Adds | Dependencies |
| --- | --- | --- |
| `leanpage` | sessions, live pages, the command line | `websockets` (and `exceptiongroup` on Python 3.10) |
| `leanpage[parse]` | `response.css()` selectors | `selectolax` |
| `leanpage[full]` | the interactive `Browser` API and plain-HTTP mode | `curl_cffi`, `selectolax` |

leanpage needs Python 3.10 or newer and a Chrome, Chromium or Edge. It finds one installed on
the system, or uses the one `leanpage install` downloaded: Google's Chrome for Testing for
Linux x64, Windows or macOS, kept in the user's cache folder. On a fresh Linux server
`leanpage install --with-deps` also takes care of the system libraries Chrome needs; see
[On a server](#on-a-server).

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
starts Chrome, loads the page and stops it again.

```python
import asyncio
from leanpage import AsyncSession

async def main():
    async with AsyncSession() as session:
        response = await session.get("https://example.com")
        print(response.status_code, response.title)

asyncio.run(main())
```

### Four modes

| Mode | What runs | `text` is | Use it for |
| --- | --- | --- | --- |
| `"fast"`, the default | HTML, scripts; no stylesheets, images, fonts, trackers | the page after its scripts ran, read at `DOMContentLoaded` | most pages |
| `"full"` | everything, as in a visible browser | the page at `load` | pages that need their styles or late scripts, screenshots |
| `"raw"` | only the request, through Chrome's network stack | the bytes the server sent, decoded | APIs, JSON, sitemaps, as the same identity |
| `"status"` | the request until the headers arrive | empty | checking addresses; the body is never downloaded |

```python
session.get(url)                              # fast
session.get(url, mode="full")
session.get(api_url, mode="raw").json()
session.get(url, mode="status").status_code
```

The mode can be set per session (`Session(mode="raw")`) or per request. What each mode skips,
and how to undo each shortcut, is in [docs/speed.md](https://github.com/NjProVk/leanpage/blob/main/docs/speed.md).

### Many pages through many proxies

```python
import asyncio
from leanpage import AsyncSession, ProxyPool

pool = ProxyPool.from_file("proxies.txt")    # one per line: user:pass@host:port, host:port:user:pass, ...

async def main(urls):
    async with AsyncSession(proxy=pool, retry=2, rate_limit=2) as session:
        responses = await asyncio.gather(
            *(session.get(url) for url in urls), return_exceptions=True
        )
    for url, response in zip(urls, responses):
        if isinstance(response, Exception):
            print(url, "failed:", response)
        else:
            print(url, response.status_code, response.proxy)   # "user@host:port", never the password
```

Each request takes the next proxy. A proxy that fails three times in a row rests for a minute,
and a request that is retried avoids the proxies it has already tried. A pool never falls
back to a direct connection. With a pool every proxy keeps its own cookies; when each proxy
should be a separate identity with its own session, create one session per proxy instead:

```python
sessions = [AsyncSession(proxy=line) for line in open("proxies.txt").read().split()]
```

At most `max_pages` pages load at the same time across all sessions (the CPU count, between 2
and 8); further requests wait for a free tab. `leanpage.configure(max_pages=4)` or
`LEANPAGE_MAX_PAGES=4` changes it.

### Waiting, scripts, screenshots

```python
response = session.get(
    "https://example.com/product/42",
    wait_for=".price",                                 # content a script inserts
    evaluate="document.querySelector('.price').textContent",
    screenshot="full",                                 # or True for the visible part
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
| `title()`, `url`, `text(sel)`, `texts(sel)`, `count(sel)`, `attribute(sel, name)`, `value(sel)`, `content()`, `evaluate(js)`, `screenshot()` | `click(sel, button=, count=)`, `type(sel, text, delay=)`, `press(sel, "Control+a")`, `fill`, `select`, `check`, `uncheck`, `upload`, `hover`, `focus`, `scroll`, `wait_for(sel, visible=, hidden=)` |

All of it is in [docs/pages.md](https://github.com/NjProVk/leanpage/blob/main/docs/pages.md).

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
```

`timezone="auto"` asks, once per proxy and through that proxy, a public service which
timezone the proxy's address is in. Timezone, language, CPU count and screen are native
Chrome settings; the graphics card and memory come from a script that runs before the page's
own, whose replaced functions answer `toString()` like the originals. This makes a server's
browser consistent. It does not change the IP address or the TLS handshake, and a site that
studies browsers closely can still tell. Details in
[docs/sessions.md](https://github.com/NjProVk/leanpage/blob/main/docs/sessions.md#privacy).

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

### Command line

```bash
leanpage get https://example.com                      # rendered HTML to stdout
leanpage get https://example.com --mode status        # just the status code
leanpage get https://example.com --mode raw -o page.html
leanpage get https://example.com --eval "document.title"
leanpage get https://example.com --screenshot page.png --full-page --pdf page.pdf
leanpage get https://example.com --proxy-file proxies.txt --retries 3 -b session=abc
leanpage install                                      # current Chrome for Testing
leanpage doctor                                       # can this machine render pages?
leanpage sweep                                        # remove profiles of killed processes
```

Exit code 0 means a complete page with a status below 400, 1 an error status or an unfinished
page, 2 a failure such as a timeout or an unreachable proxy. More in
[docs/cli.md](https://github.com/NjProVk/leanpage/blob/main/docs/cli.md).

## Measurements

Measured with leanpage 0.3.0 on Linux (WSL2, 16 cores, Chrome 158), against pages on
loopback, so that the numbers show the engine and not the network. Medians of 20 requests on a
warm session. Run them yourself with the two scripts in
[benchmarks/](https://github.com/NjProVk/leanpage/tree/main/benchmarks).

**Per request**, `python benchmarks/speed.py`. The local page has a stylesheet, four images, two
scripts, a slow third-party script and content a script fetches; example.com is one request
over the internet.

| | Local page | example.com |
| --- | --- | --- |
| Plain HTTP client (`curl_cffi`), for comparison | 0.2 ms | 38 ms |
| `mode="status"` | 4.1 ms | 41 ms |
| `mode="raw"` | 4.1 ms | 42 ms |
| `mode="fast"` (default) | 61 ms | 55 ms |
| `mode="full"` | 363 ms | 56 ms |
| `mode="fast"` with `wait_for` content a script fetches | 164 ms | |

Over the internet the network takes most of the time: example.com took 38 ms with an HTTP
client and 55 ms rendered in fast mode. On a 20 MB response `mode="status"` took 9 ms and `mode="raw"` 350 to 390 ms: the
body is cut off after the headers instead of being downloaded.

**Throughput**, 96 loads of the local page through 8 sessions at once:

| `mode="status"` | `mode="raw"` | `mode="fast"` |
| --- | --- | --- |
| 205 to 247 pages/s | 239 to 247 pages/s | 53 to 56 pages/s |

**Live pages**, a form with two iframes:

| | Median |
| --- | --- |
| `session.open(url)`: a new tab and the page loaded | 46 ms |
| `page.type("#name", "leanpage")`: 16 key events | 21 ms |
| `page.click("#go")`: wait, scroll, mouse down and up | 16 ms |
| `page.text("#out")` | 0.5 ms |

Starting Chrome took 0.2 s, and 0.8 s when its files were not in the disk cache yet. It
happens once per process, with the first request or with `session.warm()`.

**Memory**, `python benchmarks/memory.py --sessions 40` and `--sessions 100`: every session
through its own account on an authenticated proxy, PSS summed over all Chrome processes.

| | Processes | Memory |
| --- | --- | --- |
| Chrome idle, 1 session | 10 | 271 MB |
| 40 sessions idle | 10 | 345 MB |
| 100 sessions idle | 10 | 429 MB |
| 40 sessions loading 160 pages, 8 tabs at a time | 10 + one per open tab | 444 MB at the peak |
| 100 sessions loading 400 pages, 8 tabs at a time | 10 + one per open tab | 525 MB at the peak |
| After the last session closed | 0 | 0, profile removed |

The 10 processes are Chrome's 9 and the watchdog. A real page needs far more memory per open
tab than the test page, typically 50 to 300 MB; that is what `max_pages` limits.

## Nothing left behind

| Situation | Processes | Temporary profile |
| --- | --- | --- |
| `with` block ends, also by an exception or cancellation | stopped | removed |
| A request is cancelled or times out | its tab is closed | n/a |
| Sessions never closed, interpreter exits | stopped at exit | removed at exit |
| Sessions never closed, their event loop ended | stopped by the next request | removed then |
| Python is killed on Linux (`SIGKILL`, `SIGTERM`, OOM killer) | stopped by the watchdog | removed by the watchdog |
| Python is killed on Windows | stopped by the OS (job object) | removed by a later start |
| Chrome itself is killed | replaced on the next request | removed |

Every row is covered by a test, most of them in
[tests/test_cleanup.py](https://github.com/NjProVk/leanpage/blob/main/tests/test_cleanup.py), and the suite passes on
Windows and Linux, on Python 3.10 to 3.13. When Python runs as PID 1, as in a container
without an init process, leanpage also reaps the orphaned processes it inherits. How it all
works: [docs/cleanup.md](https://github.com/NjProVk/leanpage/blob/main/docs/cleanup.md).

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
  "leanpage": "0.3.0",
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
[docs/server.md](https://github.com/NjProVk/leanpage/blob/main/docs/server.md).

## Limits

- In fast and full mode `response.text` is the document after scripts ran, not the bytes the
  server sent; `mode="raw"` returns those bytes, and then nothing on the page ran.
- Fast mode reads a page before its stylesheets and before `load`. Content that appears late
  needs `wait_for` or `mode="full"`.
- Custom `headers` go with the page request and its redirects, not with the scripts and XHR the
  page loads. Pages from `open()` send them with every request.
- Privacy settings make a server's browser consistent, not invisible. The IP address, the TLS
  handshake and how pages are used are outside their reach.
- Chrome has no SOCKS authentication; such a proxy is rejected when the session is created.
- macOS is untested, and the watchdog does not run there. Linux on ARM has no Chrome for
  Testing; use the system's Chromium.
- For an API that needs no browser, an HTTP client is the better tool: on loopback it answered
  in 0.2 ms where `mode="raw"` took 4 ms. Raw mode is for requests that must come from the
  same identity as the pages, with their cookies and proxy.

Please load pages the way you would want your own site to be loaded: respect `robots.txt`,
terms of service and rate limits. `RateLimit` exists for that.

## Documentation

| Topic | Read |
| --- | --- |
| All session options, `Response`, waiting, timeouts, errors, privacy | [docs/sessions.md](https://github.com/NjProVk/leanpage/blob/main/docs/sessions.md) |
| Live pages: input, forms, frames, dialogs | [docs/pages.md](https://github.com/NjProVk/leanpage/blob/main/docs/pages.md) |
| Modes, measured speed, what makes a request cheap | [docs/speed.md](https://github.com/NjProVk/leanpage/blob/main/docs/speed.md) |
| Proxy formats, `ProxyPool`, rotation rules | [docs/proxies.md](https://github.com/NjProVk/leanpage/blob/main/docs/proxies.md) |
| `Retry`, `RateLimit`, crash recovery, queueing | [docs/reliability.md](https://github.com/NjProVk/leanpage/blob/main/docs/reliability.md) |
| Screenshots, PDF, JavaScript, CSS selectors | [docs/capture.md](https://github.com/NjProVk/leanpage/blob/main/docs/capture.md) |
| What is cleaned up, when, and how | [docs/cleanup.md](https://github.com/NjProVk/leanpage/blob/main/docs/cleanup.md) |
| Linux, Docker, systemd, memory, monitoring, troubleshooting | [docs/server.md](https://github.com/NjProVk/leanpage/blob/main/docs/server.md) |
| The command line, `leanpage install` | [docs/cli.md](https://github.com/NjProVk/leanpage/blob/main/docs/cli.md) |
| The interactive `Browser` API: plain-HTTP mode, pools, profiles | [docs/browser-api.md](https://github.com/NjProVk/leanpage/blob/main/docs/browser-api.md) |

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
