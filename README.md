<p align="center"><a href="https://njprovk.github.io/leanpage/"><img src="https://raw.githubusercontent.com/NjProVk/leanpage/main/docs/assets/banner.png" alt="leanpage: a real Chrome, as simple as an HTTP client" width="100%"></a></p>

[![PyPI](https://img.shields.io/pypi/v/leanpage)](https://pypi.org/project/leanpage/)
[![Python](https://img.shields.io/pypi/pyversions/leanpage)](https://pypi.org/project/leanpage/)
[![Tests](https://img.shields.io/github/actions/workflow/status/NjProVk/leanpage/ci.yml?branch=main&label=tests)](https://github.com/NjProVk/leanpage/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/leanpage)](https://github.com/NjProVk/leanpage/blob/main/LICENSE)

leanpage loads web pages through a real Chrome and gives them back the way an HTTP client
does. It is made for servers that load many pages through many proxies.

![20 pages of a shop read through one Chrome in 3.6 s, then the JSON API a page calls](https://raw.githubusercontent.com/NjProVk/leanpage/main/docs/assets/terminal.gif)

With the same page and the same Chrome 158, 40 loads on a GitHub runner, it is faster and
uses less memory than the usual ways of driving a browser:

| | Pages/s, 8 at once | One page | Memory |
| --- | --- | --- | --- |
| leanpage | 23.0 | 60 ms | 484 MB |
| Playwright | 14.5 | 155 ms | 631 MB |
| Scrapling, StealthySession | 13.4 | 340 ms | 910 MB |
| Selenium | 11.7 | 100 ms | 1304 MB |

A page that needs no rendering can skip the tab altogether: `mode="http"` sends the request
this Chrome would send, its TLS handshake and headers included, at 2615 pages per second in
the same run. Start times, the other modes and how it was measured are on the
[Comparison](https://njprovk.github.io/leanpage/comparison/) page.

Since 0.10.0, measured before and after on one machine: with several sessions, `status` and
`raw` requests load about twice as many pages a second (394 to 479 instead of 202 to 245 for
`status`), and typing on a live page takes 12 ms instead of 20. The table is on the
[Speed](https://njprovk.github.io/leanpage/speed/) page.

## Install

```bash
pip install leanpage
leanpage install    # only if the machine has no recent Chrome
```

```python
from leanpage import Session

with Session(proxy="http://user:password@host:8080") as session:
    response = session.get("https://example.com")
    print(response.status_code, response.title)
    print(response.text)  # the HTML after the page's scripts ran
```

`AsyncSession` is the same with `await`. A response has what you know from requests and
httpx: `status_code`, `headers`, `url`, `history`, `text`, `json()`, `raise_for_status()`.

Python 3.10 or newer, on Linux, Windows or macOS, with the Chrome, Chromium or Edge it finds
or the Chrome for Testing that `leanpage install` downloads. Extras: `leanpage[http]` for
`mode="http"`, `leanpage[parse]` for CSS selectors on raw HTML, `leanpage[pdf]` for the text
of PDFs, `leanpage[full]` for the first two and the interactive `Browser` API.

## Why it exists

A headless browser inside a long-running service tends to go wrong in the same ways. Chrome
processes outlive crashes and restarts, and `/tmp` fills up with abandoned profiles. Every
proxy needs its own login, so each one gets its own browser, and the server runs out of
memory. And a browser takes seconds where an HTTP client takes milliseconds.

leanpage is built around those problems:

- One Chrome serves the whole process. Each session is an isolated context inside it with
  its own cookies, cache and proxy, and costs about 2 MB.
- Any number of HTTP, HTTPS and SOCKS proxies with passwords run side by side. `ProxyPool`
  rotates them, rests the ones that fail and retries through others.
- Tabs close when a request ends or is cancelled. Chrome and its profile go away when the last
  session closes, at exit, and through a small watchdog when Python is killed. Each of these
  cases has a test that runs on Linux, Windows and macOS.
- Pages are read as soon as their content is there, and only the pages that need scripts are
  rendered. The rest are fetched without a tab, in a few milliseconds.
- A service that runs for weeks gets a fresh Chrome after a number of pages or above a memory
  limit, with every session's cookies kept.

## Modes

| Mode | What happens | Good for |
| --- | --- | --- |
| `fast` (default) | Scripts run; images, fonts, stylesheets and trackers are skipped | Most pages |
| `full` | Everything loads, as in a visible browser | Screenshots, pages that need their styles |
| `raw` | Only the request, through Chrome's network stack | JSON APIs, sitemaps |
| `status` | The request until the headers arrive | Checking URLs |
| `http` | The request Chrome would send, sent by curl_cffi without a tab | APIs and static pages at HTTP-client speed |
| `auto` | `http` first (`raw` without curl_cffi), rendered only when the page needs scripts | Lists of URLs from mixed sites |

```python
session.get(url, mode="full")
session.get(api_url, mode="raw").json()
session.get(url, mode="auto").mode  # what was enough, such as "http" or "fast"
```

## Examples

### Searching a site like a person

```python
url = "https://www.wikipedia.org/"
with session.open(url, humanize=True) as page:
    page.type("#searchInput", "Python programming")
    page.click(".suggestion-link")
    page.wait_for("#firstHeading")
    page.scroll(dy=600)
    print(page.title())
    intro = "#mw-content-text p:not(.mw-empty-elt)"
    print(page.text(intro))
```

![leanpage searches Wikipedia, picks a suggestion, scrolls the article and reads it](https://raw.githubusercontent.com/NjProVk/leanpage/main/docs/assets/wiki.gif)

`session.open()` gives a live page in the same Chrome, with the session's cookies and proxy.
Clicks and keys are real input events; `humanize=True` gives them a person's paths and
rhythm, and without it they go straight and at once.

### Many pages through many proxies

```python
from pathlib import Path

from leanpage import ProxyPool, Session

pool = ProxyPool.from_file("proxies.txt")  # user:pass@host:port, one per line
urls = Path("urls.txt").read_text().split()

with Session(proxy=pool, retry=2, mode="auto") as session:
    for url, response in session.stream(urls, concurrency=16):
        if isinstance(response, Exception):
            print(url, "failed:", response)
        else:
            print(url, response.status_code, response.proxy)
```

Results come as loads finish, and a failed one does not stop the rest. A proxy that keeps
failing rests for a minute, and a retry goes through a different one.

A proxy checker opens a session for each proxy instead. Every new session costs Chrome a
context of its own, and one browser makes about 20 of those a second, so let it start more:

```python
import leanpage
from leanpage import AsyncSession

leanpage.configure(browsers="auto", linger=5)  # more browsers under load, kept between waves

async def check(proxy: str) -> bool:
    async with AsyncSession(proxy=proxy, expect_status=200, timeout=15) as session:
        response = await session.get("https://example.com/", wait_for="h1")
        return response.ok
```

Measured on loopback with 30 checks at once, each through its own login: 13 checks a second
with the defaults, 34 with these settings, 39 with `browsers=4`, and 136 for curl_cffi, which
starts no browser. More in [Scaling](https://njprovk.github.io/leanpage/scaling/).

### Picking data out of a page

```python
spec = {
    "title": "h1",
    "price": ".price",
    "images": ["img.gallery@src"],
    "reviews": [{"_": ".review", "author": ".name", "stars": "@data-stars"}],
}
response = session.get("https://shop.example/product/42", extract=spec)
response.data  # {"title": "...", "price": "...", "images": [...], "reviews": [...]}
```

Links, metadata, JSON-LD, tables and the JSON a page carries for its scripts are one call
each: `links()`, `meta`, `json_ld()`, `tables()`, `page_data()`.

### Reading the site's own API

Many pages fill themselves from a JSON API. `capture=` shows what they call, and `mode="http"`
then asks the API directly, as the same browser with the same cookies:

```python
page = session.get("https://shop.example/catalog", wait_for=".product", capture="*/api/*")
for call in page.captured:
    print(call["url"], call.get("json"))

items = session.get(
    "https://shop.example/api/items?page=2",
    mode="http",
    fetch_from="https://shop.example/catalog",  # sent as the catalog's script sends it
).json()
```

### Logging in, then loading pages as that user

```python
with session.open("https://example.com/login", humanize=True) as page:
    page.type("#email", "me@example.com")
    page.type("#password", "secret")
    page.check("#remember")
    page.click("#sign-in")
    page.wait_for(".welcome")

response = session.get("https://example.com/account")  # the session keeps the login
```

`Session(state="login.json")` keeps the cookies between runs of your program.

### Waiting for content, screenshots, PDF

```python
response = session.get(
    "https://example.com/product/42",
    wait_for=".price",  # content a script inserts
    screenshot="full",
    pdf=True,
)
Path("page.png").write_bytes(response.screenshot)
Path("page.pdf").write_bytes(response.pdf)
```

### Crawling a site

```python
for url, response in session.crawl("https://example.com/", max_pages=500, mode="auto"):
    if not isinstance(response, Exception):
        print(url, response.title)
```

Each URL is loaded once, within the start's host and the limits you give. `sitemaps=True`
starts from the sitemaps, and `robots=True` follows robots.txt.

### Text for a language model

```python
response = session.get(url, visible=True)
response.markdown(max_chars=8000)  # the main content, cut to fit
response.markdown(query="return policy")  # only the parts about that
```

`visible=True` leaves out text a visitor never sees, so a page cannot slip instructions to
the model in a hidden paragraph.

### From the command line

```bash
leanpage get https://example.com --mode raw -o page.html
leanpage get https://example.com --screenshot page.png --full-page
leanpage fetch urls.txt -o pages.jsonl --concurrency 8
leanpage crawl https://example.com/ -o site.jsonl
leanpage api https://shop.example/catalog  # the JSON APIs a page calls
```

## Also

- `leanpage serve` is an HTTP API for other languages, also compatible with Firecrawl's;
  `leanpage mcp` is an MCP server for AI agents. There are loaders for Scrapy, LangChain and
  LlamaIndex.
- Less traffic through paid proxies: fast mode skips images, fonts and trackers, `stop_when`
  stops a page once its data is there, and `max_bytes` sets a budget.
- `humanize=True` moves the mouse and types like a person on live pages.
- A browser that looks less like a server's: no `HeadlessChrome`, no `webdriver` flag, and
  with `privacy=True` a graphics card, timezone and language that fit together.

## Speed on your own server

The numbers above come from loopback pages on a CI runner. To see what it does on your
network:

```python
import time
from leanpage import Session

url = "https://example.com"
with Session() as first:
    started = time.perf_counter()
    first.get(url, mode="fast")  # Chrome starts, then the page loads
    cold = time.perf_counter() - started
    with Session() as second:  # Chrome is running; a new session only
        started = time.perf_counter()
        second.get(url, mode="fast")
        warm = time.perf_counter() - started

print(f"without warm-up {cold:.2f} s, warm {warm:.2f} s")
```

Every mode, memory with 100 sessions and the cost of live pages are on the
[Speed](https://njprovk.github.io/leanpage/speed/) page.

## On a server

```bash
pip install leanpage
leanpage install --with-deps
leanpage doctor
```

On Debian and Ubuntu, `--with-deps` prints the one `apt-get` command for the system
libraries Chrome needs. The Docker image runs as an unprivileged user and needs neither
`--init` nor `--shm-size`. systemd, memory settings and monitoring are covered in
[On a server](https://njprovk.github.io/leanpage/server/).

## Limits

- In fast and full mode `response.text` is the document after its scripts ran, not the bytes
  the server sent. Use `mode="raw"` for those.
- Fast mode reads a page at `DOMContentLoaded`. Content that appears later needs `wait_for=`
  or `mode="full"`.
- `privacy=True` makes the browser consistent, not invisible: the IP address and the way the
  pages are used are outside its reach.
- A SOCKS proxy with a password, SOCKS4a and `dns=` go through a small relay on 127.0.0.1,
  since Chrome cannot do them itself.
- Auto mode decides by the HTML. A site that hides its content in an unusual way may need
  `mode="fast"`.

Please load pages the way you would want your own site to be loaded: respect robots.txt,
terms of service and rate limits. `RateLimit` is there for that.

## Documentation

The full documentation is at [njprovk.github.io/leanpage](https://njprovk.github.io/leanpage/).
Good places to start:

- [Sessions](https://njprovk.github.io/leanpage/sessions/): every option, waiting, crawling,
  traffic, privacy
- [Live pages](https://njprovk.github.io/leanpage/pages/): input, selectors, frames, outlines
- [Parsing](https://njprovk.github.io/leanpage/parsing/): extraction specs and Markdown
- [Proxies](https://njprovk.github.io/leanpage/proxies/) and
  [Scaling](https://njprovk.github.io/leanpage/scaling/)
- [Coming from Playwright, Scrapling or Crawl4AI](https://njprovk.github.io/leanpage/migrating/)

Changes are listed in the
[changelog](https://github.com/NjProVk/leanpage/blob/main/CHANGELOG.md), and
[CONTRIBUTING.md](https://github.com/NjProVk/leanpage/blob/main/CONTRIBUTING.md) explains how
to run the tests.

## License

MIT
